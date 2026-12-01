"""Scheduling helpers behind ss_find_airings, ss_check_schedule and ss_stage_recording.

* Guide search with a time window: Search/SearchAirings has no time filter, so hits are paged,
  dropped when they do not overlap the window (or fail the channel and first-run filters), and
  returned as compact rows with channel names and start and end in UTC and server-local time.
* Schedule check: what is already scheduled for an airing or series, read from
  Scheduler/GetCurrentAndUpcomingRecordings (falling back to GetUpcomingRecordings) and
  Scheduler/GetRecordingJobs. It reports duplicates (this airing already scheduled, an existing
  series or movie job), the same episode recording at another time, recordings that overlap the
  airing, recordings the server marks Conflicted, and a tuner estimate.
* Tuner availability is not exposed by the API: Scheduler/GetAllTunerPartProperties (EditSettings)
  gives the number of tuner parts, and the peak number of overlapping recordings is compared with
  it. Tuners are tied to sources, so this is an estimate; the server's own verdict is the
  Conflicted status after the schedule rebuilds.

Every function here takes a fetch callable, so no HTTP code lives in this module:
    async fetch(service, method, params) -> (normalized data or None, error dict or None)
Normalized data has ISO 8601 UTC dates and None for unset dates and empty GUIDs.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .formatting import is_guid

Fetch = Callable[[str, str, Dict[str, Any]], Awaitable[Tuple[Any, Optional[Dict[str, Any]]]]]

_UTC = _dt.timezone.utc
EMPTY_GUID = "00000000-0000-0000-0000-000000000000"

# Recording modes of ss_stage_recording -> the Scheduler write methods they can stage. "once" uses
# RecordAiring, or RecordMovieAiring for a movie airing.
RECORD_MODES: Dict[str, Tuple[str, ...]] = {
    "once": ("RecordAiring", "RecordMovieAiring"),
    "series_all": ("RecordSeriesAll",),
    "series_first_run": ("RecordSeriesFirstRun",),
    "timeslot": ("RecordSeriesTimeslotByAiring",),
}
SERIES_MODES = ("series_all", "series_first_run", "timeslot")
MODE_TEXT = {
    "once": "this airing only",
    "series_all": "every airing of the series",
    "series_first_run": "first-run airings of the series",
    "timeslot": "the series in this airing's timeslot",
}

# Enum fallbacks (the catalog's schemas are the authority when present).
SCHEDULE_STATUS = {"WillNotRecord": 0, "WillRecord": 1, "CurrentlyRecording": 2, "Recorded": 3, "Conflicted": 4, "RecordingAtAnotherTime": 5}
RECORDING_STATUS = {
    "Upcoming": 0, "Recent": 1, "Starting": 2, "FailedToStart": 3, "Current": 4, "Tuning": 5, "FailedToTune": 6,
    "Stopping": 7, "FailedToStop": 8, "RecentPartial": 9, "Conflicted": 10, "FailedFileAccess": 11,
    "RecordingAtAnotherTime": 12,
}
# SeriesRecordingJob.SeriesRecordingJobType and RecordingFrequency (catalog enums; fallbacks here).
SERIES_JOB_TYPE = {"All": 0, "FirstRun": 1, "Timeslot": 2, "Once": 3, "None": 4}
RECORDING_FREQUENCY = {"All": 0, "Once": 1, "Weekly": 2, "Weekdays": 3, "Daily": 4, "Automatic": 5, "Event": 6, "LiveFeed": 7}
# Which existing series job types make a new series-mode job a duplicate. A Once job (what
# RecordAiring creates for a single airing) or a None job never does; a Timeslot job only for a
# timeslot request in the same timeslot.
BLOCKING_JOB_TYPES = {
    "series_all": ("All", "FirstRun"),
    "series_first_run": ("All", "FirstRun"),
    "timeslot": ("All", "Timeslot"),
}
TIMESLOT_TOLERANCE_MINUTES = 60  # a daylight-saving change moves a stored timeslot by an hour
AIRING_TYPE_MOVIE = 2
# Airing.ScheduleStatus values that mean "this airing is already scheduled".
SCHEDULED = (1, 2, 4)  # WillRecord, CurrentlyRecording, Conflicted
CONFLICTED_SCHEDULE = 4
CONFLICTED_RECORDING = 10
ANOTHER_TIME_RECORDING = 12

PAGE = 200
MAX_LISTED = 20
MAX_WINDOW_DAYS = 31
DEFAULT_WINDOW_DAYS = 7
DESCRIPTION_CHARS = 300


# --------------------------------------------------------------------- time
def parse_iso(value: Any) -> Optional[_dt.datetime]:
    """ISO 8601 text -> aware UTC datetime (naive is taken as UTC). None when unusable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=_UTC)).astimezone(_UTC)


def iso_z(dt: Optional[_dt.datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(_UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_input_time(value: Any, label: str, now: _dt.datetime) -> _dt.datetime:
    """Agent input: ISO 8601 (Z or an offset; naive is UTC) or "now". Raises ValueError."""
    if isinstance(value, str) and value.strip().lower() == "now":
        return now
    dt = parse_iso(value)
    if dt is None:
        raise ValueError(f"{label} must be an ISO 8601 date-time such as 2026-12-02T01:00:00Z, or \"now\"")
    return dt


def resolve_window(start: Any, end: Any, now: _dt.datetime, default_days: int = DEFAULT_WINDOW_DAYS) -> Tuple[_dt.datetime, _dt.datetime]:
    """(start, end) from optional inputs: start defaults to now, end to start + default_days."""
    s = parse_input_time(start, "start", now) if start not in (None, "") else now
    e = parse_input_time(end, "end", now) if end not in (None, "") else s + _dt.timedelta(days=default_days)
    if e <= s:
        raise ValueError("end must be after start")
    if e - s > _dt.timedelta(days=MAX_WINDOW_DAYS):
        raise ValueError(f"the window is longer than {MAX_WINDOW_DAYS} days; narrow it")
    return s, e


def overlaps(a_start: Optional[_dt.datetime], a_end: Optional[_dt.datetime], b_start: _dt.datetime, b_end: _dt.datetime) -> bool:
    if a_start is None or a_end is None:
        return False
    return a_start < b_end and a_end > b_start


def local_text(server_time: Any, dt: Optional[_dt.datetime]) -> Optional[str]:
    """Server-local wall-clock text for an instant, or None when the server zone is unknown."""
    if dt is None or server_time is None:
        return None
    wall = server_time.utc_to_wall(dt)
    return wall.replace(microsecond=0).isoformat() if wall is not None else None


def zone_text(server_time: Any) -> str:
    if server_time is None or not server_time.known:
        return "server-local unknown (set SNAPSTREAM_SERVER_TZ)"
    return f"server-local {server_time.label()} ({server_time.source()})"


def when_line(label: str, dt: Optional[_dt.datetime], server_time: Any) -> str:
    """'Start:       2026-12-02T01:00:00Z UTC | 2026-12-01T19:00:00 server-local (-06:00, setting)'"""
    if dt is None:
        return f"{label:<13}unknown"
    loc = local_text(server_time, dt)
    if loc is None:
        return f"{label:<13}{iso_z(dt)} UTC | {zone_text(server_time)}"
    return f"{label:<13}{iso_z(dt)} UTC | {loc} {zone_text(server_time)}"


# ------------------------------------------------------------------- values
def usable(value: Any) -> bool:
    return value not in (None, "", EMPTY_GUID)


def same_id(a: Any, b: Any) -> bool:
    return usable(a) and usable(b) and str(a).lower() == str(b).lower()


def enum_name(values: Dict[str, int], value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    for n, v in values.items():
        if v == value:
            return n
    return str(value)


def _get(o: Any, *keys: str) -> Any:
    """First present value among keys (WCF tuples serialize as m_Item1 or Item1)."""
    if not isinstance(o, dict):
        return None
    for k in keys:
        if k in o and o[k] is not None:
            return o[k]
    return None


# ------------------------------------------------------------------ channel
def channel_info(channel: Any, channel_id: Any = None) -> Dict[str, Any]:
    """Compact channel: id, name, callsign and number (guide or physical channel)."""
    c = channel if isinstance(channel, dict) else {}
    out: Dict[str, Any] = {}
    cid = c.get("Id") if usable(c.get("Id")) else channel_id
    if usable(cid):
        out["id"] = cid
    for src, dst in (("Name", "name"), ("Callsign", "callsign")):
        if isinstance(c.get(src), str) and c[src].strip():
            out[dst] = c[src].strip()
    for src in ("GuideDataChannel", "PhysicalChannel"):
        n = c.get(src)
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            out["number"] = n
            break
    return out


def channel_label(ch: Dict[str, Any]) -> str:
    parts = [ch.get("name") or ch.get("callsign") or "(unnamed channel)"]
    extra = [str(x) for x in (ch.get("callsign") if ch.get("name") else None, ch.get("number")) if x]
    if extra:
        parts.append(f"({', '.join(extra)})")
    if ch.get("id"):
        parts.append(ch["id"])
    return " ".join(parts)


def channel_matches(ch: Dict[str, Any], query: str) -> bool:
    """A channel filter: the channel GUID, callsign or number exactly, or part of the name
    (case-insensitive)."""
    q = (query or "").strip().lower()
    if not q:
        return True
    if is_guid(q):
        return str(ch.get("id", "")).lower() == q
    if q == str(ch.get("callsign", "")).lower() or q == str(ch.get("number", "")):
        return True
    name = str(ch.get("name", "")).lower()
    return bool(name) and q in name


# ------------------------------------------------------------------- airings
def airing_title(a: Dict[str, Any]) -> str:
    for k in ("Title", "SeriesTitle", "MovieTitle"):
        if isinstance(a.get(k), str) and a[k].strip():
            return a[k].strip()
    return "(untitled)"


def airing_times(a: Dict[str, Any]) -> Tuple[Optional[_dt.datetime], Optional[_dt.datetime]]:
    return parse_iso(a.get("StartTime")), parse_iso(a.get("EndTime"))


def is_movie(a: Dict[str, Any]) -> bool:
    return a.get("Type") == AIRING_TYPE_MOVIE or (usable(a.get("MovieId")) and not usable(a.get("SeriesId")))


def airing_row(
    a: Dict[str, Any], ch: Dict[str, Any], server_time: Any, now: _dt.datetime,
    schedule_names: Dict[str, int], details: bool = False,
) -> Dict[str, Any]:
    start, end = airing_times(a)
    row: Dict[str, Any] = {"airing_id": a.get("Id"), "title": airing_title(a)}
    if isinstance(a.get("EpisodeTitle"), str) and a["EpisodeTitle"].strip():
        row["episode_title"] = a["EpisodeTitle"].strip()
    row["channel"] = ch
    row["start"] = iso_z(start)
    row["end"] = iso_z(end)
    loc_s, loc_e = local_text(server_time, start), local_text(server_time, end)
    if loc_s:
        row["start_server_local"] = loc_s
    if loc_e:
        row["end_server_local"] = loc_e
    if start and end:
        row["minutes"] = int(round((end - start).total_seconds() / 60))
        if start <= now < end:
            row["in_progress"] = True
    if a.get("FirstRun") is True:
        row["first_run"] = True
    if usable(a.get("SeriesId")):
        row["series_id"] = a["SeriesId"]
    if usable(a.get("MovieId")):
        row["movie_id"] = a["MovieId"]
    status = a.get("ScheduleStatus")
    if isinstance(status, int) and not isinstance(status, bool) and status != 0:
        row["schedule_status"] = enum_name(schedule_names, status)
    if usable(a.get("RecordingJobId")):
        row["recording_job_id"] = a["RecordingJobId"]
    if details:
        if isinstance(a.get("Description"), str) and a["Description"].strip():
            d = a["Description"].strip()
            row["description"] = d[:DESCRIPTION_CHARS] + ("..." if len(d) > DESCRIPTION_CHARS else "")
        for src, dst in (("Genre", "genre"), ("Rating", "rating"), ("OriginalAirDate", "original_air_date")):
            if a.get(src):
                row[dst] = a[src]
        for src, dst in (("IsHD", "hd"), ("IsSports", "sports"), ("IsGeneric", "generic_episode")):
            if a.get(src) is True:
                row[dst] = True
    return row


# ---------------------------------------------------------------- recordings
def recording_times(r: Dict[str, Any]) -> Tuple[Optional[_dt.datetime], Optional[_dt.datetime]]:
    """The recording's planned window: target times (with padding), else job, else guide times."""
    for s_key, e_key in (("TargetStartTime", "TargetEndTime"), ("JobStartTime", "JobEndTime"), ("GuideStartTime", "GuideEndTime")):
        s, e = parse_iso(r.get(s_key)), parse_iso(r.get(e_key))
        if s is not None and e is not None:
            return s, e
    return None, None


def recording_row(r: Dict[str, Any], status_names: Dict[str, int], why: str = "") -> Dict[str, Any]:
    s, e = recording_times(r)
    row: Dict[str, Any] = {"recording_id": r.get("Id"), "title": airing_title(r)}
    if isinstance(r.get("EpisodeTitle"), str) and r["EpisodeTitle"].strip():
        row["episode_title"] = r["EpisodeTitle"].strip()
    if isinstance(r.get("Callsign"), str) and r["Callsign"].strip():
        row["channel"] = r["Callsign"].strip()
    for src, dst in (("ChannelId", "channel_id"), ("AiringId", "airing_id"), ("JobId", "job_id")):
        if usable(r.get(src)):
            row[dst] = r[src]
    row["start"] = iso_z(s)
    row["end"] = iso_z(e)
    if isinstance(r.get("StatusId"), int):
        row["status"] = enum_name(status_names, r["StatusId"])
    if why:
        row["why"] = why
    return row


def _enum_label(values: Dict[str, int], value: Any) -> Optional[str]:
    """An enum value as its name; a name given as text is kept (case as in the enum)."""
    if isinstance(value, str) and value:
        return next((n for n in values if n.lower() == value.lower()), value)
    return enum_name(values, value)


def series_job_type(j: Dict[str, Any]) -> Optional[str]:
    """The SeriesRecordingJobType name of a job (All, FirstRun, Timeslot, Once, None), or None."""
    return _enum_label(SERIES_JOB_TYPE, j.get("SeriesRecordingJobType"))


def job_row(j: Dict[str, Any], why: str = "") -> Dict[str, Any]:
    row: Dict[str, Any] = {"job_id": j.get("Id"), "title": airing_title(j)}
    jtype = j.get("__type") or ""
    if isinstance(jtype, str) and jtype:
        row["job_type"] = jtype.split(":")[0]
    stype = series_job_type(j)
    if stype:
        row["series_job_type"] = stype
    if stype == "Timeslot":
        freq = _enum_label(RECORDING_FREQUENCY, j.get("TimeslotFrequency"))
        if freq:
            row["timeslot_frequency"] = freq
        if isinstance(j.get("TimeslotStartTime"), str) and j["TimeslotStartTime"]:
            row["timeslot_start"] = j["TimeslotStartTime"]
    for src, dst in (("ChannelId", "channel_id"), ("SeriesId", "series_id"), ("MovieId", "movie_id")):
        if usable(j.get(src)):
            row[dst] = j[src]
    if j.get("AnyChannel") is True:
        row["any_channel"] = True
    if j.get("Enabled") is False:
        row["enabled"] = False
    if why:
        row["why"] = why
    return row


def _minutes_of_day(t: _dt.datetime) -> int:
    t = t.astimezone(_UTC)
    return t.hour * 60 + t.minute


def blocking_reason(j: Dict[str, Any], mode: str, airing: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why an existing job for the series makes a new `mode` job a duplicate, or None when it does
    not (disabled, a Once or None job, a Timeslot job for another timeslot, or a job pinned to
    another channel). A job whose type is not given counts as blocking (fail safe)."""
    if mode not in BLOCKING_JOB_TYPES or j.get("Enabled") is False:
        return None
    stype = series_job_type(j)
    if stype is not None and stype not in BLOCKING_JOB_TYPES[mode]:
        return None
    a = airing or {}
    if j.get("AnyChannel") is not True and usable(j.get("ChannelId")) and usable(a.get("ChannelId")) \
            and not same_id(j.get("ChannelId"), a.get("ChannelId")):
        return None
    if stype == "Timeslot":
        slot = parse_iso(j.get("TimeslotStartTime"))
        start, _end = airing_times(a)
        if slot is not None and start is not None:
            diff = abs(_minutes_of_day(slot) - _minutes_of_day(start))
            if min(diff, 24 * 60 - diff) > TIMESLOT_TOLERANCE_MINUTES:
                return None
        return "an enabled timeslot job for this series in this timeslot"
    if stype is None:
        return "a recording job for this series (its type is not given)"
    return f"an enabled {stype} job for this series"


def series_duplicates(check: Dict[str, Any], mode: str) -> List[Dict[str, Any]]:
    """The existing jobs that make a new series-mode (`mode`) job a duplicate, as job rows with the
    reason. Empty for mode once. Uses the raw jobs and airing check_schedule keeps internally."""
    rows = []
    for j in check.get("_series_jobs") or []:
        why = blocking_reason(j, mode, check.get("_airing"))
        if why:
            rows.append(job_row(j, why))
    return rows


def peak_concurrency(windows: List[Tuple[_dt.datetime, _dt.datetime]], start: _dt.datetime, end: _dt.datetime) -> int:
    """The most windows that overlap at any instant inside [start, end)."""
    events: List[Tuple[_dt.datetime, int]] = []
    for s, e in windows:
        s, e = max(s, start), min(e, end)
        if s < e:
            events.append((s, 1))
            events.append((e, -1))
    events.sort(key=lambda x: (x[0], x[1]))  # an end before a start at the same instant
    cur = best = 0
    for _t, d in events:
        cur += d
        best = max(best, cur)
    return best


def tuner_part_count(data: Any) -> Optional[int]:
    """Distinct tuner parts in a Scheduler/GetAllTunerPartProperties answer (Tuple<Guid, string,
    TunerType>[]), whatever the tuple's member names."""
    if not isinstance(data, list):
        return None
    ids = set()
    for t in data:
        if isinstance(t, dict):
            g = _get(t, "m_Item1", "Item1", "item1", "Key", "Id")
            if g is None:
                g = next((v for v in t.values() if is_guid(v)), None)
            ids.add(str(g).lower() if g is not None else id(t))
        else:
            ids.add(id(t))
    return len(ids)


# --------------------------------------------------------------- page reads
async def scan_pages(fetch: Fetch, service: str, method: str, limit: int, extra: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], bool, Optional[Dict[str, Any]]]:
    """Page a list method from index 0 until a short page or limit items. Returns (items,
    complete, error). error is set when a page failed (items read so far are kept)."""
    items: List[Dict[str, Any]] = []
    idx = 0
    while idx < limit:
        count = min(PAGE, limit - idx)
        params = {"index": idx, "count": count, **(extra or {})}
        data, err = await fetch(service, method, params)
        if err:
            return items, False, err
        page = [x for x in (data if isinstance(data, list) else []) if isinstance(x, dict)]
        items += page
        idx += len(page)
        if len(page) < count:
            return items, True, None
    return items, False, None


async def scan_recordings(fetch: Fetch, limit: int) -> Dict[str, Any]:
    """Current and upcoming recordings (GetCurrentAndUpcomingRecordings; GetUpcomingRecordings when
    that fails on its first page)."""
    extra = {"filters": None, "sorts": None}
    items, complete, err = await scan_pages(fetch, "Scheduler", "GetCurrentAndUpcomingRecordings", limit, extra)
    method = "Scheduler/GetCurrentAndUpcomingRecordings"
    if err and not items:
        items2, complete2, err2 = await scan_pages(fetch, "Scheduler", "GetUpcomingRecordings", limit, extra)
        if not err2 or items2:
            items, complete, method = items2, complete2, "Scheduler/GetUpcomingRecordings"
            err = err2
    return {"items": items, "complete": complete, "error": err, "method": method}


async def scan_jobs(fetch: Fetch, limit: int) -> Dict[str, Any]:
    items, complete, err = await scan_pages(fetch, "Scheduler", "GetRecordingJobs", limit, {"filters": None, "sorts": None})
    return {"items": items, "complete": complete, "error": err, "method": "Scheduler/GetRecordingJobs"}


def _error_text(err: Optional[Dict[str, Any]]) -> str:
    if not err:
        return ""
    kind = err.get("kind")
    msg = str(err.get("error") or err.get("message") or "failed")[:200]
    return f"{kind}: {msg}" if kind else msg


# ------------------------------------------------------------- find airings
SEARCH_PAGE = 100


async def find_airings(
    fetch: Fetch,
    *,
    search: str,
    search_type: int,
    win_s: _dt.datetime,
    win_e: _dt.datetime,
    now: _dt.datetime,
    server_time: Any,
    channel: str = "",
    first_run_only: bool = False,
    limit: int = 25,
    max_scan: int = 300,
    details: bool = False,
    schedule_names: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Search/SearchAirings paged up to max_scan hits, filtered to airings that overlap the
    window (and match channel and first_run_only), sorted by start time."""
    sched_names = schedule_names or SCHEDULE_STATUS
    hits: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    seen = set()
    scanned = 0
    total: Optional[int] = None
    notes: List[str] = []
    exhausted = False
    while scanned < max_scan:
        count = min(SEARCH_PAGE, max_scan - scanned)
        data, err = await fetch("Search", "SearchAirings", {
            "search": search, "index": scanned, "count": count, "type": search_type,
            "highlightStart": "", "highlightEnd": "",
        })
        if err:
            if scanned == 0:
                return err
            notes.append(f"Search/SearchAirings failed after {scanned} hits ({_error_text(err)}); results are partial.")
            break
        res = data if isinstance(data, dict) else {}
        if isinstance(res.get("NumberOfResults"), int):
            total = res["NumberOfResults"]
        page = [h for h in (res.get("Results") or []) if isinstance(h, dict)]
        scanned += len(page)
        for h in page:
            a = h.get("Airing") if isinstance(h.get("Airing"), dict) else None
            if not a or not usable(a.get("Id")):
                continue
            key = str(a["Id"]).lower()
            if key in seen:
                continue
            seen.add(key)
            s, e = airing_times(a)
            if not overlaps(s, e, win_s, win_e):
                continue
            if first_run_only and a.get("FirstRun") is not True:
                continue
            hits.append((a, channel_info(h.get("Channel"), a.get("ChannelId"))))
        if len(page) < count or (total is not None and scanned >= total):
            exhausted = True
            break
    # Channel names for hits whose search result carried no channel.
    missing = sorted({str(c["id"]).lower() for _a, c in hits if c.get("id") and not (c.get("name") or c.get("callsign"))})
    if missing:
        cdata, cerr = await fetch("Scheduler", "GetChannelsFromList", {"channelList": missing[:200]})
        if cerr:
            notes.append(f"Scheduler/GetChannelsFromList failed ({_error_text(cerr)}); some channel names are missing.")
        else:
            by_id = {str(c.get("Id", "")).lower(): channel_info(c) for c in (cdata or []) if isinstance(c, dict)}
            hits = [(a, by_id.get(str(c.get("id", "")).lower(), c) if not c.get("name") else c) for a, c in hits]
    if channel:
        hits = [(a, c) for a, c in hits if channel_matches(c, channel)]
    hits.sort(key=lambda ac: (airing_times(ac[0])[0] or win_e, airing_title(ac[0]).lower()))
    limit = max(1, min(int(limit), 100))
    rows = [airing_row(a, c, server_time, now, sched_names, details) for a, c in hits[:limit]]
    out: Dict[str, Any] = {
        "window": {"start": iso_z(win_s), "end": iso_z(win_e)},
        "server_time_zone": server_time.label() if server_time is not None and server_time.known else None,
        "total_hits": total,
        "scanned_hits": scanned,
        "matched": len(hits),
        "returned": len(rows),
        "airings": rows,
    }
    if not exhausted:
        out["more_hits_unscanned"] = True
        notes.append(
            f"Only the first {scanned} of {total if total is not None else 'more'} search hits were scanned (the guide search "
            "has no time filter). Narrow the search (type=\"title\", more words) or raise max_scan (up to 1000)."
        )
    if len(hits) > len(rows):
        notes.append(f"{len(hits) - len(rows)} more matching airing(s) not returned; raise limit (up to 100) or narrow the window.")
    if out["server_time_zone"] is None:
        notes.append("Server time zone unknown, so server-local times are not shown. Set SNAPSTREAM_SERVER_TZ.")
    if notes:
        out["notes"] = notes
    return out


# ----------------------------------------------------------- schedule check
async def check_schedule(
    fetch: Fetch,
    *,
    server_time: Any,
    now: _dt.datetime,
    scan_limit: int,
    airing_id: str = "",
    series_id: str = "",
    start: Any = None,
    end: Any = None,
    schedule_names: Optional[Dict[str, int]] = None,
    status_names: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """What is already scheduled for an airing, a series or a time window. Returns a dict with
    either 'error' (and 'kind') or the analysis. '_airing' holds the raw airing for the caller and
    is removed before a tool returns."""
    sched_names = schedule_names or SCHEDULE_STATUS
    rec_names = status_names or RECORDING_STATUS
    out: Dict[str, Any] = {}
    notes: List[str] = []
    airing: Optional[Dict[str, Any]] = None
    ch: Dict[str, Any] = {}
    win_s = win_e = None
    movie_id = ""
    if airing_id:
        data, err = await fetch("Scheduler", "GetAiring", {"id": airing_id})
        if err:
            return err
        if not isinstance(data, dict) or not data:
            return {
                "error": f"Airing {airing_id} was not found (Scheduler/GetAiring returned nothing). Use an airing_id from ss_find_airings.",
                "kind": "not_found_or_no_access",
            }
        airing = data
        cdata, cerr = (None, None)
        if usable(airing.get("ChannelId")):
            cdata, cerr = await fetch("Scheduler", "GetChannel", {"channelId": airing["ChannelId"]})
        ch = channel_info(cdata if isinstance(cdata, dict) else None, airing.get("ChannelId"))
        if cerr:
            notes.append(f"Scheduler/GetChannel failed ({_error_text(cerr)}), so the channel name is missing.")
        win_s, win_e = airing_times(airing)
        series_id = series_id or (airing.get("SeriesId") if usable(airing.get("SeriesId")) else "")
        movie_id = airing.get("MovieId") if usable(airing.get("MovieId")) else ""
        out["airing"] = airing_row(airing, ch, server_time, now, sched_names)
        if win_e is not None and win_e <= now:
            notes.append("This airing has already ended.")
    if start not in (None, "") or end not in (None, ""):
        try:
            win_s, win_e = resolve_window(start, end, now, default_days=1)
        except ValueError as exc:
            return {"error": str(exc), "kind": "invalid_argument"}
    if win_s is not None and win_e is not None:
        out["window"] = {
            "start": iso_z(win_s), "end": iso_z(win_e),
            "start_server_local": local_text(server_time, win_s), "end_server_local": local_text(server_time, win_e),
        }
        out["window"] = {k: v for k, v in out["window"].items() if v is not None}
    if not airing and not series_id and win_s is None:
        return {"error": "Pass airingId, seriesId, or a start/end window.", "kind": "invalid_argument"}

    recs = await scan_recordings(fetch, scan_limit)
    jobs: Dict[str, Any] = {"items": [], "complete": True, "error": None, "method": "Scheduler/GetRecordingJobs"}
    if series_id or movie_id:
        jobs = await scan_jobs(fetch, scan_limit)
    tuner: Dict[str, Any] = {}
    tuner_count: Optional[int] = None
    if win_s is not None:
        tdata, terr = await fetch("Scheduler", "GetAllTunerPartProperties", {})
        if terr:
            tuner["note"] = (
                f"Tuner count unavailable (Scheduler/GetAllTunerPartProperties: {_error_text(terr)}; it needs "
                "EditSettings). The API does not expose tuner availability otherwise; the server marks a "
                "recording Conflicted when it has no tuner, after the schedule rebuilds."
            )
        else:
            tuner_count = tuner_part_count(tdata)

    duplicates: List[Dict[str, Any]] = []
    same_episode: List[Dict[str, Any]] = []
    overlapping: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    series_recordings: List[Dict[str, Any]] = []
    windows: List[Tuple[_dt.datetime, _dt.datetime]] = []
    aid = airing.get("Id") if airing else ""
    eid = airing.get("EpisodeId") if airing and airing.get("IsGeneric") is not True else ""
    for r in recs["items"]:
        rs, re_ = recording_times(r)
        if aid and same_id(r.get("AiringId"), aid):
            duplicates.append(recording_row(r, rec_names, "this airing is already scheduled"))
            continue
        if eid and same_id(r.get("EpisodeId"), eid):
            same_episode.append(recording_row(r, rec_names, "same episode, another airing"))
        if series_id and same_id(r.get("SeriesId"), series_id):
            series_recordings.append(recording_row(r, rec_names))
            if r.get("StatusId") == CONFLICTED_RECORDING and win_s is None:
                conflicts.append(recording_row(r, rec_names, "a recording of this series is Conflicted"))
        if win_s is not None and win_e is not None and overlaps(rs, re_, win_s, win_e):
            overlapping.append(recording_row(r, rec_names))
            windows.append((rs, re_))  # type: ignore[arg-type]
            if r.get("StatusId") == CONFLICTED_RECORDING:
                conflicts.append(recording_row(r, rec_names, "overlaps this time and is Conflicted (no tuner)"))
    if airing:
        st = airing.get("ScheduleStatus")
        if st in SCHEDULED and not duplicates:
            dup = {"airing_id": aid, "schedule_status": enum_name(sched_names, st), "why": "the guide marks this airing as scheduled"}
            if usable(airing.get("RecordingJobId")):
                dup["job_id"] = airing["RecordingJobId"]
            duplicates.append(dup)
        if st == CONFLICTED_SCHEDULE:
            conflicts.insert(0, {"airing_id": aid, "why": "the guide marks this airing Conflicted"})
    series_jobs: List[Dict[str, Any]] = []
    raw_series_jobs: List[Dict[str, Any]] = []
    for j in jobs["items"]:
        if series_id and same_id(j.get("SeriesId"), series_id):
            raw_series_jobs.append(j)
            series_jobs.append(job_row(j, "a recording job for this series"))
        elif movie_id and same_id(j.get("MovieId"), movie_id):
            series_jobs.append(job_row(j, "a recording job for this movie"))

    def listed(name: str, rows: List[Dict[str, Any]]) -> None:
        if rows:
            out[name] = rows[:MAX_LISTED]
            if len(rows) > MAX_LISTED:
                out[f"{name}_count"] = len(rows)

    out["already_scheduled"] = bool(duplicates)
    listed("duplicates", duplicates)
    listed("same_episode_elsewhere", same_episode)
    listed("existing_jobs", series_jobs)
    listed("conflicts", conflicts)
    listed("overlapping_recordings", overlapping)
    if series_id and not airing:
        listed("series_recordings", series_recordings)
    if win_s is not None and win_e is not None:
        peak = peak_concurrency(windows, win_s, win_e)
        tuner["peak_overlapping_recordings"] = peak
        if tuner_count is not None:
            tuner["tuner_parts"] = tuner_count
            tuner["free_at_peak"] = max(0, tuner_count - peak)
            tuner["estimate"] = (
                "likely no free tuner at the busiest moment" if peak >= tuner_count else "a tuner is likely free"
            ) + " (estimate: tuners are tied to sources, and the API does not say which tuner can take which channel)"
        out["tuners"] = tuner
    scanned = {
        "recordings": len(recs["items"]),
        "recordings_method": recs["method"],
        "recordings_complete": recs["complete"],
    }
    if recs["error"]:
        scanned["recordings_error"] = _error_text(recs["error"])
    if series_id or movie_id:
        scanned.update({"recording_jobs": len(jobs["items"]), "recording_jobs_complete": jobs["complete"]})
        if jobs["error"]:
            scanned["recording_jobs_error"] = _error_text(jobs["error"])
    out["scanned"] = scanned
    if not recs["complete"] or ((series_id or movie_id) and not jobs["complete"]):
        notes.append(
            f"The scan stopped at {scan_limit} items (SNAPSTREAM_MCP_SCHEDULE_SCAN_LIMIT) or on an error, so "
            "duplicates and overlaps past that point are not shown."
        )
    if series_id:
        out["series_id"] = series_id
    if notes:
        out["notes"] = notes
    out["_airing"] = airing
    out["_channel"] = ch
    out["_movie_id"] = movie_id
    out["_series_jobs"] = raw_series_jobs
    return out


def check_lines(check: Dict[str, Any], mode: str, blocking: Optional[List[Dict[str, Any]]] = None) -> List[str]:
    """Preview lines for the duplicates, conflicts, overlaps and tuner estimate of a check.
    blocking: the existing jobs that make this request a duplicate (series_duplicates); every
    other existing job is listed as information only."""
    lines: List[str] = []

    def rec_text(r: Dict[str, Any]) -> str:
        bits = [r.get("title", "")]
        if r.get("channel"):
            bits.append(f"on {r['channel']}")
        if r.get("start"):
            bits.append(f"{r['start']} to {r.get('end') or '?'}")
        if r.get("status"):
            bits.append(f"[{r['status']}]")
        return " ".join(b for b in bits if b)

    dups = check.get("duplicates") or []
    jobs = check.get("existing_jobs") or []
    blocking = blocking or []
    blocking_ids = {str(b.get("job_id")).lower() for b in blocking}

    def job_text(j: Dict[str, Any]) -> str:
        kind = j.get("job_type", "job") + (f" {j['series_job_type']}" if j.get("series_job_type") else "")
        return (f"{j.get('title', '')} ({kind} {j.get('job_id')})" + (" on any channel" if j.get("any_channel") else "")
                + (" [disabled]" if j.get("enabled") is False else ""))

    if dups:
        for d in dups[:5]:
            lines.append(f"!! DUPLICATE: {d.get('why', 'already scheduled')}" + (f": {rec_text(d)}" if d.get("start") else "")
                         + (f" (job {d['job_id']})" if d.get("job_id") else ""))
    for b in blocking[:5]:
        lines.append(f"!! DUPLICATE: {b.get('why', 'existing job')}: {job_text(b)}")
    for j in [j for j in jobs if str(j.get("job_id")).lower() not in blocking_ids][:5]:
        lines.append(f"Existing job: {j.get('why', 'existing job')} (not a duplicate of this request): {job_text(j)}")
    if not dups and not blocking:
        lines.append("Duplicates:  none found")
    for r in (check.get("same_episode_elsewhere") or [])[:3]:
        lines.append(f"Same episode: also scheduled at another time: {rec_text(r)}")
    conflicts = check.get("conflicts") or []
    for c in conflicts[:5]:
        lines.append(f"!! CONFLICT: {c.get('why', 'conflicted')}" + (f": {rec_text(c)}" if c.get("start") else ""))
    if not conflicts:
        lines.append("Conflicts:   none marked by the server")
    over = check.get("overlapping_recordings") or []
    n_over = check.get("overlapping_recordings_count", len(over))
    lines.append(f"Overlapping: {n_over} other recording(s) in this time" + (": " + "; ".join(rec_text(r) for r in over[:3]) if over else ""))
    t = check.get("tuners") or {}
    if "tuner_parts" in t:
        lines.append(
            f"Tuners:      {t['tuner_parts']} tuner part(s), peak {t['peak_overlapping_recordings']} overlapping; {t['estimate']}"
        )
    elif t.get("note"):
        lines.append(f"Tuners:      {t['note']}")
    sc = check.get("scanned") or {}
    complete = sc.get("recordings_complete") and sc.get("recording_jobs_complete", True)
    lines.append(
        f"Checked:     {sc.get('recordings', 0)} current and upcoming recordings"
        + (f" and {sc['recording_jobs']} recording jobs" if "recording_jobs" in sc else "")
        + ("" if complete else " (PARTIAL: see notes)")
    )
    for err_key in ("recordings_error", "recording_jobs_error"):
        if sc.get(err_key):
            lines.append(f"!! CHECK INCOMPLETE: {err_key.replace('_', ' ')}: {sc[err_key]}")
    return lines


def public_check(check: Dict[str, Any]) -> Dict[str, Any]:
    """The check without its internal keys."""
    return {k: v for k, v in check.items() if not k.startswith("_")}
