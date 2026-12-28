"""Execute the bracket page's simulation labels via Node."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

BRACKET_JS = Path("frontend/js/bracket.js").read_text(encoding="utf-8")


def _summary(data: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the bracket simulation labels")
    start = BRACKET_JS.index("function simulationSummary")
    end = BRACKET_JS.index("document.addEventListener('DOMContentLoaded'")
    harness = (
        BRACKET_JS[start:end]
        + "\nprocess.stdout.write(JSON.stringify(simulationSummary("
        + json.dumps(data)
        + ")));\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(harness)
        harness_path = handle.name
    try:
        result = subprocess.run([node, harness_path], capture_output=True, text=True, check=False)
    finally:
        Path(harness_path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "bracket label harness failed")
    return json.loads(result.stdout)


def test_bracket_without_simulation_results_shows_no_run_count_or_timestamp():
    """#213: GET no longer runs a simulation, so the stored-fixture bracket arrives without probabilities."""
    summary = _summary({
        "probabilities": [],
        "num_simulations": 1,
        "last_updated": "2026-12-04T10:00:00+00:00",
    })

    assert summary == {"runs": "No simulation results", "updated": "-"}


def test_bracket_with_stored_simulation_results_shows_its_run_count():
    summary = _summary({
        "probabilities": [{"team": "Sim Champion", "champion_pct": 100.0}],
        "num_simulations": 10,
        "last_updated": "2026-12-04T10:00:00+00:00",
    })

    assert summary["runs"] == "10 runs"
    assert summary["updated"] != "-"
