"""Bring the database to the current schema before the app starts.

The Procfile runs this first, so a non-zero exit stops the deploy. It also sets
up or updates a local SQLite database.

A database that Alembic already tracks is upgraded. One that it does not track
is stamped only when its schema is recognised; anything else stops here, because
a wrong stamp makes Alembic replay or skip migrations.
"""
import os
import re
import sys
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote

from alembic import command
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text, types
from sqlalchemy.pool import NullPool

ALEMBIC_INI = Path(__file__).resolve().with_name("alembic.ini")

# Postgres advisory lock shared by every container that runs this script.
LOCK_KEY = 7662532240
LOCK_TIMEOUT_VAR = "PREDEPLOY_LOCK_TIMEOUT"  # seconds
DEFAULT_LOCK_TIMEOUT = 120

TYPE_FAMILIES = (types.Boolean, types.Integer, types.Numeric, types.DateTime, types.String)


class PredeployError(Exception):
    """A failure whose message already says what is wrong and what to do."""


def log(message: str) -> None:
    print(message, flush=True)


def redact(message: str) -> str:
    """Remove database credentials from text that is about to be logged."""
    message = re.sub(r"(?<=://)[^\s'\"]*@", "***@", message)
    for name in ("DATABASE_PUBLIC_URL", "DATABASE_URL"):
        userinfo = os.getenv(name, "").partition("://")[2].rpartition("@")[0]
        password = userinfo.partition(":")[2]
        for secret in {password, unquote(password)} - {""}:
            message = message.replace(secret, "***")
    return message


def describe_schema(connection) -> dict[str, set[str]]:
    """Map each table to the facts about it that a migration can depend on.

    Server defaults, non-unique indexes, the names of indexes and constraints,
    column order and exact type names are left out. They differ between a
    create_all schema and a migrated one, or between SQLite and Postgres,
    without changing which migrations the database still needs.
    """
    inspector = inspect(connection)
    schema = {}
    for table in inspector.get_table_names():
        if table == "alembic_version":
            continue
        facts = set()
        for column in inspector.get_columns(table):
            family = next(
                (f.__name__.lower() for f in TYPE_FAMILIES if isinstance(column["type"], f)),
                str(column["type"]),
            )
            null = "null" if column["nullable"] else "not null"
            facts.add(f"column {column['name']} ({family}, {null})")
        facts.add(f"primary key on {', '.join(inspector.get_pk_constraint(table)['constrained_columns'])}")
        unique = [c["column_names"] for c in inspector.get_unique_constraints(table)]
        unique += [i["column_names"] for i in inspector.get_indexes(table) if i["unique"]]
        facts.update(f"unique rule on {', '.join(sorted(map(str, columns)))}" for columns in unique)
        for key in inspector.get_foreign_keys(table):
            facts.add(
                f"foreign key {', '.join(key['constrained_columns'])} -> "
                f"{key['referred_table']}({', '.join(key['referred_columns'])}) "
                f"on delete {key.get('options', {}).get('ondelete', 'no action').lower()}"
            )
        schema[table] = facts
    return schema


def build_schema(connection, script: ScriptDirectory, revision: str) -> None:
    """Run the migrations up to ``revision`` on an empty database, without tracking them."""
    steps = list(script.iterate_revisions(revision, "base"))
    with Operations.context(MigrationContext.configure(connection)):
        for step in reversed(steps):
            step.module.upgrade()


def expected_schema(script: ScriptDirectory, revision: str) -> dict[str, set[str]]:
    """The schema the migrations really build at ``revision``, from a throwaway in-memory database."""
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            build_schema(connection, script, revision)
            return describe_schema(connection)
    finally:
        engine.dispose()


def schema_differences(actual: dict[str, set[str]], expected: dict[str, set[str]]) -> list[str]:
    lines = [f"missing table {table}" for table in sorted(expected.keys() - actual.keys())]
    lines += [f"unexpected table {table}" for table in sorted(actual.keys() - expected.keys())]
    for table in sorted(actual.keys() & expected.keys()):
        lines += [f"{table}: missing {fact}" for fact in sorted(expected[table] - actual[table])]
        lines += [f"{table}: unexpected {fact}" for fact in sorted(actual[table] - expected[table])]
    return lines


def revision_to_stamp(connection, script: ScriptDirectory) -> str | None:
    """The revision an untracked database is really at, or None when it is empty."""
    actual = describe_schema(connection)
    if not actual:
        return None

    head, first = script.get_current_head(), script.get_base()
    for revision in (head, first):
        if actual == expected_schema(script, revision):
            return revision

    differences = schema_differences(actual, expected_schema(script, head))
    shown = "\n".join(f"  - {line}" for line in differences[:20])
    more = f"\n  ... and {len(differences) - 20} more" if len(differences) > 20 else ""
    raise PredeployError(
        "This database has tables but no Alembic version, and its schema matches neither the "
        f"current head ({head}) nor the first revision ({first}). Nothing was changed.\n"
        f"Compared with head it has:\n{shown}{more}\n"
        "Check that this is the right database. If it is, find the revision its schema matches, run "
        "`python -m alembic stamp <revision>`, then run this script again."
    )


@contextmanager
def migration_lock(engine):
    """Let one container at a time check and migrate a Postgres database.

    The lock connection runs in autocommit and reads no table, so it holds
    nothing that the migration has to wait for. Closing it releases the lock,
    also when this process dies.
    """
    if engine.dialect.name != "postgresql":
        yield
        return

    timeout = float(os.getenv(LOCK_TIMEOUT_VAR) or DEFAULT_LOCK_TIMEOUT)
    deadline = time.monotonic() + timeout
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        waiting = False
        while not connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_KEY}).scalar():
            if time.monotonic() >= deadline:
                raise PredeployError(
                    f"Another process has held the migration lock for {timeout:g} seconds. Nothing was "
                    "changed. Check whether another container is still migrating or is stuck, then deploy "
                    f"again. {LOCK_TIMEOUT_VAR} sets how long to wait, in seconds."
                )
            if not waiting:
                log(f"Another process is migrating this database. Waiting up to {timeout:g} seconds...")
                waiting = True
            time.sleep(0.5)
        yield


def migrate() -> None:
    # Imported here so that main() also reports a URL that SQLAlchemy cannot parse.
    from backend.database import DATABASE_URL

    config = Config(str(ALEMBIC_INI))
    script = ScriptDirectory.from_config(config)
    engine = create_engine(DATABASE_URL, poolclass=NullPool)
    host = f" on {engine.url.host}" if engine.url.host else ""
    log(f"Checking the {engine.dialect.name} database {engine.url.database}{host}...")

    with migration_lock(engine):
        # Closed before Alembic starts: an open read transaction would block its ALTER TABLE.
        with engine.connect() as connection:
            tracked = MigrationContext.configure(connection).get_current_heads()
            stamp = None if tracked else revision_to_stamp(connection, script)

        if tracked:
            log(f"Alembic tracks this database at {', '.join(tracked)}.")
        elif stamp:
            log(f"No Alembic version found. The schema matches revision {stamp}, so stamping it.")
            command.stamp(config, stamp)
        else:
            log("The database is empty.")

        log("Running database migrations (alembic upgrade head)...")
        command.upgrade(config, "head")


def main() -> int:
    log("--- Starting Pre-Deployment Tasks ---")
    try:
        migrate()
    except PredeployError as error:
        print(f"ERROR: {redact(str(error))}", file=sys.stderr)
        return 1
    except Exception as error:
        print(redact(traceback.format_exc()), file=sys.stderr)
        print(f"ERROR: pre-deployment failed: {redact(str(error))}", file=sys.stderr)
        return 1
    log("--- Pre-Deployment Tasks Completed Successfully ---")
    return 0


if __name__ == "__main__":
    sys.exit(main())
