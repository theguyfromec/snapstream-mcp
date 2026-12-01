"""Response normalization for agent-friendly output.

* Unwraps the WCF "<Method>Result" envelope.
* Converts "/Date(ms[+-hhmm])/" to ISO 8601 UTC. The ms value is always UTC; the optional offset
  only records the server's local zone, so it does not shift the instant.
* Maps the .NET min date and the empty GUID (both mean "unset") to None. A min date of local or
  unspecified kind can arrive shifted by the server's UTC offset (up to 14 hours), so any instant
  within 14 hours of the min date counts as unset.
* Keeps ISO 8601 durations and adds a sibling "<key>_seconds" number.
* Tick-valued fields (100 ns units: StartPosition, EndPosition, *Ticks, and SmartChapter Start/End
  when the caller says so) keep their integer and gain a sibling "<key>_seconds" number.
* Turns Key/Value pair arrays ([{"Key": k, "Value": v}, ...]) into one object {k: v}.
* Optionally drops null and empty fields, keeps only selected fields (dotted paths), drops default
  values (0 and false), and caps the serialized size with a paging hint.
* Converts agent-supplied ISO 8601 date-times to the "/Date(ms)/" form for requests.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

DATE_RE = re.compile(r"^/Date\((-?\d+)([+-]\d{4})?\)/$")
DURATION_RE = re.compile(
    r"^(-)?P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$"
)
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
EMPTY_GUID = "00000000-0000-0000-0000-000000000000"
MIN_DATE_MS = -62135596800000
# DateTime.MinValue of kind Local or Unspecified serializes as UTC-shifted ticks plus an offset, for
# example "/Date(-62135575200000-0600)/". UTC offsets never exceed 14 hours.
UNSET_DATE_MAX_MS = MIN_DATE_MS + 14 * 3600 * 1000
TICKS_PER_SECOND = 10_000_000  # .NET ticks are 100 ns
# int64 tick fields in the API schemas (the catalog's tick_fields list is the authority at runtime).
DEFAULT_TICK_KEYS = frozenset(
    ("StartPosition", "EndPosition", "StartTicks", "EndTicks", "NewStartTicks", "NewEndTicks", "TimeoutTicks")
)
_UTC = _dt.timezone.utc
_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_UTC)


# ------------------------------------------------------------------ scalars
def wcf_date_to_iso(value: str) -> Optional[str]:
    """'/Date(1795552679779)/' -> '2026-11-24T...Z'. Min date and unparsable values -> None."""
    m = DATE_RE.match(value)
    if not m:
        return None
    ms = int(m.group(1))
    if ms <= UNSET_DATE_MAX_MS:
        return None
    try:
        dt = _EPOCH + _dt.timedelta(milliseconds=ms)
    except OverflowError:
        return None
    text = dt.isoformat(timespec="milliseconds" if ms % 1000 else "seconds")
    return text.replace("+00:00", "Z")


def iso_duration_seconds(value: str) -> Optional[float]:
    """'PT37M58.4304474S' -> 2278.4304474. Returns None when value is not an ISO 8601 duration."""
    m = DURATION_RE.match(value)
    if not m or value.endswith("T"):
        return None
    sign, d, h, mi, s = m.groups()
    if not any((d, h, mi, s)):
        return None
    total = float(d or 0) * 86400 + float(h or 0) * 3600 + float(mi or 0) * 60 + float(s or 0)
    total = round(total, 3)
    return -total if sign else total


def is_guid(value: Any) -> bool:
    return isinstance(value, str) and bool(GUID_RE.match(value))


def to_wcf_date(value: Any) -> Any:
    """Agent input -> '/Date(ms)/'. Accepts ISO 8601 (Z or offset; naive is taken as UTC), epoch ms,
    or an existing '/Date(...)/' string. Raises ValueError for anything else."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("expected an ISO 8601 date-time")
    if isinstance(value, (int, float)):
        return f"/Date({int(value)})/"
    if not isinstance(value, str):
        raise ValueError("expected an ISO 8601 date-time string")
    s = value.strip()
    if DATE_RE.match(s):
        return s
    if s.lower() == "now":
        dt = _dt.datetime.now(_UTC)
    else:
        try:
            dt = _dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            raise ValueError(f"not an ISO 8601 date-time: {s[:40]!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    ms = int(round((dt - _EPOCH).total_seconds() * 1000))
    return f"/Date({ms})/"


def seconds_to_ticks(seconds: float) -> int:
    """Seconds -> 100 ns ticks (rounded to the nearest tick)."""
    return int(round(float(seconds) * TICKS_PER_SECOND))


def ticks_to_seconds(ticks: int) -> float:
    """100 ns ticks -> seconds (millisecond precision)."""
    return round(int(ticks) / TICKS_PER_SECOND, 3)


_CLOCK_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)$")


def parse_clip_time(value: Any) -> float:
    """A clip in or out point -> seconds from the start of the file. Accepts a number of seconds,
    "hh:mm:ss(.fff)" or "mm:ss(.fff)", or "ms:<n>" for milliseconds (the unit search refinement
    hits use). Raises ValueError otherwise."""
    if isinstance(value, bool) or value is None:
        raise ValueError("expected seconds, 'hh:mm:ss(.fff)' or 'ms:<n>'")
    if isinstance(value, (int, float)):
        secs = float(value)
    elif isinstance(value, str):
        s = value.strip().lower()
        if s.startswith("ms:"):
            try:
                secs = float(s[3:].strip()) / 1000.0
            except ValueError:
                raise ValueError(f"not a millisecond value: {value!r}") from None
        else:
            m = _CLOCK_RE.match(s)
            if m:
                h, mi, sec = m.groups()
                if int(mi) >= 60 or float(sec) >= 60:
                    raise ValueError(f"minutes and seconds must be under 60: {value!r}")
                secs = int(h or 0) * 3600 + int(mi) * 60 + float(sec)
            else:
                try:
                    secs = float(s)
                except ValueError:
                    raise ValueError(f"expected seconds, 'hh:mm:ss(.fff)' or 'ms:<n>', got {value!r}") from None
    else:
        raise ValueError("expected seconds, 'hh:mm:ss(.fff)' or 'ms:<n>'")
    if secs != secs or secs < 0:  # NaN or negative
        raise ValueError(f"time must be zero or positive, got {value!r}")
    return secs


def iso_now_plus(hours: float = 0.0) -> str:
    dt = _dt.datetime.now(_UTC) + _dt.timedelta(hours=hours)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


# --------------------------------------------------------------- structures
def unwrap_result(data: Any, method: Optional[str] = None) -> Any:
    """{'GetMediaItemsResult': [...]} -> [...]."""
    if isinstance(data, dict) and len(data) == 1:
        (key, val), = data.items()
        if (method and key == f"{method}Result") or (isinstance(key, str) and key.endswith("Result")):
            return val
    return data


# Receives the '+hhmm' offset of a /Date value and the value's own instant (ms since the epoch).
OffsetObserver = Optional[Callable[[str, int], None]]


def _norm_scalar(value: Any, observer: OffsetObserver = None) -> Any:
    if isinstance(value, str):
        if value.startswith("/Date("):
            m = DATE_RE.match(value)
            if m:
                if observer is not None and m.group(2) and int(m.group(1)) > UNSET_DATE_MAX_MS:
                    observer(m.group(2), int(m.group(1)))
                return wcf_date_to_iso(value)
            return value
        if value == EMPTY_GUID:
            return None
    return value


def _key_value_object(items: List[Any]) -> Optional[Dict[str, Any]]:
    """[{"Key": "a", "Value": 1}, ...] -> {"a": 1, ...}, or None when the list is not a clean
    Key/Value pair list (other fields, non-scalar or duplicate keys)."""
    if not items:
        return None
    out: Dict[str, Any] = {}
    for it in items:
        if not isinstance(it, dict):
            return None
        names = {str(k).lower(): k for k in it if k != "__type"}
        if set(names) != {"key", "value"}:
            return None
        key = it[names["key"]]
        if isinstance(key, bool) or not isinstance(key, (str, int)):
            return None
        key = str(key)
        if key in out:
            return None
        out[key] = it[names["value"]]
    return out


def normalize(data: Any, tick_keys: Optional[Iterable[str]] = None, observer: OffsetObserver = None) -> Any:
    """Recursively convert dates, unset GUIDs and durations (adds '<key>_seconds'). Integer values
    of the tick_keys fields (default DEFAULT_TICK_KEYS) also gain '<key>_seconds'. Key/Value pair
    lists become objects. observer, when given, receives the '+hhmm' offset of every /Date value
    that carries one (the server's local zone)."""
    keys = DEFAULT_TICK_KEYS if tick_keys is None else frozenset(tick_keys)
    return _normalize(data, keys, observer)


def _normalize(data: Any, keys: frozenset, observer: OffsetObserver = None) -> Any:
    if isinstance(data, dict):
        out: Dict[str, Any] = {}
        for k, v in data.items():
            nv = _normalize(v, keys, observer)
            out[k] = nv
            if f"{k}_seconds" in data:
                continue
            if isinstance(v, str) and v.startswith(("P", "-P")):
                secs = iso_duration_seconds(v)
                if secs is not None:
                    out[f"{k}_seconds"] = secs
            elif k in keys and isinstance(v, int) and not isinstance(v, bool):
                out[f"{k}_seconds"] = ticks_to_seconds(v)
        return out
    if isinstance(data, list):
        kv = _key_value_object(data)
        if kv is not None:
            return {k: _normalize(v, keys, observer) for k, v in kv.items()}
        return [_normalize(v, keys, observer) for v in data]
    return _norm_scalar(data, observer)


def compact(data: Any) -> Any:
    """Drop None, empty strings, empty lists and empty dicts. Keeps False and 0."""
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            cv = compact(v)
            if cv is None or cv == "" or cv == [] or cv == {}:
                continue
            out[k] = cv
        return out
    if isinstance(data, list):
        return [compact(v) for v in data]
    return data


def drop_defaults(data: Any) -> Any:
    """Drop object fields whose value is a default: false, 0, 0.0, or a zero ISO duration (with
    its '<key>_seconds' sibling). List items are kept."""
    if isinstance(data, dict):
        out = {}
        zero_durations = {
            k for k, v in data.items() if isinstance(v, str) and v.startswith("P") and iso_duration_seconds(v) == 0
        }
        for k, v in data.items():
            if v is False or (isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0):
                continue
            if k in zero_durations or (k.endswith("_seconds") and k[: -len("_seconds")] in zero_durations):
                continue
            out[k] = drop_defaults(v)
        return out
    if isinstance(data, list):
        return [drop_defaults(v) for v in data]
    return data


def _field_tree(paths: Sequence[str]) -> Dict[str, Any]:
    """['Id', 'Results.ItemId'] -> {'id': None, 'results': {'itemid': None}} (lower case)."""
    tree: Dict[str, Any] = {}
    for path in paths:
        parts = [p.strip().lower() for p in str(path).split(".") if p.strip()]
        if not parts:
            continue
        node = tree
        for part in parts[:-1]:
            if part in node and node[part] is None:
                break  # the whole field is already kept
            node = node.setdefault(part, {})
        else:
            node[parts[-1]] = None  # a whole field wins over a sub-path of it
    return tree


def select_fields(data: Any, paths: Sequence[str]) -> Tuple[Any, List[str]]:
    """Keep only the given fields. Paths are case-insensitive and dotted for nested fields
    ('Results.ItemId'); a path applies to every item of a list it passes through. A kept field
    brings its '<field>_seconds' sibling along. Returns (data, paths that matched nothing)."""
    clean = [str(p).strip() for p in paths if str(p).strip()]
    tree = _field_tree(clean)
    hit: set = set()

    def proj(obj: Any, node: Dict[str, Any], prefix: Tuple[str, ...]) -> Any:
        if isinstance(obj, list):
            return [proj(x, node, prefix) for x in obj]
        if not isinstance(obj, dict):
            return obj
        lower = {str(k).lower(): k for k in obj}
        out: Dict[str, Any] = {}
        for seg, sub in node.items():
            k = lower.get(seg)
            if k is None:
                continue
            path = prefix + (seg,)
            if sub is None:
                hit.add(path)
                out[k] = obj[k]
                sib = lower.get(f"{seg}_seconds")
                if sib is not None:
                    out[sib] = obj[sib]
            else:
                out[k] = proj(obj[k], sub, path)
        return out

    result = proj(data, tree, ())
    def matched(p: str) -> bool:
        parts = tuple(x.strip().lower() for x in p.split(".") if x.strip())
        return any(parts[:i] in hit for i in range(1, len(parts) + 1))

    unmatched = [p for p in clean if not matched(p)]
    return result, unmatched


def _sample_keys(data: Any, limit: int = 60) -> List[str]:
    """Field names of the first object in data (or of data itself), for an unmatched-fields hint."""
    obj = data
    if isinstance(obj, list):
        obj = next((x for x in obj if isinstance(x, dict)), None)
    if not isinstance(obj, dict):
        return []
    return sorted(str(k) for k in obj)[:limit]


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":")))


def _fit_list(items: List[Any], budget: int) -> int:
    """How many leading items fit in budget characters."""
    used, n = 2, 0
    for it in items:
        used += _size(it) + 1
        if used > budget:
            break
        n += 1
    return n


def cap_output(data: Any, max_chars: int, *, index: Optional[int] = None, paged: bool = False) -> Dict[str, Any]:
    """Wrap data as {'result': ...} and trim it to about max_chars of JSON.

    Lists keep as many leading items as fit. A dict keeps its fields and trims its largest list.
    Anything else that is too big becomes a text prefix. 'truncated' and 'hint' explain how to
    fetch the rest."""
    if _size(data) <= max_chars:
        return {"result": data, "truncated": False}
    page_hint = ""
    if paged:
        page_hint = " This method is paged: call it again with a smaller count, or with index advanced past the items returned."
    if isinstance(data, list):
        n = _fit_list(data, max_chars)
        nxt = (index or 0) + n
        return {
            "result": data[:n],
            "truncated": True,
            "items_returned": n,
            "items_in_response": len(data),
            "hint": f"Output capped at about {max_chars} characters; {len(data) - n} item(s) omitted."
            + (f" Next page: index={nxt}." if paged else "")
            + page_hint,
        }
    if isinstance(data, dict):
        lists = [(k, v) for k, v in data.items() if isinstance(v, list) and v]
        if lists:
            key, big = max(lists, key=lambda kv: _size(kv[1]))
            rest = {k: v for k, v in data.items() if k != key}
            budget = max_chars - _size(rest) - len(key) - 10
            if budget > 0:
                n = _fit_list(big, budget)
                trimmed = {**rest, key: big[:n]}
                return {
                    "result": trimmed,
                    "truncated": True,
                    "trimmed_field": key,
                    "items_returned": n,
                    "items_in_response": len(big),
                    "hint": f"Output capped at about {max_chars} characters; '{key}' trimmed to {n} of {len(big)} item(s)."
                    + page_hint,
                }
    text = json.dumps(data, ensure_ascii=False, default=str)
    return {
        "result_text": text[:max_chars],
        "truncated": True,
        "hint": f"Output capped at {max_chars} of {len(text)} characters." + page_hint,
    }


SECRET_FIELD_RE = re.compile(
    r"(?i)(passw|passwd|passphrase|secret|token|api_?key|access_?key|private_?key|credential|connection_?string|auth_?code|session_?key)"
)
# Stricter matching for responses whose schema is undocumented and may hold destination or
# device credentials (export destinations, task actions, external tuner properties).
STRICT_SECRET_FIELD_RE = re.compile(r"(?i)(pass|secret|token|key|credential|user|login|account|auth|cert|sas|signature)")
STRICT_REDACT_METHODS = re.compile(r"(?i)(ExportDestination|TaskAction|TunerPartProperties|ExternalTunerProperties)")
# Write methods whose parameters may carry destination or account credentials (AccountKey,
# StreamKey, UserName and the like). Their previews and audit lines use strict masking.
STRICT_REDACT_WRITE_METHODS = re.compile(
    r"(?i)(ExportDestination|TaskAction|TunerPartProperties|ExternalTunerProperties|^StreamTo\w*Live$|^Federated)"
)
REDACTED_FIELD = "[REDACTED]"


def redact_fields(data: Any, strict: bool = False) -> Any:
    """Mask values of credential-looking keys anywhere in a structure. Booleans and nulls are kept
    (a flag such as HasPassword reveals nothing); every other value is replaced."""
    pat = STRICT_SECRET_FIELD_RE if strict else SECRET_FIELD_RE
    if isinstance(data, dict):
        out: Dict[str, Any] = {}
        for k, v in data.items():
            if isinstance(k, str) and pat.search(k) and not isinstance(v, bool) and v is not None and v != "":
                kl = k.lower()
                if strict and not pat.search(kl.replace("user", "").replace("account", "")) and (
                    (kl.endswith("id") and (is_guid(v) or isinstance(v, int)))
                    or (kl.endswith(("count", "type")) and isinstance(v, (int, float)))
                ):
                    out[k] = v  # identifiers such as UserId or AccountType are not credentials
                else:
                    out[k] = REDACTED_FIELD
            else:
                out[k] = redact_fields(v, strict)
        return out
    if isinstance(data, list):
        return [redact_fields(v, strict) for v in data]
    return data


def shape(obj: Any, depth: int = 0, max_depth: int = 3) -> Any:
    """Describe the structure of obj (types and keys) without exposing any values."""
    if isinstance(obj, dict):
        if depth >= max_depth:
            return f"dict[{len(obj)} keys]"
        return {k: shape(v, depth + 1, max_depth) for k, v in list(obj.items())[:40]}
    if isinstance(obj, list):
        if not obj:
            return "list[0]"
        return [f"list[{len(obj)}] of", shape(obj[0], depth + 1, max_depth)]
    if obj is None:
        return "null"
    return type(obj).__name__


def format_response(
    raw: Any,
    method: str,
    *,
    max_chars: int,
    drop_empty: bool = True,
    index: Optional[int] = None,
    paged: bool = False,
    tick_keys: Optional[Iterable[str]] = None,
    observer: OffsetObserver = None,
    fields: Optional[Sequence[str]] = None,
    omit_defaults: bool = False,
) -> Dict[str, Any]:
    data = normalize(unwrap_result(raw, method), tick_keys, observer)
    data = redact_fields(data, strict=bool(STRICT_REDACT_METHODS.search(method)))
    if drop_empty:
        data = compact(data)
    unmatched: List[str] = []
    sample: List[str] = []
    if fields:
        sample = _sample_keys(data)
        data, unmatched = select_fields(data, fields)
    if omit_defaults:
        data = drop_defaults(data)
        if drop_empty:
            data = compact(data)
    out = cap_output(data, max_chars, index=index, paged=paged)
    if unmatched:
        out["fields_unmatched"] = unmatched
        out["fields_available"] = sample
    return out


def seconds_to_clock(sec: float, fraction: bool = False) -> str:
    """Seconds -> 'hh:mm:ss' ('hh:mm:ss.fff' with fraction=True when there is a fractional part)."""
    total = max(0.0, float(sec))
    if fraction:
        ms = int(round(total * 1000))
        whole, frac = divmod(ms, 1000)
        base = f"{whole // 3600:02d}:{(whole % 3600) // 60:02d}:{whole % 60:02d}"
        return base + (f".{frac:03d}" if frac else "")
    s = int(total)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


EPOCH_MS_MIN = 100_000_000_000  # 1e11 ms is March 1973; larger numbers are epoch milliseconds
EPOCH_S_MIN = 1_000_000_000  # 1e9 s is September 2001; no caption offset is that long


def _numeric_time(value: float, key: str) -> Tuple[Optional[float], str]:
    """Number -> (seconds, kind). The unit comes from the field name when it says so (StartMs,
    StartMilliseconds, StartSeconds); otherwise from the magnitude."""
    v = float(value)
    k = key.lower()
    if abs(v) >= EPOCH_MS_MIN:
        return v / 1000.0, "epoch_s"
    if k.endswith(("ms", "millis", "milliseconds")):
        return v / 1000.0, "offset_s"
    if k.endswith(("seconds", "secs", "sec")):
        return (v, "epoch_s") if abs(v) >= EPOCH_S_MIN else (v, "offset_s")
    if abs(v) >= EPOCH_S_MIN:
        return v, "epoch_s"
    # Unit unknown: large values are taken as milliseconds (over about 2.8 hours as seconds).
    return (v / 1000.0, "offset_s") if abs(v) > 10_000_000 else (v, "offset_s")


def parse_time_value(value: Any, key: str = "") -> Tuple[Optional[float], str]:
    """Interpret a caption time value. Returns (number, kind) where kind is 'epoch_s' for absolute
    instants, 'offset_s' for offsets in seconds, or '' when unknown. key is the field name; a
    numeric value takes its unit from it when the name ends in ms/milliseconds or seconds."""
    if isinstance(value, bool) or value is None:
        return None, ""
    if isinstance(value, (int, float)):
        return _numeric_time(value, key or "")
    if isinstance(value, str):
        m = DATE_RE.match(value)
        if m:
            ms = int(m.group(1))
            return (None, "") if ms <= UNSET_DATE_MAX_MS else (ms / 1000.0, "epoch_s")
        d = iso_duration_seconds(value)
        if d is not None:
            return d, "offset_s"
        tm = re.match(r"^(?:(\d+)\.)?(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)$", value)
        if tm:
            days, h, mi, s = tm.groups()
            return int(days or 0) * 86400 + int(h) * 3600 + int(mi) * 60 + float(s), "offset_s"
        try:
            dt = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_UTC)
            return (dt - _EPOCH).total_seconds(), "epoch_s"
        except ValueError:
            return None, ""
    return None, ""
