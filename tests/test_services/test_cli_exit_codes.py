"""The CLI needs an explicit command and exits non-zero when a command fails (#220)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend import cli
from backend.services.seeder import SeedResult

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _run_cli_process(tmp_path, *args):
    """Run ``python -m backend.cli`` against a SQLite file that does not exist yet."""
    db_file = tmp_path / "cli.db"
    db_url = "sqlite:///" + db_file.as_posix()
    env = {**os.environ, "DATABASE_URL": db_url, "DATABASE_PUBLIC_URL": db_url}
    result = subprocess.run(
        [sys.executable, "-m", "backend.cli", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=PROJECT_ROOT,
        env=env,
        timeout=120,
    )
    return result, db_file


def _run_cli(monkeypatch, *args):
    """Call the entry point the way ``sys.exit(main())`` would and return the exit code."""
    monkeypatch.setattr(sys, "argv", ["backend.cli", *args])
    try:
        code = cli.main()
    except SystemExit as exc:
        code = exc.code
    return 0 if code is None else code


def test_bare_invocation_prints_usage_and_leaves_the_database_alone(tmp_path):
    result, db_file = _run_cli_process(tmp_path)

    assert result.returncode != 0
    assert "usage:" in result.stderr
    assert "command" in result.stderr
    assert not db_file.exists(), "a bare CLI call must not open the database"


def test_help_exits_zero_without_touching_the_database(tmp_path):
    result, db_file = _run_cli_process(tmp_path, "--help")

    assert result.returncode == 0, result.stderr
    assert "seed-wc" in result.stdout
    assert not db_file.exists()


def test_bare_invocation_never_reaches_the_world_cup_seed(monkeypatch):
    seeded = []

    def _no_session():
        raise AssertionError("a bare CLI call opened a database session")

    monkeypatch.setattr(cli, "SessionLocal", _no_session)
    monkeypatch.setattr(cli, "seed_database", lambda db: seeded.append(db))

    assert _run_cli(monkeypatch) != 0
    assert seeded == []


def test_missing_required_option_exits_non_zero(tmp_path):
    result, db_file = _run_cli_process(tmp_path, "seed-one")

    assert result.returncode != 0
    assert "--league is required for seed-one" in result.stderr
    assert not db_file.exists()


def test_failed_seed_result_exits_non_zero(monkeypatch, db_session):
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(
        cli, "seed_database", lambda db: SeedResult(status="error", message="boom")
    )

    assert _run_cli(monkeypatch, "seed-wc") == 1


def test_successful_seed_result_exits_zero(monkeypatch, db_session):
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(cli, "seed_database", lambda db: SeedResult(status="success"))

    assert _run_cli(monkeypatch, "seed-wc") == 0


@pytest.mark.parametrize("command", ["apply-elo-matches", "review-elo-matches"])
def test_failed_elo_command_exits_non_zero(monkeypatch, db_session, tmp_path, command):
    # apply: the review file is missing. review: the database has no club teams.
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    review_file = tmp_path / "missing" / "elo_name_review.json"

    assert _run_cli(monkeypatch, command, f"--file={review_file}") == 1
    assert not review_file.exists()


def test_valid_apply_elo_matches_exits_zero(monkeypatch, db_session, tmp_path):
    monkeypatch.setattr(cli, "SessionLocal", lambda: db_session)
    review_file = tmp_path / "elo_name_review.json"
    review_file.write_text(json.dumps([]), encoding="utf-8")

    assert _run_cli(monkeypatch, "apply-elo-matches", f"--file={review_file}") == 0
