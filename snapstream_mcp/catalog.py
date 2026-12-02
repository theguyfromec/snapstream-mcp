"""The method catalog: every SnapStream API method with its parameters and access class, plus a
trimmed copy of the OpenAPI component schemas.

Access classes:
  read     safe to call through ss_call_read and the curated tools
  write    changes state; only reachable through ss_stage_write -> ss_commit_write
  blocked  never callable (returns secrets, handles credentials, or is internal plumbing)

Anything unknown or malformed is treated as write (fail closed). Unknown methods are refused.

Services keep their display names (Configuration, LocalConfiguration, NotifierManager, ...) and
carry url_path, the gateway path segment (Config, LocalConfig, Notifier). Either name is accepted
wherever a service is passed in.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .formatting import EMPTY_GUID, TICKS_PER_SECOND, is_guid, seconds_to_clock, to_wcf_date

DATA_FILE = Path(__file__).resolve().parent / "data" / "api_catalog.json"
VALID_ACCESS = ("read", "write", "blocked")
VALID_AUTH_TICKET = ("omit", "empty_object")
TYPE_HINT_KEY = "__type"
MAX_NESTED_DEPTH = 4

# ClipPropertiesType values that act on an existing clip (no source positions needed) and the
# single-frame screenshot type.
EXISTING_CLIP_TYPES = (3, 8, 10)
CREATE_IMAGE_TYPE = 12
EXISTING_CLIP_METHODS = ("CreateGifFromExistingClip", "DesignExistingClip", "UpdateDesign", "BatchShareClip")

# Read methods that fault when their sort list is null or empty, with the column enum the spec names
# for them (None when the spec names none). Observed live on demo: the bookmark lists fault with
# "Requested value 'ActualStartTime' was not found" and Scheduler/GetAsRunEntries with "Paged queries
# require at least 1 sort". When the catalog defines the column enum, a default sort is sent;
# otherwise the call is refused locally with an explanation (see Catalog.default_sort).
SORT_REQUIRED: Dict[Tuple[str, str], Tuple[str, Optional[str], str]] = {
    ("Library", "GetMyBookmarks"): ("sorts", "BookmarkColumn", "Requested value 'ActualStartTime' was not found"),
    ("Library", "GetAllBookmarks"): ("sorts", "BookmarkColumn", "Requested value 'ActualStartTime' was not found"),
    ("Library", "GetBookmarks"): ("sorts", "BookmarkColumn", "Requested value 'ActualStartTime' was not found"),
    ("Scheduler", "GetAsRunEntries"): ("sorts", None, "Paged queries require at least 1 sort"),
}
SORT_ALTERNATIVES = {
    ("Library", "GetMyBookmarks"): "ss_list_clips_and_bookmarks(parentId) lists one recording's clips and bookmarks without a sort.",
    ("Library", "GetAllBookmarks"): "ss_list_clips_and_bookmarks(parentId) lists one recording's clips and bookmarks without a sort.",
    ("Library", "GetBookmarks"): "ss_list_clips_and_bookmarks(parentId) lists one recording's clips and bookmarks without a sort.",
    ("Scheduler", "GetAsRunEntries"): "Scheduler/GetAllAsRunEntries (filters and sorts, not paged) answered without a sort in the live sweep.",
}
# Preferred default sort columns, in order, when a column enum is defined. ActualStartTime is the
# value the bookmark lists fail on, so it is never picked.
DEFAULT_SORT_COLUMNS = ("CreatedDate", "Created", "Start", "StartTime", "Title", "Name", "Id")
NEVER_DEFAULT_SORT = ("ActualStartTime",)

# List method -> (count method, {count param: list param}) for include_total. The count gets every
# list parameter of the same name (or the mapped name); list parameters it does not take are
# reported in total_note when the caller set them.
PAIRED_COUNTS: Dict[Tuple[str, str], Tuple[str, Dict[str, str]]] = {
    ("Library", "GetMediaItems"): ("GetMediaItemCount", {}),
    ("Library", "GetMediaItemsFiltered"): ("GetMediaItemFilteredCount", {}),
    ("Library", "GetMediaItemsColumnFiltered"): ("GetMediaItemColumnFilteredCount", {"filters": "filterArrays"}),
    ("Library", "GetMediaItemsByTag"): ("GetMediaItemsByTagCount", {}),
    ("Library", "GetMyBookmarks"): ("GetMyBookmarksCount", {}),
    ("Library", "GetAllBookmarks"): ("GetAllBookmarksCount", {}),
    ("Library", "GetBookmarks"): ("GetBookmarksCountForParent", {}),
    ("Library", "GetPlayLists"): ("GetPlayListsCount", {}),
    ("Scheduler", "GetChannels"): ("GetChannelCount", {}),
    ("Scheduler", "GetAirings"): ("GetAiringCount", {}),
    ("Scheduler", "GetEpisodes"): ("GetEpisodeCount", {}),
    ("Scheduler", "GetMovies"): ("GetMovieCount", {}),
    ("Scheduler", "GetSeries"): ("GetSeriesCount", {}),
    ("Scheduler", "GetLineups"): ("GetLineupCount", {}),
    ("Scheduler", "GetCurrentAndUpcomingRecordings"): ("GetCurrentAndUpcomingRecordingCount", {}),
    ("Scheduler", "GetCurrentRecordings"): ("GetCurrentRecordingCount", {}),
    ("Scheduler", "GetUpcomingRecordings"): ("GetUpcomingRecordingCount", {}),
    ("Scheduler", "GetRecentRecordings"): ("GetRecentRecordingCount", {}),
    ("Scheduler", "GetRecordingJobs"): ("GetRecordingJobCount", {}),
    ("Scheduler", "GetAsRunEntries"): ("GetAsRunEntryCount", {}),
    ("Scheduler", "GetLiveFeedEventItems"): ("GetLiveFeedEventItemCount", {}),
    ("Search", "SearchAirings"): ("SearchAiringsCount", {}),
    ("Search", "SearchRecordings"): ("SearchRecordingsCount", {}),
    ("TaskManager", "GetTaskLists"): ("GetTaskListCount", {}),
    ("TaskManager", "GetMyTaskLists"): ("GetMyTaskListCount", {}),
    ("TaskManager", "GetCompletedTaskLists"): ("GetCompletedTaskListCount", {}),
    ("TaskManager", "GetPendingTaskLists"): ("GetPendingTaskListCount", {}),
    ("TaskManager", "GetMyCompletedTaskLists"): ("GetMyCompletedTaskListCount", {}),
    ("TaskManager", "GetMyPendingTaskLists"): ("GetMyPendingTaskListCount", {}),
    ("TaskManager", "GetTasks"): ("GetTaskCount", {}),
}
# Guid parameters that name the one object a call acts on. The empty GUID is refused for them
# (it never names a real object, and some methods silently do nothing or act on nothing with it),
# unless the catalog lists the parameter in the method's empty_guid_ok (the spec says Guid.Empty or
# NULL is meaningful there, or access_overrides.json says so).
REQUIRED_ID_PARAMS = frozenset((
    "id", "itemId", "listId", "taskListId", "mediaItem", "mediaItemId", "parentId", "parentItemId",
    "channelId", "airingId", "seriesId", "movieId", "jobId", "recordingJobId", "recordingId", "bookmarkId",
    "playListId", "playlistId", "playListItemId", "taskId", "TaskId", "taskRuleId", "channelGroupId",
    "lineupId", "blastId", "profileId", "variantId", "tunerId", "inputId", "driveId", "selectionId", "eventId",
))
# Return types that are not a single object, so a null result is not "not found".
_SCALAR_RETURNS = frozenset((
    "", "void", "bool", "int", "long", "uint", "short", "byte", "double", "string", "String", "Guid",
    "DateTime", "TimeSpan", "object",
))
# List parameters that never change the total (paging, ordering and display only).
COUNT_NEUTRAL_PARAMS = ("index", "count", "sorts", "sort", "highlightStart", "highlightEnd")
_NAME_FOLD = str.maketrans("", "", " _-")


@dataclass(frozen=True)
class MethodInfo:
    service: str
    name: str
    summary: str
    params: Tuple[Tuple[str, str], ...]
    perms: Tuple[str, ...]
    features: Tuple[str, ...]
    returns: str
    access: str
    access_reason: str
    note: str = ""
    auth_ticket: str = "omit"
    url_path: str = ""
    read_only: Optional[bool] = None
    valid_ticket_only: bool = False
    details: str = ""
    ui_name: str = ""
    not_in_spec: bool = False
    cost: str = ""
    publish: str = ""
    no_permission_check: bool = False
    caveat: str = ""
    empty_guid_ok: Tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.service}/{self.name}"

    @property
    def path(self) -> str:
        """The gateway path segment the client posts to."""
        return self.url_path or self.service

    @property
    def param_names(self) -> List[str]:
        return [p[0] for p in self.params]

    @property
    def param_types(self) -> Dict[str, str]:
        return dict(self.params)

    @property
    def paged(self) -> bool:
        names = self.param_names
        return "index" in names and "count" in names

    def brief(self) -> Dict[str, Any]:
        out = {
            "service": self.service,
            "method": self.name,
            "access": self.access,
            "summary": self.summary,
            "params": [f"{n}: {t}" for n, t in self.params],
            "returns": self.returns,
        }
        if self.ui_name:
            out["ui_name"] = self.ui_name
        flags = self.flags()
        if flags:
            out["flags"] = flags
        return out

    def flags(self) -> List[str]:
        """Guard flags for writes: cost (paid rendering), publish (leaves SnapStream),
        no_permission_check (the server checks no permission), caveat (a known pitfall)."""
        return [n for n, on in (
            ("cost", bool(self.cost)), ("publish", bool(self.publish)),
            ("no_permission_check", self.no_permission_check), ("caveat", bool(self.caveat)),
        ) if on]

    def guard_lines(self) -> List[str]:
        """Banner lines for a stage preview, most important first."""
        lines: List[str] = []
        if self.cost:
            lines.append(f"!! COST: {self.cost} (needs acknowledge_cost=true)")
        if self.publish:
            lines.append(f"!! PUBLIC: {self.publish} (needs acknowledge_public=true)")
        if self.no_permission_check:
            lines.append(
                "!! NO SERVER PERMISSION CHECK: SnapStream checks no permission for this method, so this "
                "approval is the only control."
            )
        if self.caveat:
            lines.append(f"Caveat: {self.caveat}")
        return lines

    def full(self) -> Dict[str, Any]:
        out = {
            "service": self.service,
            "url_path": self.path,
            "method": self.name,
            "summary": self.summary,
            "access": self.access,
            "access_reason": self.access_reason,
            "params": [{"name": n, "type": t} for n, t in self.params],
            "auth_ticket": (
                'sent as "authTicket": {} (permission depends on the input; the gateway needs the stub on '
                "older builds; SNAPSTREAM_MCP_EMPTY_AUTH_TICKET=off disables it). Any caller value is removed."
                if self.auth_ticket == "empty_object"
                else "omitted (the gateway resolves the session from the client_id). Any caller value is removed."
            ),
            "permissions": list(self.perms),
            "features": list(self.features),
            "returns": self.returns,
            "paged": self.paged,
            "example_params": example_params(self),
            "how_to_call": {
                "read": "ss_call_read(service, method, params)",
                "write": "ss_stage_write(service, method, params, reason), then ss_commit_write(token) after the user approves",
                "blocked": "Not callable through this server.",
            }[self.access],
        }
        if self.read_only is not None:
            out["spec_read_only"] = self.read_only
        if self.valid_ticket_only:
            out["valid_ticket_only"] = True
            out["valid_ticket_note"] = (
                "Guarded by ValidTicket alone: known gateway limitation on builds without the SCRUM-7181 fix, "
                "so the call can fail over the gateway."
            )
        if self.note:
            out["note"] = self.note
        if self.details:
            out["details"] = self.details
        if self.ui_name:
            out["ui_name"] = self.ui_name
        if self.not_in_spec:
            out["not_in_spec"] = True
        if self.cost:
            out["cost"] = self.cost + " ss_stage_write needs acknowledge_cost=true."
        if self.publish:
            out["publish"] = self.publish + " ss_stage_write needs acknowledge_public=true."
        if self.no_permission_check:
            out["no_permission_check"] = "SnapStream checks no permission for this method; the stage and commit approval is the only control."
        if self.caveat:
            out["caveat"] = self.caveat
        required_ids = [n for n, t in self.params if t == "Guid" and n in REQUIRED_ID_PARAMS and n not in self.empty_guid_ok]
        if required_ids:
            out["empty_guid_refused"] = required_ids
        sort = SORT_REQUIRED.get((self.service, self.name))
        if sort:
            out["sort_required"] = (
                f"Faults when {sort[0]} is null or empty (\"{sort[2]}\"). Pass {sort[0]}="
                '[{"Column": <column value>, "Order": "Ascending" or "Descending"}]'
                + (f"; the spec names the column enum {sort[1]} but does not define its values." if sort[1]
                   else "; the spec names no column enum for it.")
            )
        pair = PAIRED_COUNTS.get((self.service, self.name))
        if pair:
            out["count_method"] = f"{self.service}/{pair[0]} (include_total=true on ss_call_read calls it)"
        return out


_EXAMPLES = {
    "int": 0,
    "long": 0,
    "uint": 0,
    "bool": False,
    "string": "",
    "Guid": "00000000-0000-0000-0000-000000000000",
    "DateTime": "2026-01-01T00:00:00Z",
    "Guid[]": [],
    "string[]": [],
    "ColumnFilter[]": None,
    "ColumnSort[]": None,
}


def example_params(info: MethodInfo) -> Dict[str, Any]:
    ex: Dict[str, Any] = {}
    for n, t in info.params:
        if n == "count":
            ex[n] = 25
        elif t in _EXAMPLES:
            ex[n] = _EXAMPLES[t]
        else:
            ex[n] = f"<{t}>"
    return ex


def _bare(typ: str) -> Tuple[str, int]:
    """'TimeCodedTag[]' -> ('TimeCodedTag', 1)."""
    n = 0
    while typ.endswith("[]"):
        typ = typ[:-2]
        n += 1
    return typ, n


class Catalog:
    def __init__(self, data: Dict[str, Any]) -> None:
        self.raw = data
        self.services: List[Dict[str, Any]] = list(data.get("services", []))
        self.schemas: Dict[str, Dict[str, Any]] = dict(data.get("schemas") or {})
        self.tick_fields = frozenset(data.get("tick_fields") or ())
        # service alias (display name or url_path, lower case) -> display name
        self._svc_alias: Dict[str, str] = {}
        self._svc_path: Dict[str, str] = {}
        for s in self.services:
            name = s.get("service", "")
            path = s.get("url_path") or name
            self._svc_path[name] = path
            self._svc_alias[name.lower()] = name
            self._svc_alias[path.lower()] = name
        self._methods: Dict[Tuple[str, str], MethodInfo] = {}
        self._lower: Dict[Tuple[str, str], Tuple[str, str]] = {}
        for m in data.get("methods", []):
            access = m.get("access")
            if access not in VALID_ACCESS:
                access = "write"  # fail closed on a missing or unknown value
            auth = m.get("auth_ticket")
            if auth not in VALID_AUTH_TICKET:
                auth = "omit"
            svc = m["service"]
            self._svc_alias.setdefault(svc.lower(), svc)
            info = MethodInfo(
                service=svc,
                name=m["name"],
                summary=m.get("summary", ""),
                params=tuple((p["name"], p["type"]) for p in m.get("params", [])),
                perms=tuple(m.get("perms", [])),
                features=tuple(m.get("features", [])),
                returns=m.get("returns", ""),
                access=access,
                access_reason=m.get("access_reason", ""),
                note=m.get("note", ""),
                auth_ticket=auth,
                url_path=self._svc_path.get(svc, svc),
                read_only=m.get("read_only"),
                valid_ticket_only=bool(m.get("valid_ticket_only", False)),
                details=m.get("details", ""),
                ui_name=m.get("ui_name", ""),
                not_in_spec=bool(m.get("not_in_spec", False)),
                cost=m.get("cost", ""),
                publish=m.get("publish", ""),
                no_permission_check=bool(m.get("no_permission_check", False)),
                caveat=m.get("caveat", ""),
                empty_guid_ok=tuple(m.get("empty_guid_ok") or ()),
            )
            key = (info.service, info.name)
            self._methods[key] = info
            self._lower[(info.service.lower(), info.name.lower())] = key

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Catalog":
        p = Path(path) if path else DATA_FILE
        return cls(json.loads(p.read_text(encoding="utf-8")))

    def __len__(self) -> int:
        return len(self._methods)

    def all(self) -> List[MethodInfo]:
        return list(self._methods.values())

    # ------------------------------------------------------------- services
    def resolve_service(self, service: str) -> Optional[str]:
        """Display name for a display name or url_path (case-insensitive); None when unknown."""
        return self._svc_alias.get((service or "").strip().lower())

    def url_path(self, service: str) -> str:
        name = self.resolve_service(service) or service
        return self._svc_path.get(name, name)

    def get(self, service: str, method: str) -> Optional[MethodInfo]:
        svc = self.resolve_service(service) or service
        info = self._methods.get((svc, method))
        if info is None:
            key = self._lower.get(((svc or "").lower(), (method or "").lower()))
            info = self._methods.get(key) if key else None
        return info

    def access_of(self, service: str, method: str) -> Optional[str]:
        info = self.get(service, method)
        return info.access if info else None

    def counts(self) -> Dict[str, Any]:
        by_access = {a: 0 for a in VALID_ACCESS}
        by_service: Dict[str, Dict[str, int]] = {}
        for m in self._methods.values():
            by_access[m.access] += 1
            svc = by_service.setdefault(m.service, {a: 0 for a in VALID_ACCESS})
            svc[m.access] += 1
        return {"methods": len(self._methods), "services": len(by_service), **by_access, "by_service": by_service}

    def search(self, query: str = "", service: str = "", access: str = "", limit: int = 50) -> List[MethodInfo]:
        words = [w.lower() for w in (query or "").split() if w]
        svc = (self.resolve_service(service) or service or "").lower()
        acc = (access or "").lower()
        out: List[MethodInfo] = []
        for m in self._methods.values():
            if svc and m.service.lower() != svc:
                continue
            if acc and m.access != acc:
                continue
            if words:
                hay = " ".join(
                    [m.service, m.path, m.name, m.summary, m.returns, m.ui_name, " ".join(f"{n} {t}" for n, t in m.params)]
                ).lower()
                if not all(w in hay for w in words):
                    continue
            out.append(m)
        out.sort(key=lambda m: (m.service, m.name))
        return out[: max(1, limit)]

    def suggest(self, service: str, method: str, limit: int = 5) -> List[str]:
        """Close method names, for an unknown-method error."""
        needle = (method or "").lower()
        hits = [m.key for m in self._methods.values() if needle and (needle in m.name.lower() or m.name.lower() in needle)]
        if not hits and service:
            svc = (self.resolve_service(service) or service).lower()
            hits = [m.key for m in self._methods.values() if m.service.lower() == svc][:limit]
        return sorted(hits)[:limit]

    # -------------------------------------------------------------- schemas
    def schema(self, name: str) -> Optional[Dict[str, Any]]:
        return self.schemas.get(name)

    def ancestors(self, name: str) -> List[str]:
        chain: List[str] = []
        cur = name
        while cur and cur in self.schemas and cur not in chain:
            chain.append(cur)
            cur = self.schemas[cur].get("base", "")
        return chain

    def fields(self, name: str) -> Dict[str, Dict[str, Any]]:
        """Every property of an object schema, inherited ones included (base first)."""
        out: Dict[str, Dict[str, Any]] = {}
        for n in reversed(self.ancestors(name)):
            out.update(self.schemas[n].get("properties") or {})
        return out

    def subtypes(self, name: str) -> List[str]:
        return sorted(
            n for n, s in self.schemas.items()
            if n != name and s.get("type_hint") and name in self.ancestors(n)
        )

    def enum_values(self, typ: str) -> Optional[Dict[str, int]]:
        s = self.schemas.get(_bare(typ)[0])
        if s and s.get("kind") in ("enum", "flags"):
            return dict(s.get("values") or {})
        return None

    def describe_type(self, typ: str) -> Optional[Dict[str, Any]]:
        """A complex or enum type resolved one level: its fields with type, description and, for
        enum-typed fields, the name -> value map. None for scalars and unknown names."""
        base, depth = _bare(typ)
        s = self.schemas.get(base)
        if not s:
            return None
        out: Dict[str, Any] = {"type": typ}
        if depth:
            out["list_of"] = base
        if s.get("description"):
            out["description"] = s["description"]
        kind = s.get("kind")
        if kind in ("enum", "flags"):
            out["kind"] = kind
            out["values"] = dict(s.get("values") or {})
            out["note"] = (
                "Bit flags: send member names as a list or 'A|B' (OR-ed), or the integer sum."
                if kind == "flags"
                else "Send the member name (case-insensitive) or its integer."
            )
            return out
        if kind != "object":
            return out if kind else None
        out["kind"] = "object"
        if s.get("required"):
            out["required"] = list(s["required"])
        if s.get("type_hint"):
            out["type_hint"] = s["type_hint"]
        fields: Dict[str, Any] = {}
        for fname, f in self.fields(base).items():
            entry = {k: v for k, v in f.items() if k in ("type", "description", "status")}
            ev = self.enum_values(f.get("type", ""))
            if ev is not None:
                entry["values"] = ev
            fields[fname] = entry
        out["fields"] = fields
        subs = self.subtypes(base)
        if subs:
            out["subtypes"] = subs[:40]
            out["subtype_note"] = (
                'To send a subtype, put "__type": "<Subtype>:#SnapStream.Services" first in the object.'
            )
        out["field_names_are_case_sensitive"] = True
        return out

    # ------------------------------------------------------------ enums
    def enum_kind(self, typ: str) -> Optional[str]:
        """'enum' or 'flags' for an enum type (arrays included), else None."""
        s = self.schemas.get(_bare(typ)[0])
        kind = s.get("kind") if s else None
        return kind if kind in ("enum", "flags") else None

    def translate_enum(self, typ: str, value: Any, path: str) -> Any:
        """One enum value -> its integer. Accepts the member name (case-insensitive; spaces,
        underscores and hyphens ignored), a digit string or an integer. Flag enums also take a list
        of names/integers or "A|B" (also "A,B" or "A+B"), OR-ed together. Unknown names and integers
        outside the enum are refused with the valid names. None passes through."""
        if value is None:
            return None
        base = _bare(typ)[0]
        flags = self.enum_kind(base) == "flags"
        values = self.enum_values(base) or {}
        folded = {n.translate(_NAME_FOLD).lower(): v for n, v in values.items()}
        valid = ", ".join(f"{n} ({v})" for n, v in values.items())
        allowed_bits = 0
        for v in values.values():
            allowed_bits |= v

        def bad(what: str) -> ValueError:
            return ValueError(
                f"{path}: {what} is not a {base} value; use one of {valid}"
                + (", a list of them, or 'A|B' (OR-ed)" if flags else "")
            )

        def one(part: Any) -> int:
            if isinstance(part, bool):
                raise bad(repr(part))
            if isinstance(part, float) and part.is_integer():
                part = int(part)
            if isinstance(part, int):
                n = part
            elif isinstance(part, str):
                key = part.strip()
                if key.lstrip("-").isdigit():
                    n = int(key)
                else:
                    hit = folded.get(key.translate(_NAME_FOLD).lower())
                    if hit is None:
                        raise bad(repr(part))
                    return hit
            else:
                raise bad(type(part).__name__)
            if flags:
                if n < 0 or n & ~allowed_bits:
                    raise bad(str(n))
            elif n not in values.values():
                raise bad(str(n))
            return n

        if flags:
            if isinstance(value, (list, tuple)):
                parts: List[Any] = list(value)
            elif isinstance(value, str) and re.search(r"[|,+]", value):
                parts = [x for x in re.split(r"[|,+]", value) if x.strip()]
            else:
                parts = [value]
            if not parts:
                raise bad("an empty list")
            total = 0
            for part in parts:
                total |= one(part)
            return total
        if isinstance(value, (list, tuple, dict)):
            raise bad(type(value).__name__)
        return one(value)

    def translate_value(self, typ: str, value: Any, path: str, depth: int = 0) -> Any:
        """Convert enum names to integers and ISO 8601 date-times to '/Date(ms)/' anywhere in a value
        of type typ: the value itself, and every enum- or DateTime-typed field of a complex value (nested objects and arrays, with
        __type selecting a subtype). Keys the schema does not know are left alone (ss_stage_write
        reports them). Returns a new value; raises ValueError on an unknown enum name."""
        if value is None or depth > MAX_NESTED_DEPTH + 2:
            return value
        base, lists = _bare(typ)
        if lists:
            if not isinstance(value, list):
                return value
            elem = base + "[]" * (lists - 1)
            return [self.translate_value(elem, v, f"{path}[{i}]", depth + 1) for i, v in enumerate(value)]
        if self.enum_kind(base):
            return self.translate_enum(base, value, path)
        if base == "DateTime":  # WCF rejects the whole body (HTTP 400) on an ISO string anywhere in it
            try:
                return to_wcf_date(value)
            except ValueError as exc:
                raise ValueError(f"'{path}' must be an ISO 8601 date-time ({exc})") from None
        s = self.schemas.get(base)
        if not s or s.get("kind") != "object" or not isinstance(value, dict):
            return value
        target = base
        hint = value.get(TYPE_HINT_KEY)
        if hint is not None:
            sub = str(hint).split(":", 1)[0]
            if sub in self.schemas and base in self.ancestors(sub):
                target = sub
        fields = self.fields(target)
        out: Dict[str, Any] = {}
        for k, v in value.items():
            f = fields.get(k) if k != TYPE_HINT_KEY else None
            out[k] = self.translate_value(f.get("type", ""), v, f"{path}.{k}", depth + 1) if f else v
        return out

    # ------------------------------------------------------------- sorts
    def default_sort(self, info: "MethodInfo") -> Tuple[Optional[str], Any, Optional[str]]:
        """For a method that faults without a sort: (param name, default sort list, None) when the
        catalog defines its column enum, (param name, None, explanation) when it does not, and
        (None, None, None) for every other method."""
        entry = SORT_REQUIRED.get((info.service, info.name))
        if not entry:
            return None, None, None
        param, enum, fault = entry
        values = self.enum_values(enum) if enum else None
        if values:
            usable = {n: v for n, v in values.items() if n not in NEVER_DEFAULT_SORT}
            pick = next((n for n in DEFAULT_SORT_COLUMNS if n in usable), None) or next(iter(usable), None)
            if pick is not None:
                return param, [{"Column": usable[pick], "Order": 1}], None
        why = (
            f"{info.key} needs a sort: with {param} null or empty the server faults with \"{fault}\". "
            + (
                f"The spec names the column enum {enum} but does not define its names or values, "
                if enum
                else "The spec does not name a column enum for it, "
            )
            + "so no default can be sent. Pass "
            + f'{param}=[{{"Column": <column value>, "Order": "Descending"}}] with a column you have confirmed '
            "(Order takes Ascending, Descending, 0 or 1; Column is sent exactly as given)."
        )
        alt = SORT_ALTERNATIVES.get((info.service, info.name))
        if alt:
            why += " Alternative: " + alt
        return param, None, why

    # ----------------------------------------------------------- validation
    def validate_nested(self, typ: str, value: Any, path: str, depth: int = 0) -> List[str]:
        """Check the keys of a complex value against its schema. Returns problems (empty when
        fine): unknown keys, and case-only mismatches with a 'did you mean'. __type is allowed and
        selects the subtype whose fields are then allowed. Nothing is auto-corrected."""
        if value is None or depth > MAX_NESTED_DEPTH:
            return []
        base, lists = _bare(typ)
        if lists:
            if not isinstance(value, list):
                return []
            problems: List[str] = []
            elem = base + "[]" * (lists - 1)
            for i, v in enumerate(value):
                problems += self.validate_nested(elem, v, f"{path}[{i}]", depth + 1)
            return problems
        s = self.schemas.get(base)
        if not s or s.get("kind") != "object" or not isinstance(value, dict):
            return []
        target = base
        problems = []
        hint = value.get(TYPE_HINT_KEY)
        if hint is not None:
            sub = str(hint).split(":", 1)[0]
            if sub in self.schemas and base in self.ancestors(sub):
                target = sub
            elif sub != base:
                problems.append(f"{path}.__type {hint!r} is not {base} or one of its subtypes")
        allowed = self.fields(target)
        lower = {k.lower(): k for k in allowed}
        unknown: List[str] = []
        for k, v in value.items():
            if k == TYPE_HINT_KEY:
                continue
            if k in allowed:
                problems += self.validate_nested(allowed[k].get("type", ""), v, f"{path}.{k}", depth + 1)
            elif str(k).lower() in lower:
                problems.append(
                    f"{path}.{k} has the wrong case: did you mean {lower[str(k).lower()]}? "
                    "Field names are case-sensitive and the server silently drops a mismatched key."
                )
            else:
                unknown.append(str(k))
        if unknown:
            problems.append(
                f"{path} has unknown field(s) {', '.join(unknown)} for type {target}; "
                f"see ss_api_describe for the fields"
            )
        return problems


# ------------------------------------------------------------------ coercion
def _coerce_one(name: str, typ: str, value: Any) -> Any:
    if value is None:
        return None
    if typ in ("int", "long", "uint", "short", "byte"):
        if isinstance(value, bool):
            raise ValueError(f"parameter '{name}' must be an integer")
        try:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"parameter '{name}' must be an integer") from None
    if typ == "double":
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"parameter '{name}' must be a number") from None
    if typ == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ValueError(f"parameter '{name}' must be true or false")
    if typ == "Guid":
        if not is_guid(value):
            raise ValueError(f"parameter '{name}' must be a GUID like 3fa85f64-5717-4562-b3fc-2c963f66afa6")
        return value.lower()
    if typ == "Guid[]":
        if not isinstance(value, list) or not all(is_guid(v) for v in value):
            raise ValueError(f"parameter '{name}' must be a list of GUID strings")
        return [v.lower() for v in value]
    if typ == "DateTime":
        try:
            return to_wcf_date(value)
        except ValueError as exc:
            raise ValueError(f"parameter '{name}' must be an ISO 8601 date-time ({exc})") from None
    if typ in ("string", "String"):
        if isinstance(value, (dict, list)):
            raise ValueError(f"parameter '{name}' must be a string")
        return str(value)
    return value  # complex types pass through; ss_stage_write checks their keys (validate_nested)


def coerce_params(
    info: MethodInfo, params: Optional[Dict[str, Any]], catalog: Optional["Catalog"] = None
) -> Tuple[Dict[str, Any], List[str]]:
    """Validate params against the catalog. Returns (body, notes). Raises ValueError on bad input.

    * authTicket keys are dropped (the client adds the {} stub itself where a method needs it).
    * Unknown parameter names are rejected with the list of valid names (and a 'did you mean'
      for a case-only mismatch).
    * int, bool, Guid, Guid[] and string values are checked; DateTime accepts ISO 8601 and is
      converted to '/Date(ms)/'.
    * With a catalog, enum names are converted to integers, both for enum-typed parameters and for
      enum-typed fields inside complex parameters (ColumnSort.Order, ColumnFilter.Operator,
      ClipProperties.Orientation and so on). Flag enums take a list or 'A|B', OR-ed. An unknown
      name raises ValueError listing the valid ones. DateTime fields inside complex parameters are
      converted to '/Date(ms)/' too. Other complex values pass through unchanged.
    """
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object keyed by parameter name")
    notes: List[str] = []
    types = info.param_types
    lower = {n.lower(): n for n in types}
    body: Dict[str, Any] = {}
    unknown = []
    for k, v in params.items():
        if str(k).lower() == "authticket":
            notes.append("Caller authTicket removed: the gateway resolves the session.")
            continue
        if k not in types:
            hint = lower.get(str(k).lower())
            unknown.append(f"{k} (did you mean {hint}?)" if hint else str(k))
            continue
        if catalog is not None and v is not None and (catalog.enum_kind(types[k]) or catalog.schema(_bare(types[k])[0])):
            body[k] = catalog.translate_value(types[k], v, k)
        else:
            body[k] = _coerce_one(k, types[k], v)
    if unknown:
        valid = ", ".join(info.param_names) or "(none)"
        raise ValueError(f"unknown parameter(s) for {info.key}: {', '.join(unknown)}. Valid parameters: {valid}")
    def _id_hint(k: str) -> str:
        return " (from a search result, its ItemId, not its Id)." if k in ("itemId", "mediaItem", "mediaItemId") else "."

    for k, t in info.params:
        if t != "Guid" or k not in REQUIRED_ID_PARAMS or k in info.empty_guid_ok:
            continue
        v = body.get(k)
        if v == EMPTY_GUID:
            raise ValueError(f"parameter '{k}' is the empty GUID, which names no object. Pass the real id" + _id_hint(k))
        # A write with the id omitted or null is bound by WCF to Guid.Empty, so it is refused the same way.
        if v is None and info.access != "read":
            state = "null" if k in body else "missing"
            raise ValueError(
                f"parameter '{k}' is {state}; the server would treat it as the empty GUID, which names no object. "
                "Pass the real id" + _id_hint(k)
            )
    return body, notes


def single_item_param(info: MethodInfo) -> Optional[str]:
    """The id parameter of a single-item Get* lookup (a Get method that returns one object and takes
    a required id), else None. A null result from such a call means not found or no access."""
    if not info.name.startswith("Get") or info.returns.endswith("[]") or info.returns in _SCALAR_RETURNS:
        return None
    if info.returns.startswith(("Dictionary", "List<", "IEnumerable", "KeyValuePair")):
        return None
    return next((n for n, t in info.params if t == "Guid" and n in REQUIRED_ID_PARAMS), None)


def missing_note(info: MethodInfo, body: Dict[str, Any]) -> Optional[str]:
    missing = [n for n in info.param_names if n not in body]
    return ("not supplied (server default applies): " + ", ".join(missing)) if missing else None


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check_clip_positions(method: str, props: Dict[str, Any]) -> Tuple[Optional[str], List[str]]:
    """Validate the 100 ns tick positions of a ClipProperties payload.

    Returns (error, preview_lines). Clips need integer StartPosition < EndPosition and a span of at
    least 1 s. A single-frame screenshot (ClipPropertiesType 12) needs Start <= End. Methods and
    types that act on an existing clip may leave both positions out."""
    t = props.get("ClipPropertiesType")
    has = "StartPosition" in props or "EndPosition" in props
    if not has and (t in EXISTING_CLIP_TYPES or method in EXISTING_CLIP_METHODS):
        return None, []
    s, e = props.get("StartPosition"), props.get("EndPosition")
    hint = "positions are 100 ns ticks (seconds x 10,000,000); did you send milliseconds?"
    if not (_is_int(s) and _is_int(e)):
        return f"ClipProperties.StartPosition and EndPosition must both be integers; {hint}", []
    if s < 0:
        return f"ClipProperties.StartPosition must not be negative; {hint}", []
    if t == CREATE_IMAGE_TYPE:
        if e < s:
            return f"ClipProperties.EndPosition must not be before StartPosition; {hint}", []
    else:
        if e <= s:
            return f"ClipProperties.StartPosition must be less than EndPosition; {hint}", []
        if e - s < TICKS_PER_SECOND:
            return f"ClipProperties span is {(e - s) / TICKS_PER_SECOND:.4f} s, under the 1 s minimum; {hint}", []
    lines = [
        f"Clip in:     {seconds_to_clock(s / TICKS_PER_SECOND, fraction=True)}  (StartPosition {s} ticks)",
        f"Clip out:    {seconds_to_clock(e / TICKS_PER_SECOND, fraction=True)}  (EndPosition {e} ticks)",
        f"Clip length: {seconds_to_clock((e - s) / TICKS_PER_SECOND, fraction=True)}",
    ]
    return None, lines
