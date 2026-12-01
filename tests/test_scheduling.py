"""Scheduling tools: ss_find_airings, ss_check_schedule and ss_stage_recording, plus the pure
helpers in snapstream_mcp.scheduling. Offline: every response is a fixture shaped like the
OpenAPI schemas (GuideSearchRequestResult, Airing, Channel, Recording, SeriesRecordingJob,
Tuple<Guid, string, TunerType>[])."""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json

import httpx
import pytest

from snapstream_mcp import scheduling as sched
from snapstream_mcp import server
from snapstream_mcp.servertime import ServerTime
from snapstream_mcp.staging import verify_hint

from .conftest import FAKE_API_KEY, FAKE_CLIENT_SECRET, dump, no_secrets, run, use_policy

UTC = _dt.timezone.utc
NOW = _dt.datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
EMPTY = "00000000-0000-0000-0000-000000000000"
MIN_DATE = "/Date(-62135596800000)/"

SERIES_ID = "5e5e5e5e-0000-4000-8000-000000000001"
EPISODE_ID = "e9e9e9e9-0000-4000-8000-000000000002"
AIRING_ID = "a1a1a1a1-0000-4000-8000-000000000003"
AIRING_LATER = "a2a2a2a2-0000-4000-8000-000000000004"
AIRING_PAST = "a3a3a3a3-0000-4000-8000-000000000005"
MOVIE_AIRING = "a4a4a4a4-0000-4000-8000-000000000006"
MOVIE_ID = "6d6d6d6d-0000-4000-8000-000000000007"
CH_KPRC = "c1c1c1c1-0000-4000-8000-000000000008"
CH_KHOU = "c2c2c2c2-0000-4000-8000-000000000009"
JOB_ID = "b1b1b1b1-0000-4000-8000-00000000000a"
REC_SAME = "d1d1d1d1-0000-4000-8000-00000000000b"
REC_OTHER = "d2d2d2d2-0000-4000-8000-00000000000c"
REC_CONFLICT = "d3d3d3d3-0000-4000-8000-00000000000d"
TUNERS = [
    {"m_Item1": "f1f1f1f1-0000-4000-8000-000000000001", "m_Item2": "Tuner 1 part 1", "m_Item3": 0},
    {"m_Item1": "f1f1f1f1-0000-4000-8000-000000000002", "m_Item2": "Tuner 1 part 2", "m_Item3": 0},
]


def wcf(dt: _dt.datetime) -> str:
    return f"/Date({int(dt.timestamp() * 1000)})/"


def at(hours: float) -> _dt.datetime:
    return NOW + _dt.timedelta(hours=hours)


def channel(cid=CH_KPRC, name="NBC 2 Houston", callsign="KPRC", number=2):
    return {
        "Id": cid, "Name": name, "Callsign": callsign, "Affiliation": "NBC", "ChannelType": 0,
        "Deleted": False, "Display": True, "GuideDataChannel": number, "PhysicalChannel": 0,
        "IsCustom": False, "ContextId": EMPTY,
    }


def airing(aid=AIRING_ID, title="Meet the Press", start=2.0, minutes=60, cid=CH_KPRC, **over):
    a = {
        "Id": aid, "Title": title, "EpisodeTitle": "Episode 12", "ChannelId": cid,
        "StartTime": wcf(at(start)), "EndTime": wcf(at(start) + _dt.timedelta(minutes=minutes)),
        "SeriesId": SERIES_ID, "SeriesTitle": title, "EpisodeId": EPISODE_ID, "MovieId": EMPTY,
        "FirstRun": True, "IsGeneric": False, "IsHD": True, "IsSports": False, "Type": 1,
        "ScheduleStatus": 0, "RecordingJobId": EMPTY, "RecordingId": EMPTY, "RecordingJobType": 6,
        "OriginalAirDate": MIN_DATE, "Description": "Political talk. " * 40, "Genre": "News", "Rating": "TV-G",
    }
    a.update(over)
    return a


def hit(a, ch=None):
    h = {"Airing": a, "Highlighted_AiringTitle": "<em>" + a["Title"] + "</em>"}
    if ch is not None:
        h["Channel"] = ch
    return h


def search_result(hits, total=None):
    return {"SearchAiringsResult": {"NumberOfResults": len(hits) if total is None else total, "Results": hits}}


def recording(rid, aid, start, minutes=60, status=0, cid=CH_KPRC, callsign="KPRC", title="Other Show", **over):
    r = {
        "Id": rid, "AiringId": aid, "Title": title, "Callsign": callsign, "ChannelId": cid, "JobId": JOB_ID,
        "SeriesId": EMPTY, "EpisodeId": EMPTY, "StatusId": status, "TunerId": EMPTY, "TunerPartId": EMPTY,
        "TargetStartTime": wcf(at(start)), "TargetEndTime": wcf(at(start) + _dt.timedelta(minutes=minutes)),
        "GuideStartTime": wcf(at(start)), "GuideEndTime": wcf(at(start) + _dt.timedelta(minutes=minutes)),
        "ActualStartTime": MIN_DATE, "ActualEndTime": MIN_DATE,
    }
    r.update(over)
    return r


def series_job(jid=JOB_ID, series=SERIES_ID, any_channel=False):
    return {
        "__type": "SeriesRecordingJob:#SnapStream.Services", "Id": jid, "Title": "Meet the Press",
        "SeriesId": series, "ChannelId": CH_KPRC, "AnyChannel": any_channel, "Enabled": True, "TypeId": 1,
        "SeriesRecordingJobType": 0, "AiringId": EMPTY, "TimeslotStartTime": MIN_DATE,
    }


@pytest.fixture
def sched_rt(rt, monkeypatch):
    """The rt runtime with a fixed clock for the scheduling tools and a known server zone."""
    monkeypatch.setattr(server, "_now", lambda: NOW)
    rt.server_time = ServerTime("-06:00")
    return rt


def body_of(api, method):
    return [json.loads(r.content or b"{}") for r in api.api_requests if r.url.path.endswith("/" + method)]


def route_airing(api, a, ch=None):
    api.routes[("Scheduler", "GetAiring")] = {"GetAiringResult": a}
    api.routes[("Scheduler", "GetChannel")] = {"GetChannelResult": ch or channel()}


def route_schedule(api, recordings=(), jobs=(), tuners=None):
    api.routes[("Scheduler", "GetCurrentAndUpcomingRecordings")] = {"GetCurrentAndUpcomingRecordingsResult": list(recordings)}
    api.routes[("Scheduler", "GetRecordingJobs")] = {"GetRecordingJobsResult": list(jobs)}
    if tuners is not None:
        api.routes[("Scheduler", "GetAllTunerPartProperties")] = {"GetAllTunerPartPropertiesResult": tuners}


# ------------------------------------------------------------------ helpers
def test_resolve_window_defaults_and_limits():
    s, e = sched.resolve_window("", "", NOW)
    assert s == NOW and e == NOW + _dt.timedelta(days=7)
    s, e = sched.resolve_window("now", "2026-12-02T06:00:00-06:00", NOW)
    assert s == NOW and e == _dt.datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    s, _e = sched.resolve_window("2026-12-03T00:00:00", "", NOW)  # no zone means UTC
    assert s == _dt.datetime(2026, 12, 3, tzinfo=UTC)
    for start, end, needle in (
        ("2026-12-03T00:00:00Z", "2026-12-02T00:00:00Z", "after start"),
        ("now", "2027-02-01T00:00:00Z", "31 days"),
        ("tomorrow", "", "ISO 8601"),
    ):
        with pytest.raises(ValueError, match=needle):
            sched.resolve_window(start, end, NOW)


def test_channel_matching():
    ch = sched.channel_info(channel())
    assert ch == {"id": CH_KPRC, "name": "NBC 2 Houston", "callsign": "KPRC", "number": 2}
    assert sched.channel_matches(ch, "kprc") and sched.channel_matches(ch, "2") and sched.channel_matches(ch, "houston")
    assert sched.channel_matches(ch, CH_KPRC.upper()) and not sched.channel_matches(ch, CH_KHOU)
    assert not sched.channel_matches(ch, "KHOU") and not sched.channel_matches(ch, "12")
    assert sched.channel_label(ch) == f"NBC 2 Houston (KPRC, 2) {CH_KPRC}"


def test_peak_concurrency_and_tuner_count():
    w = [(at(0), at(2)), (at(1), at(3)), (at(2), at(4)), (at(1.5), at(1.75))]
    assert sched.peak_concurrency(w, at(0), at(5)) == 3
    assert sched.peak_concurrency(w, at(3.5), at(5)) == 1  # clipped to the window
    assert sched.peak_concurrency([(at(0), at(1)), (at(1), at(2))], at(0), at(2)) == 1  # back to back
    assert sched.tuner_part_count(TUNERS + [dict(TUNERS[0])]) == 2
    assert sched.tuner_part_count([{"Item1": "f1f1f1f1-0000-4000-8000-000000000009"}]) == 1
    assert sched.tuner_part_count(None) is None


def test_recording_times_fall_back():
    r = {"TargetStartTime": None, "JobStartTime": "2026-12-02T01:00:00Z", "JobEndTime": "2026-12-02T02:00:00Z"}
    assert sched.recording_times(r) == (at(1), at(2))
    assert sched.recording_times({}) == (None, None)


def test_when_line_shows_utc_and_server_local():
    line = sched.when_line("Start:", at(2), ServerTime("-06:00"))
    assert line == "Start:       2026-12-02T02:00:00Z UTC | 2026-12-01T20:00:00 server-local -06:00 (setting)"
    unknown = sched.when_line("Start:", at(2), ServerTime(""))
    assert "2026-12-02T02:00:00Z UTC" in unknown and "server-local unknown" in unknown


def test_schedule_tool_methods_are_scheduling_profile_writes(catalog):
    from snapstream_mcp.writepolicy import PROFILE_METHODS, SCHEDULE_TOOL_METHODS

    modes = {f"Scheduler/{m}" for ms in sched.RECORD_MODES.values() for m in ms}
    assert modes == set(SCHEDULE_TOOL_METHODS) <= PROFILE_METHODS["scheduling"]
    for key in SCHEDULE_TOOL_METHODS:
        assert catalog.get(*key.split("/")).access == "write", key


# ------------------------------------------------------------ ss_find_airings
def test_find_airings_window_channels_and_times(sched_rt, api):
    api.routes[("Search", "SearchAirings")] = search_result([
        hit(airing(AIRING_LATER, start=30.0), channel(CH_KHOU, "KHOU 11", "KHOU", 11)),
        hit(airing(AIRING_ID, start=2.0, ScheduleStatus=1, RecordingJobId=JOB_ID), channel()),
        hit(airing(AIRING_PAST, start=-5.0), channel()),            # ended before the window
        hit(airing(AIRING_ID, start=2.0), channel()),               # duplicate hit
        hit(airing("a5a5a5a5-0000-4000-8000-000000000010", start=-0.5), channel()),  # in progress
    ])
    out = run(server.ss_find_airings("Meet the Press", end="2026-12-03T00:00:00Z", type="title"))
    assert "error" not in out, out
    sent = body_of(api, "SearchAirings")
    assert sent == [{"search": "Meet the Press", "index": 0, "count": 100, "type": 2, "highlightStart": "", "highlightEnd": ""}]
    assert out["matched"] == 2 and out["returned"] == 2 and out["scanned_hits"] == 5 and out["total_hits"] == 5
    first, second = out["airings"]
    assert first["in_progress"] is True and first["start"] == "2026-12-01T23:30:00Z"
    assert second["airing_id"] == AIRING_ID and second["schedule_status"] == "WillRecord"
    assert second["recording_job_id"] == JOB_ID and second["first_run"] is True and second["minutes"] == 60
    assert second["channel"] == {"id": CH_KPRC, "name": "NBC 2 Houston", "callsign": "KPRC", "number": 2}
    assert second["start"] == "2026-12-02T02:00:00Z" and second["start_server_local"] == "2026-12-01T20:00:00"
    assert second["end_server_local"] == "2026-12-01T21:00:00" and second["series_id"] == SERIES_ID
    assert "description" not in second and "movie_id" not in second
    assert out["window"] == {"start": "2026-12-02T00:00:00Z", "end": "2026-12-03T00:00:00Z"}
    assert out["server_time_zone"] == "-06:00" and "more_hits_unscanned" not in out


def test_find_airings_channel_filter_and_missing_channel_names(sched_rt, api):
    api.routes[("Search", "SearchAirings")] = search_result([
        hit(airing(AIRING_ID, start=2.0, cid=CH_KPRC)),
        hit(airing(AIRING_LATER, start=3.0, cid=CH_KHOU)),
    ])
    api.routes[("Scheduler", "GetChannelsFromList")] = {"GetChannelsFromListResult": [
        channel(), channel(CH_KHOU, "KHOU 11", "KHOU", 11),
    ]}
    out = run(server.ss_find_airings("press", channel="khou"))
    assert [r["airing_id"] for r in out["airings"]] == [AIRING_LATER]
    assert out["airings"][0]["channel"]["name"] == "KHOU 11"
    assert body_of(api, "GetChannelsFromList") == [{"channelList": sorted([CH_KPRC, CH_KHOU])}]
    out = run(server.ss_find_airings("press", channel="Houston"))
    assert [r["airing_id"] for r in out["airings"]] == [AIRING_ID]


def test_find_airings_pages_and_reports_unscanned(sched_rt, api):
    def page(request):
        b = json.loads(request.content)
        hits = [hit(airing(f"a6a6a6a6-0000-4000-8000-{b['index'] + i:012d}", start=200.0), channel()) for i in range(b["count"])]
        return httpx.Response(200, json=search_result(hits, total=450))
    api.routes[("Search", "SearchAirings")] = page
    out = run(server.ss_find_airings("news", max_scan=250))
    assert [(b["index"], b["count"]) for b in body_of(api, "SearchAirings")] == [(0, 100), (100, 100), (200, 50)]
    assert out["scanned_hits"] == 250 and out["matched"] == 0 and out["more_hits_unscanned"] is True
    assert any("first 250 of 450" in n for n in out["notes"])


def test_find_airings_stops_on_last_page(sched_rt, api):
    api.routes[("Search", "SearchAirings")] = search_result([hit(airing(), channel())], total=1)
    out = run(server.ss_find_airings("press"))
    assert len(body_of(api, "SearchAirings")) == 1 and "more_hits_unscanned" not in out


def test_find_airings_first_run_details_and_limit(sched_rt, api):
    api.routes[("Search", "SearchAirings")] = search_result([
        hit(airing(AIRING_ID, start=2.0, FirstRun=False), channel()),
        hit(airing(AIRING_LATER, start=3.0), channel()),
        hit(airing("a7a7a7a7-0000-4000-8000-000000000011", start=4.0), channel()),
    ])
    out = run(server.ss_find_airings("press", first_run_only=True, details=True, limit=1))
    assert out["matched"] == 2 and out["returned"] == 1 and out["airings"][0]["airing_id"] == AIRING_LATER
    row = out["airings"][0]
    assert row["description"].endswith("...") and len(row["description"]) == sched.DESCRIPTION_CHARS + 3
    assert row["genre"] == "News" and row["hd"] is True and "original_air_date" not in row  # min date is unset
    assert any("1 more matching" in n for n in out["notes"])


@pytest.mark.parametrize("kwargs,needle", [
    ({"search": "  "}, "non-empty"),
    ({"search": "x", "type": "actors"}, "unknown search type"),
    ({"search": "x", "start": "2026-12-05T00:00:00Z", "end": "2026-12-04T00:00:00Z"}, "after start"),
    ({"search": "x", "end": "next week"}, "ISO 8601"),
])
def test_find_airings_refuses_bad_input_without_calls(sched_rt, api, kwargs, needle):
    out = run(server.ss_find_airings(**kwargs))
    assert out["kind"] == "invalid_argument" and needle in out["error"] and api.requests == []


def test_find_airings_returns_first_page_error(sched_rt, api):
    api.routes[("Search", "SearchAirings")] = httpx.Response(500, text="boom")
    out = run(server.ss_find_airings("press"))
    assert "error" in out and "airings" not in out


def test_find_airings_unknown_zone_notes_it(rt, api, monkeypatch):
    monkeypatch.setattr(server, "_now", lambda: NOW)
    rt.server_time = ServerTime("")
    api.routes[("Search", "SearchAirings")] = search_result([hit(airing(), channel())])
    out = run(server.ss_find_airings("press"))
    assert "start_server_local" not in out["airings"][0] and out["server_time_zone"] is None
    assert any("SNAPSTREAM_SERVER_TZ" in n for n in out["notes"])


# ---------------------------------------------------------- ss_check_schedule
def test_check_airing_duplicates_conflicts_and_tuners(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, recordings=[
        recording(REC_SAME, AIRING_ID, 2.0, title="Meet the Press"),
        recording(REC_OTHER, "a8a8a8a8-0000-4000-8000-000000000012", 30.0, title="Meet the Press",
                  EpisodeId=EPISODE_ID, SeriesId=SERIES_ID, StatusId=12),
        recording(REC_CONFLICT, "a9a9a9a9-0000-4000-8000-000000000013", 1.5, status=10, title="Evening News"),
        recording("d4d4d4d4-0000-4000-8000-00000000000e", "aaaaaaaa-0000-4000-8000-000000000014", 2.25, title="Weather"),
        recording("d5d5d5d5-0000-4000-8000-00000000000f", "abababab-0000-4000-8000-000000000015", 9.0, title="Late"),
    ], jobs=[series_job(), series_job("b2b2b2b2-0000-4000-8000-000000000016", "5e5e5e5e-0000-4000-8000-0000000000ff")],
        tuners=TUNERS)
    out = run(server.ss_check_schedule(airingId=AIRING_ID))
    assert "error" not in out, out
    assert out["already_scheduled"] is True
    assert [d["recording_id"] for d in out["duplicates"]] == [REC_SAME]
    assert [r["recording_id"] for r in out["same_episode_elsewhere"]] == [REC_OTHER]
    assert out["same_episode_elsewhere"][0]["status"] == "RecordingAtAnotherTime"
    assert [c["recording_id"] for c in out["conflicts"]] == [REC_CONFLICT] and out["conflicts"][0]["status"] == "Conflicted"
    assert {r["title"] for r in out["overlapping_recordings"]} == {"Evening News", "Weather"}
    assert [j["job_id"] for j in out["existing_jobs"]] == [JOB_ID] and out["existing_jobs"][0]["job_type"] == "SeriesRecordingJob"
    t = out["tuners"]
    assert t["tuner_parts"] == 2 and t["peak_overlapping_recordings"] == 2 and t["free_at_peak"] == 0
    assert t["estimate"].startswith("likely no free tuner")
    assert out["airing"]["channel"]["callsign"] == "KPRC" and out["airing"]["start_server_local"] == "2026-12-01T20:00:00"
    assert out["scanned"] == {
        "recordings": 5, "recordings_method": "Scheduler/GetCurrentAndUpcomingRecordings", "recordings_complete": True,
        "recording_jobs": 2, "recording_jobs_complete": True,
    }
    assert not any(k.startswith("_") for k in out)
    assert body_of(api, "GetCurrentAndUpcomingRecordings")[0] == {"index": 0, "count": 200, "filters": None, "sorts": None}
    assert body_of(api, "GetAiring") == [{"id": AIRING_ID}] and body_of(api, "GetChannel") == [{"channelId": CH_KPRC}]
    assert no_secrets(dump(out))


def test_check_uses_guide_schedule_status(sched_rt, api):
    route_airing(api, airing(ScheduleStatus=4, RecordingJobId=JOB_ID))
    route_schedule(api, tuners=TUNERS)
    out = run(server.ss_check_schedule(airingId=AIRING_ID))
    assert out["already_scheduled"] is True
    assert out["duplicates"] == [{"airing_id": AIRING_ID, "schedule_status": "Conflicted", "why": "the guide marks this airing as scheduled", "job_id": JOB_ID}]
    assert out["conflicts"][0]["why"] == "the guide marks this airing Conflicted"
    assert out["tuners"]["free_at_peak"] == 2 and out["tuners"]["estimate"].startswith("a tuner is likely free")


def test_check_falls_back_to_upcoming_recordings(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, tuners=TUNERS)
    api.routes[("Scheduler", "GetCurrentAndUpcomingRecordings")] = httpx.Response(403, json={"message": "Forbidden"})
    api.routes[("Scheduler", "GetUpcomingRecordings")] = {"GetUpcomingRecordingsResult": [recording(REC_SAME, AIRING_ID, 2.0)]}
    out = run(server.ss_check_schedule(airingId=AIRING_ID))
    assert out["scanned"]["recordings_method"] == "Scheduler/GetUpcomingRecordings" and out["already_scheduled"] is True


def test_check_reports_tuner_count_unavailable(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api)
    api.routes[("Scheduler", "GetAllTunerPartProperties")] = httpx.Response(
        200, content=b"", headers={"CustomError": "VGhpcyB1c2VyIGlzIG1pc3NpbmcgRWRpdFNldHRpbmdzLg=="}
    )
    out = run(server.ss_check_schedule(airingId=AIRING_ID))
    assert "tuner_parts" not in out["tuners"] and "EditSettings" in out["tuners"]["note"]
    assert out["tuners"]["peak_overlapping_recordings"] == 0 and out["already_scheduled"] is False


def test_check_scan_limit_marks_partial(sched_rt, api):
    sched_rt.settings = dataclasses.replace(sched_rt.settings, schedule_scan_limit=2)
    route_airing(api, airing())
    route_schedule(api, recordings=[recording(f"d6d6d6d6-0000-4000-8000-{i:012d}", EMPTY, 50.0) for i in range(2)], tuners=TUNERS)
    out = run(server.ss_check_schedule(airingId=AIRING_ID))
    assert out["scanned"]["recordings_complete"] is False and any("stopped at 2" in n for n in out["notes"])
    assert body_of(api, "GetCurrentAndUpcomingRecordings") == [{"index": 0, "count": 2, "filters": None, "sorts": None}]


def test_check_series_only(sched_rt, api):
    route_schedule(api, recordings=[
        recording(REC_SAME, AIRING_ID, 2.0, SeriesId=SERIES_ID, title="Meet the Press"),
        recording(REC_CONFLICT, AIRING_LATER, 26.0, status=10, SeriesId=SERIES_ID, title="Meet the Press"),
    ], jobs=[series_job(any_channel=True)])
    out = run(server.ss_check_schedule(seriesId=SERIES_ID))
    assert [r["recording_id"] for r in out["series_recordings"]] == [REC_SAME, REC_CONFLICT]
    assert [c["recording_id"] for c in out["conflicts"]] == [REC_CONFLICT]
    assert out["existing_jobs"][0]["any_channel"] is True and "tuners" not in out and "window" not in out
    assert "Scheduler/GetAiring" not in api.paths() and "Scheduler/GetAllTunerPartProperties" not in api.paths()


def test_check_window_only(sched_rt, api):
    route_schedule(api, recordings=[recording(REC_OTHER, AIRING_LATER, 1.0, minutes=120)], tuners=TUNERS)
    out = run(server.ss_check_schedule(start="2026-12-02T02:00:00Z", end="2026-12-02T03:00:00Z"))
    assert out["window"]["start_server_local"] == "2026-12-01T20:00:00"
    assert [r["recording_id"] for r in out["overlapping_recordings"]] == [REC_OTHER]
    assert out["tuners"]["peak_overlapping_recordings"] == 1 and "Scheduler/GetRecordingJobs" not in api.paths()


@pytest.mark.parametrize("kwargs,needle", [
    ({}, "Pass airingId"),
    ({"airingId": "not-a-guid"}, "airingId must be a GUID"),
    ({"seriesId": "123"}, "seriesId must be a GUID"),
    ({"start": "2026-12-03T00:00:00Z", "end": "2026-12-02T00:00:00Z"}, "after start"),
])
def test_check_refuses_bad_input_without_calls(sched_rt, api, kwargs, needle):
    out = run(server.ss_check_schedule(**kwargs))
    assert out["kind"] == "invalid_argument" and needle in out["error"] and api.requests == []


def test_check_airing_not_found(sched_rt, api):
    api.routes[("Scheduler", "GetAiring")] = {"GetAiringResult": None}
    out = run(server.ss_check_schedule(airingId=AIRING_ID))
    assert out["kind"] == "not_found_or_no_access" and "ss_find_airings" in out["error"]


# --------------------------------------------------------- ss_stage_recording
def test_stage_once_preview_and_payload(sched_rt, api, settings):
    route_airing(api, airing())
    route_schedule(api, recordings=[recording(REC_CONFLICT, AIRING_LATER, 1.5, status=10, title="Evening News")], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, notes="for the debate package", reason="producer request"))
    assert out["status"] == "staged", out
    assert out["method"] == "Scheduler/RecordAiring"
    assert not any(p.endswith("/RecordAiring") for p in api.paths())  # staging sends nothing
    sw = sched_rt.stager._staged[out["token"]]
    assert json.loads(sw.payload_json) == {
        "seriesId": SERIES_ID, "airingId": AIRING_ID, "waitForRebuild": False, "notes": "for the debate package",
    }
    p = out["preview"]
    for needle in (
        "Recording:   this airing only (Scheduler/RecordAiring)",
        "Airing:      Meet the Press - Episode 12",
        f"Channel:     NBC 2 Houston (KPRC, 2) {CH_KPRC}",
        "Start:       2026-12-02T02:00:00Z UTC | 2026-12-01T20:00:00 server-local -06:00 (setting)",
        "End:         2026-12-02T03:00:00Z UTC | 2026-12-01T21:00:00 server-local -06:00 (setting)",
        "Runs as:     the single SnapStream user mapped to this API client ID",
        "Duplicates:  none found",
        "!! CONFLICT: overlaps this time and is Conflicted (no tuner): Evening News on KPRC",
        "Overlapping: 1 other recording(s) in this time",
        "Tuners:      2 tuner part(s), peak 1 overlapping",
        "Checked:     1 current and upcoming recordings",
        f'ss_check_schedule(airingId="{AIRING_ID}")',
        "First run:   yes",
    ):
        assert needle in p, needle
    assert "waitForRebuild is true" not in p
    assert out["recording"]["conflicts"] == 1 and out["recording"]["start_server_local"] == "2026-12-01T20:00:00"
    staged = [json.loads(line) for line in settings.audit_file.read_text(encoding="utf-8").splitlines()]
    assert staged[-1]["event"] == "staged" and staged[-1]["method"] == "Scheduler/RecordAiring"
    assert no_secrets(dump(out))


def test_stage_movie_airing_uses_record_movie_airing(sched_rt, api):
    route_airing(api, airing(MOVIE_AIRING, title="Casablanca", Type=2, MovieId=MOVIE_ID, SeriesId=EMPTY, EpisodeId=EMPTY))
    route_schedule(api, tuners=TUNERS)
    out = run(server.ss_stage_recording(MOVIE_AIRING))
    assert out["method"] == "Scheduler/RecordMovieAiring"
    assert json.loads(sched_rt.stager._staged[out["token"]].payload_json) == {
        "movieId": MOVIE_ID, "airingId": MOVIE_AIRING, "waitForRebuild": False,
    }
    assert "Scheduler/GetRecordingJobs" in api.paths()  # movie jobs are checked too


def test_stage_refuses_duplicate_unless_allowed(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, recordings=[recording(REC_SAME, AIRING_ID, 2.0, title="Meet the Press")], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID))
    assert out["status"] == "refused" and out["kind"] == "already_scheduled"
    assert out["duplicates"][0]["recording_id"] == REC_SAME and sched_rt.stager.pending()["count"] == 0
    out = run(server.ss_stage_recording(AIRING_ID, allow_duplicate=True))
    assert out["status"] == "staged"
    assert "!! allow_duplicate=true" in out["preview"] and "!! DUPLICATE: this airing is already scheduled" in out["preview"]


def test_stage_series_all_and_existing_job(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, mode="series-all", anyChannel=True))
    assert out["method"] == "Scheduler/RecordSeriesAll"
    assert json.loads(sched_rt.stager._staged[out["token"]].payload_json) == {
        "seriesId": SERIES_ID, "channelId": CH_KPRC, "anyChannel": True, "waitForRebuild": False,
    }
    assert "Any channel: yes" in out["preview"] and "every airing of the series" in out["preview"]
    route_schedule(api, jobs=[series_job()], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, mode="series_first_run"))
    assert out["kind"] == "already_scheduled" and out["duplicates"][0]["job_id"] == JOB_ID


def test_stage_once_with_series_job_is_only_a_note(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, jobs=[series_job()], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID))
    assert out["status"] == "staged" and "Existing job: a recording job for this series" in out["preview"]


def test_stage_timeslot_frequency(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, mode="timeslot", frequency="daily"))
    assert json.loads(sched_rt.stager._staged[out["token"]].payload_json) == {
        "seriesId": SERIES_ID, "airingId": AIRING_ID, "anyChannel": False, "frequency": 4, "waitForRebuild": False,
    }
    assert "Frequency:   4 (Daily)" in out["preview"]


@pytest.mark.parametrize("kwargs,needle", [
    ({"airingId": AIRING_ID, "mode": "forever"}, "mode must be one of"),
    ({"airingId": "x"}, "airingId must be an airing GUID"),
    ({"airingId": AIRING_ID, "mode": "timeslot", "frequency": "hourly"}, "RecordingFrequency"),
])
def test_stage_refuses_bad_input_without_calls(sched_rt, api, kwargs, needle):
    out = run(server.ss_stage_recording(**kwargs))
    assert out["kind"] == "invalid_argument" and needle in out["error"] and api.requests == []


def test_stage_refuses_ended_and_seriesless_airings(sched_rt, api):
    route_schedule(api, tuners=TUNERS)
    route_airing(api, airing(start=-3.0))
    out = run(server.ss_stage_recording(AIRING_ID))
    assert "already ended" in out["error"] and sched_rt.stager.pending()["count"] == 0
    route_airing(api, airing(SeriesId=EMPTY, MovieId=EMPTY, Type=0))
    out = run(server.ss_stage_recording(AIRING_ID))
    assert "RecordManualJob" in out["error"]
    out = run(server.ss_stage_recording(AIRING_ID, mode="series_all"))
    assert "Use mode once" in out["error"] and sched_rt.stager.pending()["count"] == 0


def test_stage_profile_checks(sched_rt, api):
    names = lambda: {t.name for t in run(server.mcp.list_tools())}  # noqa: E731
    assert "ss_stage_recording" in names()
    use_policy(sched_rt, "clipping")
    assert "ss_stage_recording" not in names()
    out = run(server.ss_stage_recording(AIRING_ID))
    assert out["kind"] == "not_allowed_in_profile" and api.requests == []
    use_policy(sched_rt, "scheduling", "Scheduler/RecordAiring")
    assert "ss_stage_recording" in names()
    out = run(server.ss_stage_recording(AIRING_ID, mode="series_all"))
    assert out["kind"] == "not_allowed_in_profile" and api.requests == []
    route_airing(api, airing(MOVIE_AIRING, Type=2, MovieId=MOVIE_ID, SeriesId=EMPTY))
    route_schedule(api, tuners=TUNERS)
    out = run(server.ss_stage_recording(MOVIE_AIRING))  # a movie needs RecordMovieAiring, not on the list
    assert out["kind"] == "not_allowed_in_profile" and sched_rt.stager.pending()["count"] == 0
    use_policy(sched_rt, "none")
    assert "ss_stage_recording" not in names() and {"ss_find_airings", "ss_check_schedule"} <= names()


def test_commit_outcome_unknown_points_to_schedule_reads(sched_rt, api, settings):
    route_airing(api, airing())
    route_schedule(api, tuners=TUNERS)
    staged = run(server.ss_stage_recording(AIRING_ID))
    api.routes[("Scheduler", "RecordAiring")] = httpx.Response(504, json={"message": "Endpoint request timed out"})
    out = run(server.ss_commit_write(staged["token"], None))
    assert out["status"] == "outcome_unknown"
    assert out["verify_hint"].startswith("Check with Scheduler/GetCurrentAndUpcomingRecordings")
    assert "ss_check_schedule" in out["verify_hint"] and "GetRecordingJobs" in out["verify_hint"]
    assert body_of(api, "RecordAiring") == [{"seriesId": SERIES_ID, "airingId": AIRING_ID, "waitForRebuild": False}]


def test_commit_sends_the_staged_payload_once(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, tuners=TUNERS)
    staged = run(server.ss_stage_recording(AIRING_ID, mode="series_first_run"))
    api.routes[("Scheduler", "RecordSeriesFirstRun")] = {"RecordSeriesFirstRunResult": series_job()}
    out = run(server.ss_commit_write(staged["token"], None))
    assert out["status"] == "committed" and out["method"] == "Scheduler/RecordSeriesFirstRun"
    assert len(body_of(api, "RecordSeriesFirstRun")) == 1
    again = run(server.ss_commit_write(staged["token"], None))
    assert again["status"] == "refused" and len(body_of(api, "RecordSeriesFirstRun")) == 1


@pytest.mark.parametrize("method", [
    "Record", "RecordAiring", "RecordMovieAiring", "RecordSeriesAll", "RecordSeriesFirstRun",
    "RecordSeriesTimeslotByAiring", "RecordManualJob", "DeleteRecordingJob", "ForceAiringRecording",
])
def test_verify_hint_for_scheduler_writes(method):
    hint = verify_hint(method)
    assert "GetCurrentAndUpcomingRecordings" in hint and "ss_check_schedule" in hint and "GetRecordingJobs" in hint


def test_status_reports_scan_limit(sched_rt):
    out = run(server.ss_status(check_token=False))
    assert out["limits"]["schedule_scan_limit"] == 600
    assert FAKE_API_KEY not in dump(out) and FAKE_CLIENT_SECRET not in dump(out)


# ----------------------------------------------- series duplicates by job type
def typed_job(jid, stype, enabled=True, cid=CH_KPRC, any_channel=False, slot=None, freq=2):
    j = series_job(jid, any_channel=any_channel)
    j.update({"SeriesRecordingJobType": stype, "Enabled": enabled, "ChannelId": cid, "TimeslotFrequency": freq})
    if slot is not None:
        j["TimeslotStartTime"] = wcf(slot)
    return j


JOB_B = "b2b2b2b2-0000-4000-8000-000000000020"
JOB_C = "b3b3b3b3-0000-4000-8000-000000000021"


def test_once_and_disabled_jobs_do_not_block_series_modes(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, jobs=[typed_job(JOB_ID, 3), typed_job(JOB_B, 0, enabled=False), typed_job(JOB_C, 1, cid=CH_KHOU)],
                   tuners=TUNERS)
    for mode in ("series_all", "series_first_run", "timeslot"):
        out = run(server.ss_stage_recording(AIRING_ID, mode=mode))
        assert out["status"] == "staged", (mode, out)
        p = out["preview"]
        assert "!! DUPLICATE" not in p and "Duplicates:  none found" in p
        assert f"SeriesRecordingJob Once {JOB_ID}" in p and "(not a duplicate of this request)" in p
        assert "[disabled]" in p and out["recording"]["duplicates"] == 0
        sched_rt.stager.cancel(out["token"])


def test_enabled_all_or_first_run_job_blocks_series_modes(sched_rt, api):
    route_airing(api, airing())
    route_schedule(api, jobs=[typed_job(JOB_ID, 1), typed_job(JOB_B, 3)], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, mode="series_all"))
    assert out["kind"] == "already_scheduled"
    assert [d["job_id"] for d in out["duplicates"]] == [JOB_ID]
    assert out["duplicates"][0]["series_job_type"] == "FirstRun" and "enabled FirstRun job" in out["duplicates"][0]["why"]
    # A FirstRun job does not cover other timeslot repeats, so a timeslot request is not a duplicate.
    assert run(server.ss_stage_recording(AIRING_ID, mode="timeslot"))["status"] == "staged"
    route_schedule(api, jobs=[typed_job(JOB_ID, 0, cid=CH_KHOU, any_channel=True)], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, mode="timeslot"))
    assert out["kind"] == "already_scheduled"  # an All job on any channel covers every airing
    ok = run(server.ss_stage_recording(AIRING_ID, mode="timeslot", allow_duplicate=True))
    assert ok["status"] == "staged" and "!! DUPLICATE: an enabled All job" in ok["preview"]


def test_timeslot_job_blocks_only_the_same_timeslot(sched_rt, api):
    route_airing(api, airing())  # starts at NOW + 2 h = 02:00 UTC
    route_schedule(api, jobs=[typed_job(JOB_ID, 2, slot=at(2) - _dt.timedelta(days=7))], tuners=TUNERS)
    out = run(server.ss_stage_recording(AIRING_ID, mode="timeslot"))
    assert out["kind"] == "already_scheduled" and out["duplicates"][0]["timeslot_frequency"] == "Weekly"
    assert out["duplicates"][0]["timeslot_start"].endswith("T02:00:00Z")
    assert run(server.ss_stage_recording(AIRING_ID, mode="series_all"))["status"] == "staged"
    route_schedule(api, jobs=[typed_job(JOB_ID, 2, slot=at(8))], tuners=TUNERS)  # 08:00 UTC: another slot
    assert run(server.ss_stage_recording(AIRING_ID, mode="timeslot"))["status"] == "staged"


def test_check_schedule_lists_series_job_type(sched_rt, api):
    route_schedule(api, jobs=[typed_job(JOB_ID, 3)])
    out = run(server.ss_check_schedule(seriesId=SERIES_ID))
    assert out["existing_jobs"][0]["series_job_type"] == "Once"
    assert not any(k.startswith("_") for k in out)
