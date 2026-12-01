"""Write profiles: which write methods this server instance may stage at all.

Every call runs as the one SnapStream user mapped to the API client ID, and the gateway passes
writes on an api/read token, so this is the only scope control there is. The profile is fixed
for the life of the process (set in the MCP server config, not by the agent).

SNAPSTREAM_MCP_WRITE_PROFILE takes one profile or a comma-separated list (the union is allowed):

  none         read-only: the write tools are not registered at all
  clipping     standard and Create for Social clips, screenshots and GIFs from existing clips,
               bookmarks, media item saves through Library/SaveMediaItem (meant for tags, but the
               method overwrites the whole item, so any metadata can change; staging requires the
               full item read back from ss_get_media_item), and canceling a render with
               TaskManager/DeleteTaskList. Which items this server created is NOT tracked, so the
               only delete is an explicitly staged one (DeleteBookmark, DeleteTaskList); deleting
               media items (DeleteMediaItem) needs admin.
  scheduling   scheduling recordings and editing, blocking, forcing, extending or deleting
               recording jobs
  topic_watch  local topic watch files only (no SnapStream write methods)
  admin        every method whose access class is write

The default, for a task-force install, is clipping,scheduling,topic_watch. admin restores the
unrestricted write gate.

SNAPSTREAM_MCP_WRITE_ALLOWLIST narrows the profile further: a comma-separated list of
Service/Method entries (display name or gateway path, case-insensitive; Service/* for a whole
service). A method must be in the profile AND on the allowlist. The allowlist never widens.

Anything not understood fails closed: an unknown profile name turns writes off (and ss_status says
why), and an unknown allowlist entry matches nothing.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from .catalog import Catalog, MethodInfo

PROFILE_ENV = "SNAPSTREAM_MCP_WRITE_PROFILE"
ALLOWLIST_ENV = "SNAPSTREAM_MCP_WRITE_ALLOWLIST"
PROFILE_NAMES = ("none", "clipping", "scheduling", "topic_watch", "admin")
DEFAULT_PROFILE = "clipping,scheduling,topic_watch"
# Profiles that cover local files only, never a SnapStream write method.
LOCAL_PROFILES = ("topic_watch",)
# Method lists are printed in ss_status up to this many entries.
MAX_LISTED = 60

# SnapStream write methods per profile ("Service/Method", catalog display names). Each must be a
# write method in the catalog (a test checks it); a method the catalog does not classify as write
# never becomes stageable through a profile.
PROFILE_METHODS: Dict[str, FrozenSet[str]] = {
    "clipping": frozenset((
        "TaskManager/ClipFile",
        "TaskManager/AiClipDesigner",
        "TaskManager/DesignExistingClip",
        "TaskManager/UpdateDesign",
        "TaskManager/CreateScreenshot",
        "TaskManager/CreateGifFromExistingClip",
        "TaskManager/DeleteTaskList",
        "Library/SaveBookmark",
        "Library/DeleteBookmark",
        "Library/SaveMediaItem",
    )),
    "scheduling": frozenset((
        "Scheduler/Record",
        "Scheduler/RecordAiring",
        "Scheduler/RecordManual",
        "Scheduler/RecordManualJob",
        "Scheduler/RecordMovieAiring",
        "Scheduler/RecordMovieWithin30Days",
        "Scheduler/RecordSeriesAll",
        "Scheduler/RecordSeriesFirstRun",
        "Scheduler/RecordSeriesTimeslot",
        "Scheduler/RecordSeriesTimeslotByAiring",
        "Scheduler/RecordTimeBasedGuide",
        "Scheduler/RecordBlockBased247",
        "Scheduler/RecordGuideData247",
        "Scheduler/EditRecordingJob",
        "Scheduler/EditRecordingJobs",
        "Scheduler/DeleteRecordingJob",
        "Scheduler/BlockAiringRecording",
        "Scheduler/BlockManualRecording",
        "Scheduler/ForceAiringRecording",
        "Scheduler/ForceManualRecording",
        "Scheduler/ExtendCurrentRecording",
    )),
    "topic_watch": frozenset(),
}
# The methods ss_stage_clip stages; the tool is registered only when one of them is stageable.
CLIP_TOOL_METHODS = ("TaskManager/ClipFile", "TaskManager/AiClipDesigner")
# The methods ss_stage_recording stages; the tool is registered only when one of them is stageable.
SCHEDULE_TOOL_METHODS = (
    "Scheduler/RecordAiring",
    "Scheduler/RecordMovieAiring",
    "Scheduler/RecordSeriesAll",
    "Scheduler/RecordSeriesFirstRun",
    "Scheduler/RecordSeriesTimeslotByAiring",
)


def _split(spec: str) -> List[str]:
    return [p.strip() for p in re.split(r"[,;+|\s]+", spec or "") if p.strip()]


def parse_profiles(spec: str) -> Tuple[Tuple[str, ...], Optional[str]]:
    """'clipping, scheduling' -> (('clipping', 'scheduling'), None). Empty means the default. An
    unknown name, or none combined with another profile, returns (('none',), error)."""
    raw = (spec or "").strip()
    names = [n.lower().replace("-", "_") for n in _split(raw or DEFAULT_PROFILE)]
    unknown = [n for n in names if n not in PROFILE_NAMES]
    if unknown:
        return ("none",), (
            f"Unknown write profile {', '.join(repr(u) for u in unknown)} in {PROFILE_ENV}; valid profiles are "
            f"{', '.join(PROFILE_NAMES)} (comma-separated to combine). Writes are off until it is fixed."
        )
    if "none" in names and len(set(names)) > 1:
        return ("none",), f"{PROFILE_ENV} combines none with other profiles; writes are off until it is fixed."
    ordered = tuple(n for n in PROFILE_NAMES if n in names)
    return ordered, None


class WritePolicy:
    """The stageable write methods for this process, from the profile(s) and the allowlist."""

    def __init__(self, catalog: Catalog, profile: str = "", allowlist: str = "") -> None:
        self.catalog = catalog
        self.profile_setting = (profile or "").strip()
        self.allowlist_setting = (allowlist or "").strip()
        self.profiles, self.error = parse_profiles(self.profile_setting)
        writes = {m.key for m in catalog.all() if m.access == "write"}
        if "admin" in self.profiles:
            base = set(writes)
        else:
            base = set()
            for p in self.profiles:
                base |= set(PROFILE_METHODS.get(p, ())) & writes
        self.allowlist: Optional[FrozenSet[str]] = None
        self.allowlist_unknown: List[str] = []
        if self.allowlist_setting:
            listed, unknown = self._resolve_allowlist(_split(self.allowlist_setting))
            self.allowlist = frozenset(listed)
            self.allowlist_unknown = unknown
            base &= set(listed)
        self.allowed: FrozenSet[str] = frozenset(base)

    def _resolve_allowlist(self, entries: Iterable[str]) -> Tuple[List[str], List[str]]:
        keys: List[str] = []
        unknown: List[str] = []
        for entry in entries:
            if "/" not in entry:
                unknown.append(entry)
                continue
            svc, method = entry.split("/", 1)
            service = self.catalog.resolve_service(svc)
            if service is None:
                unknown.append(entry)
                continue
            if method.strip() == "*":
                keys += [m.key for m in self.catalog.all() if m.service == service]
                continue
            info = self.catalog.get(service, method.strip())
            if info is None:
                unknown.append(entry)
            else:
                keys.append(info.key)
        return keys, unknown

    # ----------------------------------------------------------------- checks
    @property
    def writes_enabled(self) -> bool:
        """True when at least one SnapStream write method can be staged."""
        return bool(self.allowed)

    def allows(self, info: MethodInfo) -> bool:
        return info.access == "write" and info.key in self.allowed

    def allows_key(self, key: str) -> bool:
        return key in self.allowed

    def allows_local(self, profile: str) -> bool:
        """True when a local-only profile (topic_watch) is active."""
        return profile in LOCAL_PROFILES and profile in self.profiles

    def label(self) -> str:
        return ",".join(self.profiles)

    def refusal_message(self, info: MethodInfo) -> str:
        if self.error:
            return f"{info.key} cannot be staged: {self.error}"
        why = ALLOWLIST_ENV if self._in_profiles(info) else f"the write profile {self.label()}"
        return (
            f"{info.key} is not allowed by {why} on this server. Only the person who runs this server can "
            f"change {PROFILE_ENV} or {ALLOWLIST_ENV}; ss_status lists the stageable methods."
        )

    def _in_profiles(self, info: MethodInfo) -> bool:
        if "admin" in self.profiles:
            return info.access == "write"
        return any(info.key in PROFILE_METHODS.get(p, ()) for p in self.profiles)

    def describe(self) -> Dict[str, Any]:
        """For ss_status: the active profile(s), the allowlist and what can be staged."""
        methods = sorted(self.allowed)
        out: Dict[str, Any] = {
            "profile": self.label(),
            "profile_source": "setting" if self.profile_setting else "default",
            "stageable_methods": len(methods),
            "write_tools_registered": self.writes_enabled,
            "local_profiles": [p for p in self.profiles if p in LOCAL_PROFILES],
        }
        if len(methods) <= MAX_LISTED:
            out["methods"] = methods
        else:
            out["methods_note"] = f"{len(methods)} methods (every write method); ss_api_catalog(access='write') lists them."
        if self.allowlist is not None:
            out["allowlist"] = sorted(self.allowlist) if len(self.allowlist) <= MAX_LISTED else f"{len(self.allowlist)} entries"
        if self.allowlist_unknown:
            out["allowlist_unknown"] = list(self.allowlist_unknown)
        if self.error:
            out["error"] = self.error
        return out
