"""PYTEST_DONT_REWRITE

Read tier: topic watches against real caption data. ss_watch_validate (a draft and a saved watch)
and ss_watch_poll (first poll, then a second one that must not report the same hits again). The
watch file is a temporary file for this module only (the real one is never read or written), and
nothing is staged or written to SnapStream: polls only read. A test skips when no caption hits
exist for the words tried."""

from __future__ import annotations

from typing import Any, Dict, Optional, Set, Tuple

import pytest

from snapstream_mcp import server
from snapstream_mcp.watches import WatchStore
from tests_live.helpers import describe_error, usable_guid

WORDS = ("news", "weather", "president", "today")
VERDICTS = ("ok", "noisy", "no_hits")
_CACHE: Dict[str, Any] = {}


@pytest.fixture(scope="module")
def temp_watches(live, tmp_path_factory):
    """Point the runtime's watch store at a temporary file for this module, then put it back."""
    original = live.rt.watches
    live.rt.watches = WatchStore(tmp_path_factory.mktemp("watches") / "snapstream_watches.json")
    try:
        yield live.rt.watches
    finally:
        live.rt.watches = original


def _word(live) -> Optional[str]:
    """The first word with caption hits in the last 7 days (cached per run)."""
    if "word" in _CACHE:
        return _CACHE["word"]
    found = None
    for w in WORDS:
        out = live.run(server.ss_watch_validate(terms=[w], days=7, sample=0))
        live.assert_ok(out, f"ss_watch_validate {w!r}")
        if isinstance(out.get("hits"), int) and out["hits"] > 0:
            found = w
            break
    _CACHE["word"] = found
    return found


def _need_word(live) -> str:
    w = _word(live)
    if w is None:
        pytest.skip(f"no caption hits in the last 7 days for {', '.join(WORDS)}")
    return w


def test_validate_draft_shape(live, temp_watches):
    w = _need_word(live)
    out = live.run(server.ss_watch_validate(terms=[w], days=7, sample=5))
    live.assert_ok(out, "ss_watch_validate draft")
    q = out.get("query", "")
    assert q.startswith(f'"{w}"') and "-IS:CLIP" in q and "AFTER:" in q, "the draft query lacks the phrase, -IS:CLIP or AFTER:"
    assert out.get("type") == 4, "the search type was not sent as the integer 4 (captions)"
    assert out.get("verdict") in VERDICTS, f"unexpected verdict ({describe_error(out)})"
    assert isinstance(out.get("hits"), int) and out["hits"] > 0, "a word with hits counted zero"
    assert out.get("calls_used", 0) <= 2, "validate used more calls than count plus sample"
    sample = out.get("sample") or []
    assert sample, "hits were counted but the sample is empty"
    for row in sample:
        assert usable_guid(row.get("item_id")), "a sample row without a media item GUID"
        assert row.get("air_time"), "a sample row has no air_time (the hit's Date was not read)"
        for s in row.get("snippets", []):
            assert "untrusted_text" in s, "a snippet is not marked untrusted"
    assert out.get("untrusted_text_note"), "the sample has no untrusted-text note"


def test_validate_per_term_counts(live, temp_watches):
    w = _need_word(live)
    out = live.run(server.ss_watch_validate(terms=[w, "zzqxjv"], days=7, sample=0))
    live.assert_ok(out, "ss_watch_validate two terms")
    per = out.get("per_term_hits") or {}
    assert set(per) == {w, "zzqxjv"}, "per_term_hits does not list both terms"
    assert isinstance(per[w], int) and per[w] > 0, "the term with hits counted zero alone"
    assert per["zzqxjv"] == 0, "a nonsense term matched captions"
    assert out.get("hits", 0) >= per[w], "match any counted fewer hits than one of its terms"


def _keys(out: Dict[str, Any]) -> Set[Tuple[str, Any]]:
    keys = set()
    for r in out.get("results", []):
        for rec in r.get("recordings", []):
            for s in rec.get("snippets", []):
                keys.add((rec.get("item_id"), s.get("offset_seconds")))
    return keys


def test_poll_reports_once_and_moves_the_watermark(live, temp_watches):
    w = _need_word(live)
    added = server.ss_watch_add(name=f"live {w}", terms=[w], lookback_hours=6, overlap_minutes=0)
    live.assert_ok(added, "ss_watch_add (temporary file)")
    wid = added["watch"]["id"]
    before = temp_watches.get(wid)
    first = live.run(server.ss_watch_poll(wid, max_calls=20, max_scan=200, limit=10))
    live.assert_ok(first, "ss_watch_poll first")
    r = first["results"][0]
    assert r.get("status") in ("new_hits", "no_new_hits", "partial"), f"first poll status ({describe_error(r)})"
    assert first.get("calls_used", 0) <= 20, "the poll went over max_calls"
    stopped = (r.get("scan") or {}).get("stopped")
    if r["status"] == "partial":
        assert stopped in ("max_scan", "call_budget"), f"a partial poll stopped for {stopped!r}"
    else:
        # overlap_minutes=0: hit times (Date) must be readable, so paging ends at the watermark or the end.
        assert stopped in ("watermark", "end"), f"a complete poll stopped for {stopped!r}"
    assert '-IS:CLIP' in r.get("query", "") and "AFTER:" in r.get("query", ""), "the poll query lacks -IS:CLIP or AFTER:"
    for rec in r.get("recordings", []):
        assert usable_guid(rec.get("item_id")), "a recording row without a media item GUID"
        assert rec.get("air_time"), "a polled recording has no air_time (the hit's Date was not read)"
        assert all("untrusted_text" in s for s in rec.get("snippets", [])), "a snippet is not marked untrusted"
        sug = rec.get("clip_suggestion")
        if sug:
            a = sug["args"]
            assert sug["tool"] == "ss_stage_clip" and a["itemId"] == rec["item_id"], "clip suggestion for another item"
            assert a["end"] - a["start"] >= 1.0, "clip suggestion shorter than 1 s"
    after = temp_watches.get(wid)
    if r["status"] == "partial":
        assert after["watermark"] == before["watermark"], "a partial poll moved the watermark past unread hits"
        assert (after.get("resume") or {}).get("index", 0) > 0, "a partial poll saved no resume point"
    else:
        assert after["watermark"] != before["watermark"], "a successful poll did not move the watermark"
    assert after.get("last_error") is None, "a successful poll stored an error"
    if r.get("recordings"):
        item = r["recordings"][0]["item_id"]
        got = live.run(server.ss_get_media_item(item))
        live.assert_ok(got, "ss_get_media_item for a polled item_id")
        assert got.get("status") != "not_found_or_no_access", "a polled item_id is not a media item"

    second = live.run(server.ss_watch_poll(wid, force=True, max_calls=20, max_scan=200, limit=10))
    live.assert_ok(second, "ss_watch_poll second")
    r2 = second["results"][0]
    assert r2.get("status") in ("new_hits", "no_new_hits", "partial"), f"second poll status ({describe_error(r2)})"
    repeated = _keys(first) & _keys(second)
    assert not repeated, f"{len(repeated)} hit(s) were reported twice"
    assert wid in {x["id"] for x in server.ss_watch_list().get("watches", [])}, "the watch is missing from the list"
    assert server.ss_watch_remove(wid).get("status") == "removed", "the temporary watch could not be removed"
    assert live.rt.stager.pending()["count"] == 0, "a poll left a staged write"


def test_poll_unchanged_shortcut_or_note(live, temp_watches):
    w = _need_word(live)
    added = server.ss_watch_add(name=f"live short {w}", terms=[w], lookback_hours=1)
    live.assert_ok(added, "ss_watch_add (temporary file)")
    wid = added["watch"]["id"]
    try:
        live.assert_ok(live.run(server.ss_watch_poll(wid, max_calls=10, max_scan=100)), "ss_watch_poll warm-up")
        out = live.run(server.ss_watch_poll(wid, max_calls=10, max_scan=100))
        live.assert_ok(out, "ss_watch_poll repeat")
        r = out["results"][0]
        if out.get("last_change") is None:
            assert out.get("last_change_note"), "GetLastChange gave nothing and no note says why"
            assert any("shortcut" in n for n in r.get("notes", [])), "no note that the shortcut was skipped"
        else:
            assert r.get("status") in ("unchanged", "new_hits", "no_new_hits", "partial"), f"repeat poll status ({describe_error(r)})"
            if r["status"] == "unchanged":
                assert r.get("calls_used") == 0, "an unchanged watch still searched"
    finally:
        server.ss_watch_remove(wid)
