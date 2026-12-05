"""GET / embeds the feed in a JSON data island that provider text cannot escape (#212)."""
import json
from html.parser import HTMLParser

import pytest

ISLAND_OPEN = '<script id="initial-fixtures-data" type="application/json">'


class _Scripts(HTMLParser):
    """Split the page into <script> elements the way the HTML tokenizer does."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._current = {"attrs": dict(attrs), "text": ""}
            self.scripts.append(self._current)

    def handle_data(self, data):
        if self._current is not None:
            self._current["text"] += data

    def handle_endtag(self, tag):
        if tag == "script":
            self._current = None


def _feed(**fixture):
    return {"updated_at": "2026-12-04T09:00:00Z", "total_fixtures": 1, "fixtures": [fixture]}


def _serve(client, monkeypatch, payload):
    monkeypatch.setattr("backend.routers.pages.load_precalculated_feed_cache", lambda: payload)
    response = client.get("/")
    assert response.status_code == 200
    return response.text


def _island_body(html):
    """Raw island text up to the first end-tag opener, where a browser would stop reading."""
    return html.split(ISLAND_OPEN, 1)[1].split("</script", 1)[0]


def test_script_end_tag_in_a_team_name_cannot_close_the_island(client, monkeypatch):
    payload = _feed(home_team="</script><script>window.__pwned = 1</script>", away_team="Arsenal")
    parser = _Scripts()
    parser.feed(_serve(client, monkeypatch, payload))
    parser.close()

    inline = [script for script in parser.scripts if "src" not in script["attrs"]]
    assert [script["attrs"].get("id") for script in inline] == ["initial-fixtures-data"]
    assert json.loads(inline[0]["text"]) == payload


@pytest.mark.parametrize(
    "hostile",
    [
        "</script><script>alert(1)</script>",
        "<!--<script>",
        "Cup\u2028Final\u2029Leg & <b>replay</b> -->",
        "C:\\</script>\\u003c",
    ],
    ids=["script-end-tag", "comment-opener", "line-separators", "backslash-before-tag"],
)
def test_hostile_feed_text_round_trips_through_the_island(client, monkeypatch, hostile):
    payload = _feed(home_team=hostile, away_team="Arsenal", competition=hostile)
    body = _island_body(_serve(client, monkeypatch, payload))

    for raw in ("<", ">", "&", "\u2028", "\u2029"):
        assert raw not in body
    assert json.loads(body) == payload


def test_accented_names_stay_readable_utf8_in_the_island(client, monkeypatch):
    payload = _feed(home_team="1. FC K\u00f6ln", away_team="Atl\u00e8tic Club d'Escaldes")
    html = _serve(client, monkeypatch, payload)

    assert "1. FC K\u00f6ln" in html
    assert "Atl\u00e8tic Club d'Escaldes" in html
    assert json.loads(_island_body(html)) == payload
