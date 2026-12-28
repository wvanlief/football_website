"""Issue 222: the viewer time zone comes from the device, never from an IP lookup.

resolveTimezone used to ask ipapi.co for a zone before reading the device's
Intl zone. That sent every visitor's IP to a third party, hit its rate limit,
and could disagree with the zone the device actually uses.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_JS = REPO_ROOT / "frontend" / "js" / "shared.js"

# Third-party services that map a visitor's IP address to a location or zone.
IP_LOOKUP_HOSTS = (
    "ipapi.co",
    "ip-api.com",
    "ipinfo.io",
    "ipgeolocation.io",
    "freegeoip",
    "ipwho.is",
    "geojs.io",
)

# What ipapi.co would have answered: a zone that differs from the device zone.
IP_LOOKUP_ANSWER = {"timezone": "America/New_York", "country_name": "United States"}


def _extract_resolve_timezone() -> str:
    src = SHARED_JS.read_text(encoding="utf-8")
    start = src.index("async function resolveTimezone")
    end = src.index("function parseFixtureDate")
    return src[start:end]


def _resolve(selected, device_tz="Europe/Paris", session=None):
    """Run resolveTimezone in Node with a stubbed fetch, sessionStorage and Intl.

    ``device_tz`` is the zone the device's Intl API reports. ``None`` makes
    ``Intl.DateTimeFormat`` throw, as on a runtime without Intl support.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute resolveTimezone")
    harness = (
        "console.log = () => {};\n"
        "console.warn = () => {};\n"
        "const fetchCalls = [];\n"
        "globalThis.fetch = async (url) => {\n"
        "    fetchCalls.push(String(url));\n"
        "    return { ok: true, json: async () => (" + json.dumps(IP_LOOKUP_ANSWER) + ") };\n"
        "};\n"
        "const store = new Map(Object.entries(" + json.dumps(session or {}) + "));\n"
        "globalThis.sessionStorage = {\n"
        "    getItem: (key) => (store.has(key) ? store.get(key) : null),\n"
        "    setItem: (key, value) => store.set(key, String(value)),\n"
        "    removeItem: (key) => store.delete(key),\n"
        "};\n"
        "const deviceTz = " + json.dumps(device_tz) + ";\n"
        "Intl.DateTimeFormat = function () {\n"
        "    if (deviceTz === null) throw new Error('Intl unavailable');\n"
        "    return { resolvedOptions: () => ({ timeZone: deviceTz }) };\n"
        "};\n"
        + _extract_resolve_timezone()
        + "\nresolveTimezone(" + json.dumps(selected) + ").then((tz) => {\n"
        "    process.stdout.write(JSON.stringify({ tz, fetchCalls }));\n"
        "});\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(harness)
        harness_path = handle.name
    try:
        result = subprocess.run(
            [node, harness_path],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(harness_path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "resolveTimezone harness failed")
    return json.loads(result.stdout)


def test_auto_detect_uses_device_zone_without_ip_lookup():
    """Original failure: the IP lookup answered first and overrode the device zone."""
    result = _resolve("local", device_tz="Europe/Paris")
    assert result["tz"] == "Europe/Paris"
    assert result["fetchCalls"] == []


def test_zone_cached_from_an_earlier_ip_lookup_does_not_override_device():
    session = {"findfootball-resolved-timezone": "America/New_York"}
    result = _resolve("local", device_tz="Europe/Paris", session=session)
    assert result["fetchCalls"] == []
    assert result["tz"] == "Europe/Paris"


def test_user_selected_zone_is_kept():
    result = _resolve("Asia/Tokyo", device_tz="Europe/Paris")
    assert result["fetchCalls"] == []
    assert result["tz"] == "Asia/Tokyo"


@pytest.mark.parametrize("device_tz", [None, ""])
def test_falls_back_to_utc_when_device_zone_is_unavailable(device_tz):
    result = _resolve("local", device_tz=device_tz)
    assert result["fetchCalls"] == []
    assert result["tz"] == "UTC"


def test_served_frontend_never_calls_an_ip_lookup_service(client):
    js_files = sorted((REPO_ROOT / "frontend" / "js").glob("*.js"))
    assert js_files
    for path in js_files:
        response = client.get(f"/js/{path.name}")
        assert response.status_code == 200, path.name
        for host in IP_LOOKUP_HOSTS:
            assert host not in response.text, f"{path.name} calls {host}"
    for html in sorted((REPO_ROOT / "frontend").glob("*.html")):
        text = html.read_text(encoding="utf-8")
        for host in IP_LOOKUP_HOSTS:
            assert host not in text, f"{html.name} calls {host}"
