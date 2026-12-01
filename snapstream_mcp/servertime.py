"""The SnapStream server's local time zone.

Most API dates are UTC, but a few things use the server's local time:
* Logger LogEntry.InsertTime is server-local wall-clock time serialized as if it were UTC (the spec:
  "in Local Time on the Server (as opposed to the usual UTC)").
* The AFTER: and BEFORE: search operators parse their date-time in server-local time.

The zone comes from SNAPSTREAM_SERVER_TZ (an IANA name such as America/Chicago, or a fixed offset
such as -06:00, -0600, UTC-6 or UTC) or, when that is not set, from the last non-null UTC offset seen
on a "/Date(ms+hhmm)/" value in a response (the only in-band signal of the server's zone). An
observed offset is a fixed offset: it does not follow daylight saving changes.
"""

from __future__ import annotations

import datetime as _dt
import re
import threading
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .formatting import DATE_RE, UNSET_DATE_MAX_MS

_UTC = _dt.timezone.utc
_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_UTC)
_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.I)
# Response fields that hold server-local wall-clock time labeled as UTC, per service.
SERVER_LOCAL_FIELDS: Dict[str, Tuple[str, ...]] = {"Logger": ("InsertTime",)}
# An explicit instant inside AFTER: or BEFORE:, with Z or an offset. Optional quotes around it.
_SEARCH_DATE_RE = re.compile(
    r"\b(AFTER|BEFORE):(\s*)(\"?)(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}))\3",
    re.I,
)


def _fmt_offset(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "-"
    m = abs(minutes)
    return f"{sign}{m // 60:02d}:{m % 60:02d}"


def parse_zone(text: str) -> Tuple[Optional[_dt.tzinfo], str, Optional[str]]:
    """'America/Chicago', '-06:00', '-0600', 'UTC-6', 'UTC' -> (tzinfo, label, error)."""
    t = (text or "").strip()
    if not t:
        return None, "", None
    if t.upper() in ("UTC", "GMT", "Z"):
        return _UTC, "UTC", None
    m = _OFFSET_RE.match(t)
    if m:
        sign, hh, mm = m.groups()
        minutes = int(hh) * 60 + int(mm or 0)
        if minutes > 14 * 60:
            return None, "", f"SNAPSTREAM_SERVER_TZ offset {t!r} is more than 14 hours"
        minutes = -minutes if sign == "-" else minutes
        return _dt.timezone(_dt.timedelta(minutes=minutes)), _fmt_offset(minutes), None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(t), t, None
    except Exception:  # noqa: BLE001 - unknown name, or no tz database (Windows without tzdata)
        return None, "", (
            f"SNAPSTREAM_SERVER_TZ {t!r} is not a known time zone here. Use a fixed offset such as -06:00, "
            "or install the tzdata package for IANA names such as America/Chicago."
        )


# A /Date local offset is the zone's offset at that value's own instant, so a date from the other
# daylight-saving season carries the other offset. Only offsets from instants this close to now
# replace a recent one; an older or future one is used only while nothing closer has been seen.
OBSERVE_WINDOW = _dt.timedelta(days=3)


class ServerTime:
    """Tracks the server's zone: configured, or observed from /Date offsets (the one whose instant
    is closest to now, see OBSERVE_WINDOW)."""

    def __init__(self, configured: str = "", now: Optional[Callable[[], _dt.datetime]] = None) -> None:
        self.configured_text = (configured or "").strip()
        self._tz, self._label, self.error = parse_zone(self.configured_text)
        self._now = now or (lambda: _dt.datetime.now(_UTC))
        self._observed: Optional[int] = None  # minutes east of UTC
        self._observed_at: Optional[str] = None
        self._observed_for: Optional[str] = None  # the instant the offset belongs to
        self._observed_distance: Optional[_dt.timedelta] = None  # that instant's distance from now, when seen
        self._lock = threading.Lock()

    # ------------------------------------------------------------ observing
    def observe(self, offset: str, at_ms: Optional[int] = None) -> None:
        """Record a '+hhmm' or '-hhmm' offset from a /Date value whose instant is at_ms (ms since the
        epoch; None means now). An offset from an instant within OBSERVE_WINDOW of now replaces the
        stored one; one from further away is kept only when it is closer to now than the stored one
        and that one is not within the window either."""
        if not offset or len(offset) != 5:
            return
        try:
            minutes = int(offset[1:3]) * 60 + int(offset[3:5])
        except ValueError:
            return
        if minutes > 14 * 60:
            return
        minutes = -minutes if offset[0] == "-" else minutes
        now = self._now()
        instant = now
        if at_ms is not None:
            try:
                instant = _dt.datetime.fromtimestamp(at_ms / 1000, _UTC)
            except (OverflowError, OSError, ValueError):
                return
        distance = abs(now - instant)
        with self._lock:
            best = self._observed_distance
            recent = distance <= OBSERVE_WINDOW
            if not (best is None or recent or (best > OBSERVE_WINDOW and distance < best)):
                return
            self._observed = minutes
            self._observed_distance = distance
            self._observed_at = now.astimezone(_UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
            self._observed_for = instant.astimezone(_UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    def observe_text(self, value: str) -> None:
        m = DATE_RE.match(value) if isinstance(value, str) else None
        if m and m.group(2) and int(m.group(1)) > UNSET_DATE_MAX_MS:
            self.observe(m.group(2), int(m.group(1)))

    # ------------------------------------------------------------- the zone
    @property
    def known(self) -> bool:
        return self.tzinfo() is not None

    def tzinfo(self) -> Optional[_dt.tzinfo]:
        if self._tz is not None:
            return self._tz
        with self._lock:
            obs = self._observed
        return _dt.timezone(_dt.timedelta(minutes=obs)) if obs is not None else None

    def source(self) -> str:
        if self._tz is not None:
            return "setting"
        return "observed" if self._observed is not None else "unknown"

    def label(self) -> str:
        if self._tz is not None:
            return self._label
        with self._lock:
            obs = self._observed
        return _fmt_offset(obs) if obs is not None else ""

    def describe(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"source": self.source(), "zone": self.label() or None}
        if self.source() == "observed":
            out["observed_at"] = self._observed_at
            out["observed_for"] = self._observed_for
            out["note"] = (
                "Taken from a /Date offset in a response: the one whose own date is closest to now "
                "(dates more than 3 days away, which may be from the other daylight-saving season, do "
                "not replace it). It is a fixed offset: conversions of times in the other season are "
                "an hour off. Set SNAPSTREAM_SERVER_TZ to an IANA zone for exact conversion."
            )
        elif self.source() == "unknown":
            out["note"] = (
                "Not configured and no /Date offset seen yet. Set SNAPSTREAM_SERVER_TZ (for example "
                "America/Chicago or -06:00), or make any read that returns dates."
            )
        if self.error:
            out["setting_error"] = self.error
        return out

    # ---------------------------------------------------------- conversions
    def wall_to_utc(self, wall: _dt.datetime) -> Optional[_dt.datetime]:
        """A naive server-local wall-clock time -> an aware UTC datetime (None when unknown)."""
        tz = self.tzinfo()
        if tz is None:
            return None
        return wall.replace(tzinfo=tz).astimezone(_UTC)

    def utc_to_wall(self, instant: _dt.datetime) -> Optional[_dt.datetime]:
        """An aware instant -> naive server-local wall-clock time (None when unknown)."""
        tz = self.tzinfo()
        if tz is None:
            return None
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=_UTC)
        return instant.astimezone(tz).replace(tzinfo=None)

    # ------------------------------------------------------ server-local fields
    def localize_fields(self, data: Any, names: Iterable[str]) -> Tuple[Any, int]:
        """Fix fields that hold server-local wall-clock time serialized as UTC. Works on raw
        (unnormalized) data: a '/Date(ms)/' with no offset is taken as wall-clock time, converted to
        the real UTC instant and re-serialized; '<field>_server_local' keeps the wall-clock text.
        A value that carries an offset is already a real instant and is left alone. Returns (data,
        number of values seen). With the zone unknown, values are left alone (and still counted)."""
        keys = frozenset(names)
        seen = [0]
        tz_known = self.known

        def fix(o: Any) -> Any:
            if isinstance(o, list):
                return [fix(x) for x in o]
            if not isinstance(o, dict):
                return o
            out: Dict[str, Any] = {}
            for k, v in o.items():
                if k in keys and isinstance(v, str):
                    m = DATE_RE.match(v)
                    if m and int(m.group(1)) > UNSET_DATE_MAX_MS:
                        seen[0] += 1
                        if not m.group(2) and tz_known:
                            wall = (_EPOCH + _dt.timedelta(milliseconds=int(m.group(1)))).replace(tzinfo=None)
                            utc = self.wall_to_utc(wall)
                            if utc is not None:
                                ms = int(round((utc - _EPOCH).total_seconds() * 1000))
                                out[k] = f"/Date({ms})/"
                                out[f"{k}_server_local"] = wall.isoformat(
                                    timespec="milliseconds" if wall.microsecond else "seconds"
                                )
                                continue
                    out[k] = v
                else:
                    out[k] = fix(v)
            return out

        return fix(data), seen[0]

    # --------------------------------------------------------- search operators
    def rewrite_search(self, search: str) -> Tuple[str, List[Dict[str, str]], Optional[str]]:
        """Rewrite AFTER:/BEFORE: operators that carry an explicit instant (Z or an offset) into
        server-local wall-clock time, 'AFTER:2026-11-24T14:15:00', which is how the server parses
        them. A date or date-time without a zone is already server-local and is left alone.
        Returns (search, rewrites, error); error is set when a rewrite is needed and the zone is
        unknown."""
        if not isinstance(search, str) or ":" not in search:
            return search, [], None
        rewrites: List[Dict[str, str]] = []
        problem: List[str] = []

        def repl(m: "re.Match[str]") -> str:
            op, text = m.group(1).upper(), m.group(4)
            try:
                inst = _dt.datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00").replace(" ", "T"))
            except ValueError:
                problem.append(f"{op}:{text} is not a valid ISO 8601 date-time")
                return m.group(0)
            wall = self.utc_to_wall(inst)
            if wall is None:
                problem.append(op)
                return m.group(0)
            new = f"{op}:{wall.replace(microsecond=0).isoformat(timespec='seconds')}"
            rewrites.append({"from": m.group(0), "to": new})
            return new

        out = _SEARCH_DATE_RE.sub(repl, search)
        if problem:
            bad = [p for p in problem if " " in p]
            if bad:
                return search, [], "; ".join(bad)
            return search, [], (
                "AFTER:/BEFORE: take server-local time, and the server time zone is unknown, so an instant "
                "with Z or an offset cannot be converted. Set SNAPSTREAM_SERVER_TZ (for example "
                "America/Chicago or -06:00), make any read that returns dates first, or write the "
                "operator in server-local time without a zone (AFTER:2026-11-24T14:15:00)."
            )
        return out, rewrites, None
