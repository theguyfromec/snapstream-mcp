"""Offline tests for the easier-reads features: generic enum translation, field selection and
omit-defaults, include_total, Key/Value normalization, guide freshness, the server time zone
(Logger InsertTime, AFTER:/BEFORE:) and required default sorts."""

from __future__ import annotations

import copy
import datetime as _dt
import json

import httpx
import pytest

from snapstream_mcp import server
from snapstream_mcp.catalog import PAIRED_COUNTS, SORT_REQUIRED, Catalog, coerce_params
from snapstream_mcp.config import Settings
from snapstream_mcp.formatting import drop_defaults, format_response, normalize, select_fields
from snapstream_mcp.servertime import ServerTime, parse_zone

from .conftest import run

GUID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
WALL_MS = 1795552679779  # 2026-11-24T20:37:59.779 when read as UTC


@pytest.fixture
def make_rt(cfg, tmp_path, api, catalog, clock):
    """A Runtime with chosen settings (for SNAPSTREAM_SERVER_TZ)."""
    made = []

    def make(**settings_kw):
        settings = Settings(audit_file=tmp_path / "t.audit.jsonl", write_min_interval=5.0, **settings_kw)
        rt = server.Runtime(
            config=cfg, settings=settings, catalog=catalog, transport=api.transport(),
            client_kwargs={"clock": clock, "sleep": clock.sleep},
        )
        server.set_runtime(rt)
        made.append(rt)
        return rt

    yield make
    server.set_runtime(None)


def sent(api, method):
    return [json.loads(r.content) for r in api.api_requests if r.url.path.endswith("/" + method)]


# ======================================================================= enums
def test_translate_plain_enum_names_ints_and_refusals(catalog):
    t = catalog.translate_enum
    assert t("ColumnSortOrder", "descending", "o") == 1
    assert t("ColumnSortOrder", "ASCENDING", "o") == 0
    assert t("ColumnFilterOperator", "less_than_or_equal", "op") == 1  # underscores ignored
    assert t("ColumnFilterOperator", "Greater Than", "op") == 4  # spaces ignored
    assert t("ColumnFilterOperator", 7, "op") == 7
    assert t("ColumnFilterOperator", "6", "op") == 6
    assert t("AiClipOrientation", 2.0, "o") == 2
    with pytest.raises(ValueError) as exc:
        t("ColumnSortOrder", "down", "sorts[0].Order")
    msg = str(exc.value)
    assert "sorts[0].Order" in msg and "Ascending (0)" in msg and "Descending (1)" in msg
    for bad in (5, True, ["Ascending"], {"a": 1}):
        with pytest.raises(ValueError):
            t("ColumnSortOrder", bad, "o")
    assert t("ColumnSortOrder", None, "o") is None


def test_translate_flag_enums_or_names(catalog):
    t = catalog.translate_enum
    assert t("CCSearchTypes", "Title|Text", "type") == 6
    assert t("CCSearchTypes", ["title", "AsRun", 8], "type") == 2 | 32 | 8
    assert t("CCSearchTypes", "ai_chapters", "type") == 128  # AIChapters, underscores ignored
    assert t("EpisodeSearchTypes", "Description,People", "type") == 5
    assert t("EpisodeSearchTypes", "all", "type") == 3  # the spec's All leaves out People
    assert t("FolderRoles", "ClipDestination+GifDestination", "r") == 12
    assert t("CCSearchTypes", 254, "type") == 254
    with pytest.raises(ValueError) as exc:
        t("EpisodeSearchTypes", "title|bogus", "type")
    assert "People (4)" in str(exc.value) and "OR-ed" in str(exc.value)
    with pytest.raises(ValueError):
        t("EpisodeSearchTypes", 8, "type")  # a bit outside the enum
    with pytest.raises(ValueError):
        t("EpisodeSearchTypes", [], "type")


def test_coerce_params_translates_top_level_and_nested_enums(catalog):
    body, _ = coerce_params(catalog.get("Search", "SearchAirings"), {"search": "x", "type": "title|people"}, catalog)
    assert body["type"] == 6
    body, _ = coerce_params(catalog.get("Library", "GetMediaItemVariant"), {"type": 0}, catalog)
    assert body["type"] == 0
    info = catalog.get("Library", "GetMediaItemsColumnFiltered")
    body, _ = coerce_params(info, {
        "sorts": [{"Column": 3, "Order": "Descending"}],
        "filterArrays": [[{"Column": 1, "Operator": "like", "Value": "news"}], [{"Column": 2, "Operator": "In", "Value": [1]}]],
    }, catalog)
    assert body["sorts"] == [{"Column": 3, "Order": 1}]
    assert body["filterArrays"] == [[{"Column": 1, "Operator": 6, "Value": "news"}], [{"Column": 2, "Operator": 7, "Value": [1]}]]
    with pytest.raises(ValueError, match=r"filterArrays\[0\]\[0\]\.Operator"):
        coerce_params(info, {"filterArrays": [[{"Column": 1, "Operator": "contains"}]]}, catalog)
    # Without a catalog the old pass-through holds (the live helpers rely on it).
    body, _ = coerce_params(catalog.get("Search", "SearchAirings"), {"search": "x", "type": 3})
    assert body["type"] == 3


def test_nested_enum_in_clip_properties_is_translated_at_stage(rt):
    cp = {
        "ClipPropertiesType": "Clip", "SourcePathId": GUID, "SourceFile": "f.mpg",
        "StartPosition": 600_000_000, "EndPosition": 700_000_000, "Orientation": "horizontal", "Layout": "FIT",
    }
    r = rt.stager.stage("TaskManager", "AiClipDesigner", {"clipProperties": cp}, "test", acknowledge_cost=True)
    assert r["status"] == "staged", r
    sw, _ = rt.stager.take(r["token"])
    frozen = json.loads(sw.payload_json)["clipProperties"]
    assert frozen["Orientation"] == 1 and frozen["Layout"] == 2
    assert frozen["ClipPropertiesType"] == catalog_value(rt.catalog, "ClipPropertiesType", "Clip")
    bad = rt.stager.stage("TaskManager", "AiClipDesigner", {"clipProperties": {**cp, "Orientation": "diagonal"}}, "test")
    assert bad["status"] == "refused" and "AiClipOrientation" in bad["error"]


def catalog_value(catalog, enum, name):
    return catalog.enum_values(enum)[name]


def test_call_read_sends_enum_integers_and_refuses_unknown_names(rt, api):
    out = run(server.ss_call_read("Search", "SearchAiringsCount", {"search": "news", "type": "Title|Description"}))
    assert "error" not in out and out["params_sent"]["type"] == 3
    assert sent(api, "SearchAiringsCount")[-1]["type"] == 3
    n = len(api.requests)
    out = run(server.ss_call_read("Scheduler", "GetRecordingJobs", {"sorts": [{"Column": 1, "Order": "sideways"}]}))
    assert "Invalid parameters" in out["error"] and "ColumnSortOrder" in out["error"]
    assert len(api.requests) == n  # refused before any request


def test_describe_shows_enum_names(rt):
    d = server.ss_api_describe("Search", "SearchAirings")
    assert d["param_schemas"]["type"]["values"]["People"] == 4


# =============================================================== default sorts
def test_sort_required_methods_exist_and_are_reads(catalog):
    for (svc, name), (param, _enum, _fault) in SORT_REQUIRED.items():
        info = catalog.get(svc, name)
        assert info is not None and info.access == "read", (svc, name)
        assert param in info.param_names


@pytest.mark.parametrize("method", ["GetMyBookmarks", "GetAllBookmarks"])
def test_bookmark_list_without_sort_is_refused_locally(rt, api, method):
    out = run(server.ss_call_read("Library", method, {}))
    assert out["kind"] == "sort_required"
    assert "ActualStartTime" in out["error"] and "BookmarkColumn" in out["error"]
    assert "ss_list_clips_and_bookmarks" in out["error"]
    assert api.requests == []
    out = run(server.ss_call_read("Library", method, {"sorts": []}))
    assert out["kind"] == "sort_required"


def test_as_run_without_sort_names_the_alternative(rt, api):
    out = run(server.ss_call_read("Scheduler", "GetAsRunEntries", {"inputId": GUID, "start": "2026-11-01T00:00:00Z", "end": "now"}))
    assert out["kind"] == "sort_required" and "GetAllAsRunEntries" in out["error"]
    assert api.requests == []


def test_caller_sort_is_sent_with_order_translated(rt, api):
    out = run(server.ss_call_read("Library", "GetMyBookmarks", {"sorts": [{"Column": 2, "Order": "descending"}]}))
    assert "error" not in out
    assert sent(api, "GetMyBookmarks")[-1]["sorts"] == [{"Column": 2, "Order": 1}]


def test_default_sort_sent_when_the_catalog_defines_the_column_enum(cfg, settings, api, catalog, clock):
    raw = copy.deepcopy(catalog.raw)
    raw["schemas"]["BookmarkColumn"] = {"kind": "enum", "values": {"ActualStartTime": 0, "Title": 1, "CreatedDate": 2}}
    cat = Catalog(raw)
    param, default, why = cat.default_sort(cat.get("Library", "GetMyBookmarks"))
    assert (param, default, why) == ("sorts", [{"Column": 2, "Order": 1}], None)
    rt = server.Runtime(config=cfg, settings=settings, catalog=cat, transport=api.transport(),
                        client_kwargs={"clock": clock, "sleep": clock.sleep})
    server.set_runtime(rt)
    out = run(server.ss_call_read("Library", "GetMyBookmarks", {}))
    assert "error" not in out and any("default sort" in n for n in out["notes"])
    assert sent(api, "GetMyBookmarks")[-1]["sorts"] == [{"Column": 2, "Order": 1}]
    assert cat.default_sort(cat.get("Library", "GetMediaItems")) == (None, None, None)


def test_describe_flags_sort_required_and_count_method(rt):
    d = server.ss_api_describe("Library", "GetMyBookmarks")
    assert "ActualStartTime" in d["sort_required"]
    assert d["count_method"].startswith("Library/GetMyBookmarksCount")
    assert "sort_required" not in server.ss_api_describe("Library", "GetMediaItems")


# ====================================================== fields and omit_defaults
def test_select_fields_paths_case_and_seconds_sibling():
    data = [
        {"Id": 1, "Title": "a", "Duration": "PT1M", "Duration_seconds": 60, "Sub": {"X": 1, "Y": 2}},
        {"Id": 2, "Sub": [{"X": 3, "Z": 4}]},
    ]
    out, unmatched = select_fields(data, ["id", "DURATION", "sub.x", "nope", "Sub.Q"])
    assert out == [
        {"Id": 1, "Duration": "PT1M", "Duration_seconds": 60, "Sub": {"X": 1}},
        {"Id": 2, "Sub": [{"X": 3}]},
    ]
    assert unmatched == ["nope", "Sub.Q"]
    out, unmatched = select_fields({"NumberOfResults": 3, "Results": [{"ItemId": "a", "Text": "t"}]}, ["Results", "Results.ItemId"])
    assert out == {"Results": [{"ItemId": "a", "Text": "t"}]} and unmatched == []


def test_drop_defaults():
    data = {"a": 0, "b": False, "c": "PT0S", "c_seconds": 0, "d": 1, "e": [0, {"f": 0.0, "g": "x"}], "h": None}
    assert drop_defaults(data) == {"d": 1, "e": [0, {"g": "x"}], "h": None}


def test_format_response_reports_unmatched_fields():
    out = format_response([{"Id": 1, "Title": "x"}], "GetThings", max_chars=5000, fields=["Id", "Bogus"])
    assert out["result"] == [{"Id": 1}]
    assert out["fields_unmatched"] == ["Bogus"] and out["fields_available"] == ["Id", "Title"]


def test_list_tool_fields_replace_brief_and_omit_defaults(rt, api):
    api.routes[("Library", "GetMediaItems")] = {"GetMediaItemsResult": [
        {"Id": GUID, "Title": "News", "Duration": "PT1M", "Clip": False, "Width": 0, "Description": "d"},
    ]}
    out = run(server.ss_list_media_items(fields=["id", "Description", "clip"]))
    assert out["result"] == [{"Id": GUID, "Description": "d", "Clip": False}]
    out = run(server.ss_list_media_items(brief=False, omit_defaults=True))
    assert out["result"] == [{"Id": GUID, "Title": "News", "Duration": "PT1M", "Duration_seconds": 60, "Description": "d"}]
    out = run(server.ss_call_read("Library", "GetMediaItems", {}, fields="Title, Id"))
    assert out["result"] == [{"Id": GUID, "Title": "News"}]
    out = run(server.ss_call_read("Library", "GetMediaItems", {}, fields=5))
    assert out["kind"] == "invalid_argument"


def test_search_fields_reach_into_results(rt, api):
    api.routes[("Search", "SearchRecordings")] = {"SearchRecordingsResult": {
        "NumberOfResults": 1, "Results": [{"Id": "hit", "ItemId": GUID, "Text": "words"}],
    }}
    out = run(server.ss_search_recordings("x", fields=["NumberOfResults", "Results.ItemId"]))
    assert out["result"] == {"NumberOfResults": 1, "Results": [{"ItemId": GUID}]}


# ============================================================== include_total
def test_paired_counts_exist_and_take_known_params(catalog):
    for (svc, name), (count_name, rename) in PAIRED_COUNTS.items():
        info, cinfo = catalog.get(svc, name), catalog.get(svc, count_name)
        assert info is not None and info.access == "read", (svc, name)
        assert cinfo is not None and cinfo.access == "read", (svc, count_name)
        for cparam, lparam in rename.items():
            assert cparam in cinfo.param_names and lparam in info.param_names


def test_include_total_calls_the_paired_count(rt, api):
    api.routes[("Scheduler", "GetChannels")] = {"GetChannelsResult": [{"Id": GUID}, {"Id": GUID}]}
    api.routes[("Scheduler", "GetChannelCount")] = {"GetChannelCountResult": 5}
    out = run(server.ss_list_channels(index=0, count=2, displayedOnly=False, include_total=True))
    assert out["total"] == 5 and out["next_index"] == 2 and out["total_method"] == "Scheduler/GetChannelCount"
    assert sent(api, "GetChannelCount") == [{"displayedOnly": False}]
    out = run(server.ss_list_channels(index=3, count=2, include_total=True))
    assert out["total"] == 5 and out["next_index"] is None  # 3 + 2 reaches the total
    assert "total" not in run(server.ss_list_channels(count=2))


def test_include_total_notes_params_the_count_ignores(rt, api):
    api.routes[("Scheduler", "GetCurrentRecordingCount")] = {"GetCurrentRecordingCountResult": 0}
    out = run(server.ss_list_current_recordings(include_total=True))
    assert out["total"] == 0 and "includeStarting" in out["total_note"]
    assert sent(api, "GetCurrentRecordingCount") == [{"includeLiveTv": False}]


def test_include_total_errors_do_not_hide_the_list(rt, api):
    api.routes[("Scheduler", "GetRecordingJobs")] = {"GetRecordingJobsResult": [{"Id": GUID}]}
    api.routes[("Scheduler", "GetRecordingJobCount")] = httpx.Response(500, text="boom")
    out = run(server.ss_list_recording_jobs(include_total=True))
    assert out["result"] == [{"Id": GUID}] and "total_error" in out and "total" not in out
    out = run(server.ss_call_read("Library", "GetDrives", {}, include_total=True))
    assert "no paired count method" in out["total_note"]


def test_include_total_search_counts(rt, api):
    api.routes[("Search", "SearchRecordings")] = {"SearchRecordingsResult": {"NumberOfResults": 9, "Results": [{"Id": 1}]}}
    api.routes[("Search", "SearchRecordingsCount")] = {"SearchRecordingsCountResult": {"NumberOfResults": 9}}
    out = run(server.ss_call_read("Search", "SearchRecordings", {"search": "x", "type": "Text", "count": 1}, include_total=True))
    assert out["total"] == 9 and out["next_index"] == 1
    assert sent(api, "SearchRecordingsCount") == [{"search": "x", "type": 4}]
    api.routes[("Search", "SearchAiringsCount")] = {"SearchAiringsCountResult": 4}
    out = run(server.ss_search_guide("x", include_total=True))
    assert out["total"] == 4


def test_include_total_filtered_media_items_renames_filter_arrays(rt, api):
    api.routes[("Library", "GetMediaItemColumnFilteredCount")] = {"GetMediaItemColumnFilteredCountResult": 1}
    flt = [[{"Column": 1, "Operator": "Equal", "Value": 2}]]
    out = run(server.ss_call_read("Library", "GetMediaItemsColumnFiltered", {"filterArrays": flt}, include_total=True))
    assert out["total"] == 1 and "total_note" not in out
    assert sent(api, "GetMediaItemColumnFilteredCount") == [{"filters": [[{"Column": 1, "Operator": 0, "Value": 2}]]}]


# ================================================================== Key/Value
def test_key_value_lists_become_objects():
    data = {"Props": [{"Key": "a", "Value": 1}, {"key": "b", "value": "/Date(0)/"}], "Other": [{"Key": "x"}]}
    out = normalize(data)
    assert out["Props"] == {"a": 1, "b": "1970-01-01T00:00:00Z"}
    assert out["Other"] == [{"Key": "x"}]  # not a pair list
    assert normalize([{"Key": "a", "Value": 1}, {"Key": "a", "Value": 2}]) == [{"Key": "a", "Value": 1}, {"Key": "a", "Value": 2}]
    assert normalize([{"Key": 7, "Value": 1, "__type": "KV"}]) == {"7": 1}
    assert normalize([]) == []


# ============================================================== guide runway
def test_guide_runway_math_and_warning():
    now = _dt.datetime(2026, 12, 1, 12, 0, tzinfo=_dt.timezone.utc)
    out = server.guide_runway(["2026-11-20T00:00:00Z", "2026-12-10T12:00:00Z"], now=now)
    assert out["guide_runway_hours"] == 216.0 and out["guide_data_end"] == "2026-12-10T12:00:00Z"
    assert "guide_warning" not in out
    out = server.guide_runway(["2026-12-02T00:00:00Z"], now=now)
    assert out["guide_runway_hours"] == 12.0 and "guide_warning" in out
    assert server.guide_runway([], now=now)["guide_runway_hours"] is None


def test_scheduler_status_reports_runway(rt, api):
    now = _dt.datetime.now(_dt.timezone.utc)
    ms = lambda dt: f"/Date({int(dt.timestamp() * 1000)})/"  # noqa: E731
    api.routes[("Scheduler", "GetDataExtents")] = {"GetDataExtentsResult": [
        ms(now - _dt.timedelta(days=7)), ms(now + _dt.timedelta(hours=100)),
    ]}
    out = run(server.ss_scheduler_status())
    assert 99.0 <= out["guide_runway_hours"] <= 100.0 and "guide_warning" not in out
    api.routes[("Scheduler", "GetDataExtents")] = httpx.Response(500, text="no")
    out = run(server.ss_scheduler_status())
    assert out["guide_runway_hours"] is None and "failed" in out["guide_note"]


# ============================================================ server time zone
def test_parse_zone_forms():
    for text, label in (("-06:00", "-06:00"), ("-0600", "-06:00"), ("UTC-6", "-06:00"), ("+05:30", "+05:30"), ("utc", "UTC")):
        tz, lab, err = parse_zone(text)
        assert tz is not None and lab == label and err is None, text
    assert parse_zone("") == (None, "", None)
    tz, _lab, err = parse_zone("+15:00")
    assert tz is None and "14 hours" in err
    tz, _lab, err = parse_zone("Not/AZone")
    assert tz is None and "tzdata" in err
    tz, lab, err = parse_zone("America/Chicago")  # works where a tz database is installed
    assert (tz is not None and lab == "America/Chicago") or "tzdata" in err


def test_settings_read_server_tz(monkeypatch):
    monkeypatch.setenv("SNAPSTREAM_SERVER_TZ", " -05:00 ")
    assert Settings.from_env().server_tz == "-05:00"


def test_offset_is_observed_and_shown_in_status(make_rt, api):
    make_rt()
    st = run(server.ss_status(check_token=False))["server_time_zone"]
    assert st["source"] == "unknown" and st["zone"] is None
    api.routes[("Library", "GetMediaItems")] = {"GetMediaItemsResult": [
        {"Id": GUID, "Start": f"/Date({WALL_MS}-0600)/", "Unset": "/Date(-62135575200000+0500)/"},
    ]}
    run(server.ss_call_read("Library", "GetMediaItems"))
    st = run(server.ss_status(check_token=False))["server_time_zone"]
    assert st["source"] == "observed" and st["zone"] == "-06:00"  # the unset date's offset is ignored
    make_rt(server_tz="+02:00")
    st = run(server.ss_status(check_token=False))["server_time_zone"]
    assert st == {"source": "setting", "zone": "+02:00"}
    make_rt(server_tz="Bogus/Zone")
    st = run(server.ss_status(check_token=False))["server_time_zone"]
    assert st["source"] == "unknown" and "setting_error" in st


def test_logger_insert_time_converted_with_known_zone(make_rt, api):
    make_rt(server_tz="-05:00")
    api.routes[("Logger", "GetLogEntries")] = {"GetLogEntriesResult": [
        {"Id": 1, "InsertTime": f"/Date({WALL_MS})/", "Message": "m"},
        {"Id": 2, "InsertTime": f"/Date({WALL_MS}-0500)/", "Message": "already an instant"},
    ]}
    out = run(server.ss_call_read("Logger", "GetLogEntries", {}))
    first, second = out["result"]
    assert first["InsertTime"] == "2026-11-25T01:37:59.779Z"  # 20:37:59.779 at -05:00
    assert first["InsertTime_server_local"] == "2026-11-24T20:37:59.779"
    assert second["InsertTime"] == "2026-11-24T20:37:59.779Z" and "InsertTime_server_local" not in second
    assert any("converted to UTC" in n and "-05:00" in n for n in out["notes"])


def test_logger_insert_time_left_alone_when_zone_unknown(make_rt, api):
    make_rt()
    api.routes[("Logger", "GetLogEntries")] = {"GetLogEntriesResult": [{"Id": 1, "InsertTime": f"/Date({WALL_MS})/"}]}
    out = run(server.ss_call_read("Logger", "GetLogEntries", {}))
    assert out["result"][0]["InsertTime"] == "2026-11-24T20:37:59.779Z"
    assert any("SNAPSTREAM_SERVER_TZ" in n for n in out["notes"])


def test_rewrite_search_operators():
    st = ServerTime("-06:00")
    new, rw, err = st.rewrite_search('"budget" AFTER:2026-11-24T20:00:00Z BEFORE:"2026-11-25T02:30:00+00:00" -IS:CLIP')
    assert err is None
    assert new == '"budget" AFTER:2026-11-24T14:00:00 BEFORE:2026-11-24T20:30:00 -IS:CLIP'
    assert [r["to"] for r in rw] == ["AFTER:2026-11-24T14:00:00", "BEFORE:2026-11-24T20:30:00"]
    for untouched in ("news AFTER:2026-11-24", "news after:2026-11-24T08:00:00", "no operators", "x AFTER:yesterday"):
        assert st.rewrite_search(untouched) == (untouched, [], None)
    new, rw, err = ServerTime("").rewrite_search("x AFTER:2026-11-24T20:00:00Z")
    assert new == "x AFTER:2026-11-24T20:00:00Z" and rw == [] and "SNAPSTREAM_SERVER_TZ" in err
    _new, _rw, err = st.rewrite_search("x AFTER:2026-13-40T20:00:00Z")
    assert "not a valid ISO 8601" in err


def test_search_tool_rewrites_and_refuses(make_rt, api):
    make_rt(server_tz="-06:00")
    out = run(server.ss_count_recording_matches("news AFTER:2026-11-24T20:00:00Z"))
    assert out["params_sent"]["search"] == "news AFTER:2026-11-24T14:00:00"
    assert out["search_rewritten"]["server_time_zone"] == "-06:00"
    assert sent(api, "SearchRecordingsCount")[-1]["search"] == "news AFTER:2026-11-24T14:00:00"
    make_rt()
    n = len(api.requests)
    out = run(server.ss_search_recordings("news BEFORE:2026-11-24T20:00:00Z"))
    assert out["kind"] == "invalid_argument" and out["server_time_zone"]["source"] == "unknown"
    assert len(api.requests) == n


def test_tool_docstrings_carry_the_shared_options():
    tools = {t.name: t for t in run(server.mcp.list_tools())}
    for name in ("ss_call_read", "ss_list_media_items", "ss_list_channels", "ss_search_guide", "ss_list_recording_jobs"):
        assert "include_total" in tools[name].description and "fields" in tools[name].description, name
        assert "include_total" in tools[name].input_schema["properties"], name
    for name in ("ss_search_recordings", "ss_guide_for_channel", "ss_list_clips_and_bookmarks"):
        assert "omit_defaults" in tools[name].input_schema["properties"], name
    # 33 before the scheduling tools; ss_find_airings, ss_check_schedule and ss_stage_recording make 36,
    # and the five topic watch tools (ss_watch_add, list, remove, poll, validate) make 41. The four
    # single-call wrappers (ss_get_bookmark, ss_list_library_channels, ss_storage_status, ss_whoami)
    # are no longer listed (ss_call_read reaches their methods), which leaves 37.
    assert len(tools) == 37
    assert not {"ss_get_bookmark", "ss_list_library_channels", "ss_storage_status", "ss_whoami"} & set(tools)


def test_observed_offset_comes_from_the_date_closest_to_now():
    now = _dt.datetime(2026, 12, 1, 15, 0, tzinfo=_dt.timezone.utc)
    st = ServerTime("", now=lambda: now)
    dec = "/Date(1795550400000-0600)/"  # 2026-11-24, standard time
    july = "/Date(1783000000000-0500)/"  # 2026-07-02, daylight saving time
    st.observe_text(dec)
    st.observe_text(july)  # a date from the other season must not flip the zone
    assert st.label() == "-06:00"
    new, _rw, _err = st.rewrite_search("x AFTER:2026-12-01T15:00:00Z")
    assert new == "x AFTER:2026-12-01T09:00:00"
    # A recent date wins over an older one, whichever came first.
    st2 = ServerTime("", now=lambda: now)
    st2.observe_text(july)
    assert st2.label() == "-05:00"  # nothing closer seen yet
    st2.observe_text(f"/Date({int(now.timestamp() * 1000) - 3_600_000}-0600)/")
    assert st2.label() == "-06:00"
    st2.observe_text(july)
    assert st2.label() == "-06:00"
    d = st2.describe()
    assert d["observed_for"] == "2026-12-01T14:00:00Z" and "closest to now" in d["note"]
    # Through normalize (the read path), with the instant passed along.
    from snapstream_mcp.formatting import normalize
    st3 = ServerTime("", now=lambda: now)
    normalize([{"A": dec}, {"B": july}], observer=st3.observe)
    assert st3.label() == "-06:00"
