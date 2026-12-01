"""PYTEST_DONT_REWRITE

Read tier: the scheduling read tools against real guide data. ss_find_airings (guide search in a
time window with channel names and server-local times) and ss_check_schedule (duplicates,
overlaps, conflicts and the tuner estimate) for an airing, a series and a time window. Nothing is
staged or written. A test skips when the instance has no guide data for the words tried."""

from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional

import pytest

from snapstream_mcp import server
from tests_live.helpers import describe_error, usable_guid

GUIDE_WORDS = ("news", "today", "live", "weather")
WINDOW_HOURS = 24
_CACHE: Dict[str, Any] = {}


def _iso(s: Any) -> Optional[_dt.datetime]:
    if not isinstance(s, str):
        return None
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _window():
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    end = now + _dt.timedelta(hours=WINDOW_HOURS)
    return now, end, now.isoformat().replace("+00:00", "Z"), end.isoformat().replace("+00:00", "Z")


def _found(live) -> Optional[Dict[str, Any]]:
    """The first ss_find_airings answer with rows, over the common words (cached per run)."""
    cache = _CACHE
    if "sched_find" in cache:
        return cache["sched_find"]
    _now, _end, start, end = _window()
    hit: Optional[Dict[str, Any]] = None
    for w in GUIDE_WORDS:
        out = live.run(server.ss_find_airings(w, start=start, end=end, limit=10, max_scan=200))
        live.assert_ok(out, f"ss_find_airings {w!r}")
        if out.get("airings"):
            hit = {"word": w, "start": start, "end": end, "out": out}
            break
    cache["sched_find"] = hit
    return hit


def _need_rows(live) -> Dict[str, Any]:
    hit = _found(live)
    if hit is None:
        pytest.skip(f"no guide airings in the next {WINDOW_HOURS} h for {', '.join(GUIDE_WORDS)}")
    return hit


def test_find_airings_rows_are_in_window(live):
    hit = _need_rows(live)
    out = hit["out"]
    assert out.get("method") == "Search/SearchAirings", "ss_find_airings: wrong method"
    begin, finish = _iso(hit["start"]), _iso(hit["end"])
    rows: List[Dict[str, Any]] = out["airings"]
    assert len(rows) <= 10 and out.get("returned") == len(rows), "ss_find_airings: returned does not match the rows"
    starts = []
    for r in rows:
        assert usable_guid(r.get("airing_id")), "a row without an airing GUID"
        s, e = _iso(r.get("start")), _iso(r.get("end"))
        assert s is not None and e is not None, "a row without ISO start and end"
        assert s < finish and e > begin, "a row does not overlap the window"
        assert isinstance(r.get("channel"), dict) and r["channel"].get("id"), "a row without a channel id"
        if out.get("server_time_zone"):
            assert isinstance(r.get("start_server_local"), str), "server zone known but no start_server_local"
        starts.append(s)
    assert starts == sorted(starts), "rows are not sorted by start time"
    named = [r for r in rows if r["channel"].get("name") or r["channel"].get("callsign")]
    assert named, "no row carries a channel name or callsign"


def test_find_airings_channel_filter(live):
    hit = _need_rows(live)
    row = next((r for r in hit["out"]["airings"] if r["channel"].get("callsign") or r["channel"].get("name")), None)
    if row is None:
        pytest.skip("no row with a channel name to filter on")
    ch = row["channel"]
    out = live.run(server.ss_find_airings(hit["word"], start=hit["start"], end=hit["end"], channel=ch["id"], limit=10, max_scan=200))
    live.assert_ok(out, "ss_find_airings channel=<id>")
    assert out.get("airings"), "filtering on a channel id from the results returned nothing"
    assert all(r["channel"].get("id", "").lower() == ch["id"].lower() for r in out["airings"]), "a row from another channel came back"


def test_find_airings_title_type_sends_flag(live):
    _now, _end, start, end = _window()
    out = live.run(server.ss_find_airings("news", start=start, end=end, type="title", limit=3, max_scan=100))
    live.assert_ok(out, "ss_find_airings type=title")
    assert out.get("type") == 2, "type title was not sent as 2"
    assert out.get("scanned_hits", 0) <= 100, "max_scan was not respected"


def test_check_schedule_for_found_airing(live):
    hit = _need_rows(live)
    row = hit["out"]["airings"][0]
    out = live.run(server.ss_check_schedule(airingId=row["airing_id"]))
    live.assert_ok(out, "ss_check_schedule airingId")
    assert isinstance(out.get("already_scheduled"), bool), "already_scheduled is not a boolean"
    assert out.get("airing", {}).get("airing_id", "").lower() == row["airing_id"].lower(), "the check read another airing"
    sc = out.get("scanned") or {}
    assert isinstance(sc.get("recordings"), int), f"no recordings scan ({describe_error(out)})"
    assert "recordings_error" not in sc, f"the recordings scan failed: {sc.get('recordings_error')}"
    t = out.get("tuners") or {}
    assert isinstance(t.get("peak_overlapping_recordings"), int), "no peak overlap count for the airing window"
    assert "tuner_parts" in t or t.get("note"), "tuners has neither a count nor a note"
    if row.get("schedule_status") in ("WillRecord", "CurrentlyRecording"):
        assert out["already_scheduled"] is True, "the guide says scheduled but the check does not"


def test_check_schedule_for_discovered_airing(live, airing):
    out = live.run(server.ss_check_schedule(airingId=airing["Id"]))
    live.assert_ok(out, "ss_check_schedule discovered airing")
    assert isinstance(out.get("already_scheduled"), bool), "already_scheduled is not a boolean"


def test_check_schedule_for_series(live):
    hit = _need_rows(live)
    row = next((r for r in hit["out"]["airings"] if r.get("series_id")), None)
    if row is None:
        pytest.skip("no airing with a series id among the rows")
    out = live.run(server.ss_check_schedule(seriesId=row["series_id"]))
    live.assert_ok(out, "ss_check_schedule seriesId")
    sc = out.get("scanned") or {}
    assert isinstance(sc.get("recording_jobs"), int), "the series check did not scan recording jobs"
    assert "recording_jobs_error" not in sc, f"the recording jobs scan failed: {sc.get('recording_jobs_error')}"
    for job in out.get("existing_jobs") or []:
        if job.get("job_type") == "SeriesRecordingJob":
            assert job.get("series_job_type") in ("All", "FirstRun", "Timeslot", "Once", "None"), (
                "a series job row has no readable SeriesRecordingJobType (duplicate checks depend on it)"
            )


def test_check_schedule_for_window(live):
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    start = now.isoformat().replace("+00:00", "Z")
    end = (now + _dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    out = live.run(server.ss_check_schedule(start=start, end=end))
    live.assert_ok(out, "ss_check_schedule window")
    assert out.get("window", {}).get("start") == start, "the window start was not kept"
    t = out.get("tuners") or {}
    assert isinstance(t.get("peak_overlapping_recordings"), int), "no peak overlap count for the window"
    for r in out.get("overlapping_recordings") or []:
        s, e = _iso(r.get("start")), _iso(r.get("end"))
        assert s is not None and e is not None, "an overlapping recording without ISO times"
