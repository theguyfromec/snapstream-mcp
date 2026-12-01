"""Area 2, safer writes: write profiles and the allowlist, cost and publish guards, per-method
caveats, empty-GUID ids and not-found lookups. All offline (MockTransport, fake credentials)."""

import importlib.util
import json

import pytest

from snapstream_mcp import server
from snapstream_mcp.catalog import single_item_param
from snapstream_mcp.config import Settings
from snapstream_mcp.formatting import EMPTY_GUID
from snapstream_mcp.writepolicy import (
    CLIP_TOOL_METHODS,
    DEFAULT_PROFILE,
    PROFILE_METHODS,
    WritePolicy,
    parse_profiles,
)

from .conftest import FOLDER_ID, FOLDER_PATH_ID, ITEM_ID, MEDIA_ITEM, ROOT, run, use_policy

GUID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
WRITE_TOOLS = {"ss_stage_write", "ss_stage_clip", "ss_commit_write", "ss_cancel_staged", "ss_pending_writes"}
COST = {"AiClipDesigner", "DesignExistingClip", "UpdateDesign", "TranscribeRecording", "RunTaskRule", "BatchRunTaskRule"}
NO_PERMISSION_CHECK = {"AiClipDesigner", "DesignExistingClip", "UpdateDesign"}
PUBLISHERS = {
    "TweetClip", "TweetClipAsGIF", "TweetExistingGIF", "TweetScreenshot", "ClipAndTweet", "ClipAndFacebookPost",
    "PostClipToFacebook", "StreamToFacebookLive", "StreamToYouTubeLive", "ClipAndUpload", "UploadClip",
    "BatchUploadClipsToYouTube", "ClipAndSlack", "ClipAndSlackGIF", "SlackClip", "SlackClipAsGIF", "SlackExistingGIF",
    "SlackImage", "ClipAndBlueskyPost", "PostExistingClipToBluesky", "PostExistingMoment", "ShareClip", "BatchShareClip",
    "EmailClip", "SendTestAlert", "SendSupportTicket",
    # Indirect: run a rule's or list's actions, or send files outside SnapStream.
    "RunTaskRule", "BatchRunTaskRule", "ResetTaskList", "ExportFile", "FederatedUpload", "FederatedPlaylistUpload",
}
CAVEATS = {
    "TranscribeRecording": "empty GUID", "ResetTuner": "wrong tunerId", "StopTask": "re-queues",
    "AddAlert": "sendTestEmail", "EditAlert": "sendTestEmail", "AddTaskRule": "Enabled defaults to false", "UpdateBookmarkPrivacyState": "gateway",
    "SaveMediaItem": "Overwrites the whole media item",
}


def clip_props(**over):
    cp = {
        "ClipPropertiesType": 1, "SourcePathId": FOLDER_PATH_ID, "SourceFile": "news.mpg", "ItemId": ITEM_ID,
        "StartPosition": 620_000_000, "EndPosition": 755_000_000, "ClipTitle": "Clip", "DestinationFolderId": FOLDER_ID,
    }
    cp.update(over)
    return {"clipProperties": cp}


def tool_names():
    return {t.name for t in run(server.mcp.list_tools())}


def audit_events(settings):
    if not settings.audit_file.exists():
        return []
    return [json.loads(line) for line in settings.audit_file.read_text(encoding="utf-8").splitlines()]


# ------------------------------------------------------------------- profiles
def test_profile_methods_are_catalog_write_methods(catalog):
    for profile, keys in PROFILE_METHODS.items():
        for key in keys:
            info = catalog.get(*key.split("/"))
            assert info is not None and info.access == "write", f"{profile}: {key}"
    assert PROFILE_METHODS["topic_watch"] == frozenset()
    assert set(CLIP_TOOL_METHODS) <= PROFILE_METHODS["clipping"]


def test_default_profile_is_the_task_force_set(catalog):
    p = WritePolicy(catalog)
    assert DEFAULT_PROFILE == "clipping,scheduling,topic_watch"
    assert p.profiles == ("clipping", "scheduling", "topic_watch") and p.error is None
    assert p.allowed == PROFILE_METHODS["clipping"] | PROFILE_METHODS["scheduling"]
    assert p.writes_enabled and p.allows_local("topic_watch")
    d = p.describe()
    assert d["profile_source"] == "default" and "TaskManager/ClipFile" in d["methods"]
    assert "Library/DeleteMediaItem" not in p.allowed  # ownership is not tracked, so no media deletes


def test_default_profile_cannot_post_publicly(catalog):
    # Every publish method stays out of the task-force default; only admin can stage one.
    p = WritePolicy(catalog)
    for key in p.allowed:
        assert not catalog.get(*key.split("/")).publish, key


def test_admin_allows_every_write_method_only(catalog):
    p = WritePolicy(catalog, "admin")
    writes = {m.key for m in catalog.all() if m.access == "write"}
    assert p.allowed == writes
    assert not any(catalog.get(*k.split("/")).access != "write" for k in p.allowed)
    assert "methods_note" in p.describe()  # too many to list


@pytest.mark.parametrize("spec", ["none", "topic_watch", "Topic-Watch"])
def test_none_and_topic_watch_alone_stage_nothing(catalog, spec):
    p = WritePolicy(catalog, spec)
    assert not p.writes_enabled and p.allowed == frozenset() and p.error is None
    assert p.allows_local("topic_watch") == ("topic" in spec.lower())


@pytest.mark.parametrize("spec,expected", [
    (" Clipping + Scheduling ", ("clipping", "scheduling")),
    ("scheduling;clipping", ("clipping", "scheduling")),
    ("admin,clipping", ("clipping", "admin")),
    ("", ("clipping", "scheduling", "topic_watch")),
])
def test_profile_parsing(spec, expected):
    assert parse_profiles(spec) == (expected, None)


@pytest.mark.parametrize("spec,needle", [("clipping,bogus", "'bogus'"), ("none,admin", "combines none")])
def test_bad_profile_fails_closed(catalog, spec, needle):
    p = WritePolicy(catalog, spec)
    assert p.profiles == ("none",) and not p.writes_enabled
    assert needle in p.error and "writes are off" in p.error.lower()
    assert p.describe()["error"] == p.error


def test_allowlist_narrows_and_never_widens(catalog):
    p = WritePolicy(catalog, "clipping", "TaskManager/ClipFile, Scheduler/RecordAiring, config/DeleteProfile, Bogus/X, NoSlash")
    assert p.allowed == {"TaskManager/ClipFile"}
    assert p.allowlist_unknown == ["Bogus/X", "NoSlash"]
    d = p.describe()
    assert d["allowlist_unknown"] == ["Bogus/X", "NoSlash"] and "Configuration/DeleteProfile" in d["allowlist"]


def test_allowlist_wildcard_and_gateway_alias(catalog):
    p = WritePolicy(catalog, "admin", "Notifier/*")
    expected = {m.key for m in catalog.all() if m.service == "NotifierManager" and m.access == "write"}
    assert expected and p.allowed == expected


def test_allowlist_of_unknown_entries_turns_writes_off(catalog):
    p = WritePolicy(catalog, "admin", "Nope/Nothing")
    assert not p.writes_enabled and p.allowlist_unknown == ["Nope/Nothing"]


def test_settings_read_profile_and_allowlist_from_env(monkeypatch):
    monkeypatch.setenv("SNAPSTREAM_MCP_WRITE_PROFILE", " scheduling ")
    monkeypatch.setenv("SNAPSTREAM_MCP_WRITE_ALLOWLIST", "Scheduler/RecordAiring")
    s = Settings.from_env()
    assert s.write_profile == "scheduling" and s.write_allowlist == "Scheduler/RecordAiring"
    assert Settings().write_profile == ""  # empty means the default profile


# ------------------------------------------------------------- stage / commit
def test_stage_outside_profile_is_refused(rt, api, settings):
    out = server.ss_stage_write("Library", "DeleteMediaItem", {"itemId": GUID}, reason="cleanup")
    assert out["status"] == "refused" and out["kind"] == "not_allowed_in_profile", out
    assert out["write_profile"] == "clipping,scheduling,topic_watch"
    assert "SNAPSTREAM_MCP_WRITE_PROFILE" in out["error"]
    assert rt.stager.pending()["count"] == 0 and api.requests == []
    assert [e["event"] for e in audit_events(settings)] == ["stage_refused_profile"]


def test_allowlist_refusal_names_the_allowlist(rt, api):
    use_policy(rt, "clipping", "TaskManager/ClipFile")
    out = server.ss_stage_write("Library", "SaveBookmark", {"bookmark": {}})
    assert out["kind"] == "not_allowed_in_profile" and "SNAPSTREAM_MCP_WRITE_ALLOWLIST" in out["error"]


def test_commit_rechecks_the_profile(rt, api, settings):
    staged = server.ss_stage_write("TaskManager", "ClipFile", clip_props(), reason="t")
    assert staged["status"] == "staged", staged
    use_policy(rt, "scheduling")
    out = run(server.ss_commit_write(staged["token"], None))
    assert out["status"] == "refused" and out["kind"] == "not_allowed_in_profile"
    assert out["error"].startswith("Nothing was sent.")
    assert api.api_requests == []
    assert audit_events(settings)[-1]["event"] == "commit_refused_profile"


def test_ss_status_reports_the_write_policy(rt):
    st = run(server.ss_status(check_token=False))
    wp = st["write_policy"]
    assert wp["profile"] == "clipping,scheduling,topic_watch" and wp["profile_source"] == "default"
    assert wp["write_tools_registered"] is True and wp["local_profiles"] == ["topic_watch"]
    assert "Scheduler/RecordAiring" in wp["methods"] and "error" not in wp
    use_policy(rt, "clipping,bogus")
    wp = run(server.ss_status(check_token=False))["write_policy"]
    assert wp["profile"] == "none" and "bogus" in wp["error"] and wp["write_tools_registered"] is False


# ------------------------------------------------------------ tool registration
def test_write_tools_follow_the_profile(rt):
    assert WRITE_TOOLS <= tool_names()
    use_policy(rt, "none")
    names = tool_names()
    assert not (WRITE_TOOLS & names) and {"ss_status", "ss_call_read", "ss_search_recordings"} <= names
    use_policy(rt, "topic_watch")
    assert not (WRITE_TOOLS & tool_names())
    use_policy(rt, "scheduling")
    assert WRITE_TOOLS & tool_names() == WRITE_TOOLS - {"ss_stage_clip"}
    use_policy(rt, "admin", "TaskManager/AiClipDesigner")
    assert WRITE_TOOLS <= tool_names()
    commit = next(t for t in run(server.mcp.list_tools()) if t.name == "ss_commit_write")
    assert commit.annotations.destructive_hint is True and commit.meta == {"anthropic/requiresUserInteraction": True}
    server.set_runtime(None)
    assert WRITE_TOOLS <= tool_names()


def test_read_only_tool_list_is_smaller(rt):
    def payload():
        return len(json.dumps([t.model_dump(mode="json") for t in run(server.mcp.list_tools())]))
    full = payload()
    use_policy(rt, "none")
    assert payload() < full


def test_runtime_from_env_syncs_tools(monkeypatch):
    monkeypatch.setenv("SNAPSTREAM_MCP_WRITE_PROFILE", "none")
    rt = server.runtime()
    assert rt.policy.profiles == ("none",)
    assert not (WRITE_TOOLS & tool_names())


# --------------------------------------------------------------- cost guard
def test_cost_method_needs_acknowledge_cost(rt, api, settings):
    out = server.ss_stage_write("TaskManager", "AiClipDesigner", clip_props(Subtitles=True))
    assert out["status"] == "refused" and out["kind"] == "acknowledgment_required", out
    assert out["needs"] == ["acknowledge_cost"]
    assert any(line.startswith("!! COST:") for line in out["banner"])
    assert any("NO SERVER PERMISSION CHECK" in line for line in out["banner"])
    assert rt.stager.pending()["count"] == 0 and api.requests == []
    assert audit_events(settings)[-1]["event"] == "stage_refused_unacknowledged"

    ok = server.ss_stage_write("TaskManager", "AiClipDesigner", clip_props(Subtitles=True), acknowledge_cost=True)
    assert ok["status"] == "staged", ok
    lines = ok["preview"].splitlines()
    assert lines[0] == "SNAPSTREAM WRITE (staged, NOT executed)"
    assert lines[1].startswith("!! COST: Starts paid AI rendering")
    assert "NO SERVER PERMISSION CHECK" in lines[2]
    assert "Acknowledged: acknowledge_cost=true" in ok["preview"]
    staged_line = audit_events(settings)[-1]
    assert staged_line["event"] == "staged" and staged_line["acknowledged"] == ["cost"]


def test_parameter_errors_come_before_the_acknowledgment(rt):
    body = clip_props()
    body["clipProperties"]["subtitles"] = True
    out = server.ss_stage_write("TaskManager", "AiClipDesigner", body)
    assert out["status"] == "refused" and "did you mean Subtitles" in out["error"]


def test_social_clip_needs_acknowledge_cost_before_any_read(rt, api):
    out = run(server.ss_stage_clip(ITEM_ID, 10, 40, "x", kind="social"))
    assert out["kind"] == "acknowledgment_required" and out["needs"] == ["acknowledge_cost"], out
    assert api.requests == [] and rt.stager.pending()["count"] == 0
    std = run(server.ss_stage_clip(ITEM_ID, 10, 40, "x"))  # a standard clip costs nothing extra
    assert std["status"] == "staged", std
    assert "!! COST" not in std["preview"]


def test_stage_clip_outside_profile_is_refused_before_any_read(rt, api):
    use_policy(rt, "admin", "TaskManager/AiClipDesigner")
    out = run(server.ss_stage_clip(ITEM_ID, 10, 40, "x"))  # kind clip: ClipFile is not on the allowlist
    assert out["kind"] == "not_allowed_in_profile" and api.requests == []


# ------------------------------------------------------------- publish guard
def tweet(**over):
    p = {"AccountId": GUID, "PostingType": "PostImmediate", "Message": "Tonight on the news"}
    p.update(over)
    return {"clipTweetProperties": p}


def test_publish_method_needs_acknowledge_public(rt, api, admin_profile):
    out = server.ss_stage_write("TaskManager", "TweetClip", tweet())
    assert out["kind"] == "acknowledgment_required" and out["needs"] == ["acknowledge_public"], out
    assert any(line.startswith("!! PUBLIC:") for line in out["banner"])
    assert server.ss_stage_write("TaskManager", "TweetClip", tweet(), acknowledge_cost=True)["kind"] == "acknowledgment_required"
    ok = server.ss_stage_write("TaskManager", "TweetClip", tweet(), acknowledge_public=True)
    assert ok["status"] == "staged", ok
    p = ok["preview"]
    assert "!! PUBLIC: Posts to an X (Twitter) account" in p
    assert "Publishes:   clipTweetProperties.PostingType = 3 (PostImmediate)" in p
    assert "Publishes:   clipTweetProperties.Message = Tonight on the news" in p
    assert f"Publishes:   clipTweetProperties.AccountId = {GUID}" in p
    assert api.requests == []


def test_publish_without_an_account_says_so(rt, admin_profile):
    body = tweet()
    del body["clipTweetProperties"]["AccountId"]
    ok = server.ss_stage_write("TaskManager", "TweetClip", body, acknowledge_public=True)
    assert "no AccountId given" in ok["preview"]


def test_post_existing_moment_names_the_network(rt, admin_profile):
    body = {"socialPostProperties": {"To": "Bluesky", "ToAccountId": GUID, "PostType": 1, "Message": "m"}}
    ok = server.ss_stage_write("TaskManager", "PostExistingMoment", body, acknowledge_public=True)
    assert ok["status"] == "staged", ok
    assert "socialPostProperties.To = 5 (Bluesky)" in ok["preview"]
    assert "socialPostProperties.PostType = 1 (Queue)" in ok["preview"]


def test_guard_flags_in_catalog(catalog):
    flagged = {m.name: m for m in catalog.all() if m.cost or m.publish or m.no_permission_check}
    assert {n for n, m in flagged.items() if m.cost} == COST
    assert {n for n, m in flagged.items() if m.publish} == PUBLISHERS
    assert {n for n, m in flagged.items() if m.no_permission_check} == NO_PERMISSION_CHECK
    assert all(m.access == "write" for m in flagged.values())
    for name, needle in CAVEATS.items():
        info = next(m for m in catalog.all() if m.name == name)
        assert needle in info.caveat, name


def test_describe_and_catalog_show_guards(rt):
    d = server.ss_api_describe("TaskManager", "AiClipDesigner")
    assert "acknowledge_cost=true" in d["cost"] and "no_permission_check" in d
    assert "acknowledge_public=true" in server.ss_api_describe("TaskManager", "TweetClip")["publish"]
    assert "re-queues" in server.ss_api_describe("TaskManager", "StopTask")["caveat"]
    hits = server.ss_api_catalog(query="AiClipDesigner")["matches"]
    assert hits[0]["flags"] == ["cost", "no_permission_check"]


# ------------------------------------------------------------------- caveats
@pytest.mark.parametrize("service,method,params,needle", [
    ("TaskManager", "StopTask", {"TaskId": GUID}, "Caveat: Stopping a task re-queues it"),
    ("Library", "SaveMediaItem", {"item": {**MEDIA_ITEM, "Tags": ["x"]}}, "Caveat: Overwrites the whole media item"),
    ("Scheduler", "ResetTuner", {"tunerId": GUID}, "Caveat: A wrong tunerId does nothing"),
    ("TaskManager", "AddTaskRule", {"taskRule": {}}, "Caveat: The rule's Enabled defaults to false"),
])
def test_caveats_appear_in_the_preview(rt, admin_profile, service, method, params, needle):
    out = server.ss_stage_write(service, method, params)
    assert out["status"] == "staged", out
    assert needle in out["preview"]


def test_add_alert_send_test_email_is_forced_false(rt, admin_profile):
    def body(of):
        return json.loads(rt.stager._staged[of["token"]].payload_json)

    forced = server.ss_stage_write("NotifierManager", "AddAlert", {"alertDetails": {"Name": "n"}, "sendTestEmail": True})
    assert forced["status"] == "staged", forced
    assert body(forced)["sendTestEmail"] is False and "sent as false" in forced["preview"]
    omitted = server.ss_stage_write("NotifierManager", "AddAlert", {"alertDetails": {"Name": "n"}})
    assert body(omitted)["sendTestEmail"] is False
    sent = server.ss_stage_write(
        "NotifierManager", "AddAlert", {"alertDetails": {"Name": "n", "To": "desk@example.test"}, "sendTestEmail": True},
        acknowledge_public=True,
    )
    assert body(sent)["sendTestEmail"] is True
    assert "!! PUBLIC: sendTestEmail=true" in sent["preview"]
    assert "Publishes:   alertDetails.To = desk@example.test" in sent["preview"]


def test_edit_alert_send_test_email_is_guarded_like_add_alert(rt, api, admin_profile):
    def body(of):
        return json.loads(rt.stager._staged[of["token"]].payload_json)

    forced = server.ss_stage_write("NotifierManager", "EditAlert", {"alertDetails": {"Name": "n"}, "sendTestEmail": True})
    assert forced["status"] == "staged", forced
    assert body(forced)["sendTestEmail"] is False and "sent as false" in forced["preview"]
    assert "!! PUBLIC" not in forced["preview"]
    omitted = server.ss_stage_write("NotifierManager", "EditAlert", {"alertDetails": {"Name": "n"}})
    assert body(omitted)["sendTestEmail"] is False
    sent = server.ss_stage_write(
        "NotifierManager", "EditAlert", {"alertDetails": {"Name": "n"}, "sendTestEmail": True}, acknowledge_public=True,
    )
    assert body(sent)["sendTestEmail"] is True
    assert "!! PUBLIC: sendTestEmail=true" in sent["preview"]
    assert "Acknowledged: acknowledge_public=true" in sent["preview"]
    info = rt.catalog.get("NotifierManager", "EditAlert")
    assert rt.stager.needed_acknowledgments(info, {"sendTestEmail": True}) == ["public"]
    assert rt.stager.needed_acknowledgments(info, {"sendTestEmail": False}) == []
    assert api.requests == []


@pytest.mark.parametrize("method,params,needs", [
    ("RunTaskRule", {"taskRuleId": GUID, "item": {"Id": GUID}}, ["acknowledge_cost", "acknowledge_public"]),
    ("BatchRunTaskRule", {"taskRuleId": GUID, "items": [{"Id": GUID}]}, ["acknowledge_cost", "acknowledge_public"]),
    ("ResetTaskList", {"taskListId": GUID}, ["acknowledge_public"]),
    ("ExportFile", {"exportFileProperties": {}}, ["acknowledge_public"]),
    ("FederatedUpload", {"properties": {}}, ["acknowledge_public"]),
    ("FederatedPlaylistUpload", {"properties": {}}, ["acknowledge_public"]),
])
def test_indirect_publish_methods_need_acknowledgment(rt, api, admin_profile, method, params, needs):
    out = server.ss_stage_write("TaskManager", method, params)
    assert out["status"] == "refused" and out["kind"] == "acknowledgment_required", out
    assert out["needs"] == needs
    assert any(line.startswith("!! PUBLIC:") for line in out["banner"])
    ok = server.ss_stage_write("TaskManager", method, params, acknowledge_cost=True, acknowledge_public=True)
    assert ok["status"] == "staged", ok
    assert "!! PUBLIC:" in ok["preview"]
    assert api.requests == []


# ---------------------------------------------------------------- empty GUID
def test_empty_guid_is_refused_for_required_ids(rt, api):
    out = run(server.ss_call_read("Library", "GetMediaItem", {"itemId": EMPTY_GUID}))
    assert "empty GUID" in out["error"] and "ItemId" in out["error"]
    out = run(server.ss_get_airing(EMPTY_GUID))
    assert "parameter 'id' is the empty GUID" in out["error"]
    staged = server.ss_stage_write("Library", "DeleteBookmark", {"itemId": EMPTY_GUID})
    assert staged["status"] == "refused" and "empty GUID" in staged["error"]
    assert api.requests == [] and rt.stager.pending()["count"] == 0


@pytest.mark.parametrize("service,method,params,name", [
    ("Scheduler", "DeleteRecordingJob", {}, "jobId"),
    ("Scheduler", "DeleteRecordingJob", {"jobId": None}, "jobId"),
    ("TaskManager", "DeleteTaskList", {}, "taskListId"),
    ("Library", "DeleteBookmark", {"itemId": None}, "itemId"),
])
def test_missing_or_null_required_id_is_refused_for_writes(rt, api, admin_profile, service, method, params, name):
    info = rt.catalog.get(service, method)
    assert (name, "Guid") in info.params
    staged = server.ss_stage_write(service, method, params)
    assert staged["status"] == "refused", staged
    assert f"parameter '{name}'" in staged["error"] and "empty GUID" in staged["error"]
    assert api.requests == [] and rt.stager.pending()["count"] == 0


def test_empty_guid_allowed_where_the_spec_says_so(rt, api, catalog):
    info = catalog.get("Scheduler", "GetLiveFeedUsage")
    assert set(info.empty_guid_ok) == {"selectionId", "recordingId", "recordingJobId"}
    out = run(server.ss_call_read("Scheduler", "GetLiveFeedUsage", {"selectionId": EMPTY_GUID, "recordingId": GUID}))
    assert "error" not in out, out
    assert api.paths() == ["Scheduler/GetLiveFeedUsage"]
    assert "channelId" in catalog.get("Library", "GetMediaItemOrClosestForTime").empty_guid_ok


def test_describe_lists_ids_that_refuse_the_empty_guid(rt):
    assert server.ss_api_describe("Library", "GetMediaItem")["empty_guid_refused"] == ["itemId"]
    assert "empty_guid_refused" not in server.ss_api_describe("Scheduler", "GetLiveFeedUsage")


# ------------------------------------------------------------ not found lookups
def test_single_item_lookup_helper(catalog):
    assert single_item_param(catalog.get("Scheduler", "GetAiring")) == "id"
    assert single_item_param(catalog.get("Library", "GetMediaItem")) == "itemId"
    assert single_item_param(catalog.get("Library", "GetMediaItems")) is None
    assert single_item_param(catalog.get("AuthenticationManager", "GetUserEmail")) is None
    assert single_item_param(catalog.get("Library", "GetTranscript")) is None


def test_null_single_item_is_not_found_or_no_access(rt, api):
    api.routes[("Scheduler", "GetAiring")] = {"GetAiringResult": None}
    out = run(server.ss_get_airing(GUID))
    assert out["status"] == "not_found_or_no_access" and out.get("result") is None
    assert "Scheduler/GetAiring returned nothing for id" in out["hint"]
    api.routes[("Library", "GetMediaItem")] = {"GetMediaItemResult": None}
    out = run(server.ss_call_read("Library", "GetMediaItem", {"itemId": GUID}))
    assert out["status"] == "not_found_or_no_access" and "ItemId, not its Id" in out["hint"]
    assert run(server.ss_get_media_item(GUID))["status"] == "not_found_or_no_access"


def test_found_item_and_null_list_have_no_status(rt, api):
    api.routes[("Scheduler", "GetAiring")] = {"GetAiringResult": {"Id": GUID, "Title": "News"}}
    assert "status" not in run(server.ss_get_airing(GUID))
    api.routes[("Library", "GetMediaItems")] = {"GetMediaItemsResult": None}
    assert "status" not in run(server.ss_list_media_items())


# -------------------------------------------------------------- catalog builder
def _builder():
    spec = importlib.util.spec_from_file_location("build_catalog", ROOT / "tools" / "build_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("row,needle", [
    ({"access": "read", "cost": "paid"}, "write methods only"),
    ({"access": "blocked", "publish": "posts"}, "write methods only"),
    ({"access": "write", "caveat": ""}, "'caveat' must be a non-empty string"),
    ({"access": "write", "no_permission_check": "yes"}, "must be true or false"),
    ({"access": "write", "empty_guid_ok": "itemId"}, "must be a list"),
])
def test_builder_rejects_bad_guard_rows(tmp_path, row, needle):
    mod = _builder()
    p = tmp_path / "ov.json"
    p.write_text(json.dumps({"methods": [{"service": "S", "method": "M", "reason": "r", **row}]}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        mod.load_overrides(p)
    assert needle in str(exc.value)


def test_builder_apply_guards_checks_param_names():
    mod = _builder()
    entry = {"service": "S", "name": "M", "params": [{"name": "itemId", "type": "Guid"}]}
    mod.apply_guards(entry, {"cost": "paid", "no_permission_check": True, "empty_guid_ok": ["itemId"]}, ["itemId"])
    assert entry["cost"] == "paid" and entry["no_permission_check"] is True and entry["empty_guid_ok"] == ["itemId"]
    with pytest.raises(SystemExit):
        mod.apply_guards(dict(entry), {"empty_guid_ok": ["nope"]})
    assert mod.EMPTY_GUID_OK_RE.search("The Live Feed Selection ID, or Guid.Empty to look up by recording.")
    assert not mod.EMPTY_GUID_OK_RE.search("The Channel ID.")


# ------------------------------------------------------- whole-item overwrite
def test_save_media_item_refuses_a_partial_item_under_clipping(rt, api):
    use_policy(rt, "clipping")
    out = server.ss_stage_write("Library", "SaveMediaItem", {"item": {"Id": GUID, "Tags": ["x"]}})
    assert out["status"] == "refused", out
    assert "overwrites the whole media item" in out["error"] and "ss_get_media_item" in out["error"]
    assert "Title" in out["error"] and "Filename" in out["error"]
    assert api.requests == [] and rt.stager.pending()["count"] == 0


def test_save_media_item_preview_lists_fields_left_out(rt, catalog):
    use_policy(rt, "clipping")
    out = server.ss_stage_write("Library", "SaveMediaItem", {"item": {**MEDIA_ITEM, "Tags": ["x"]}})
    assert out["status"] == "staged", out
    total = len(catalog.fields("MediaItem"))
    assert f"Item fields: {len(MEDIA_ITEM) + 1} of {total} MediaItem fields sent" in out["preview"]
    assert "Left out (reset by the overwrite): " in out["preview"]
    full = {f: None for f in catalog.fields("MediaItem")}
    full.update(MEDIA_ITEM)
    ok = server.ss_stage_write("Library", "SaveMediaItem", {"item": full})
    assert f"Item fields: {total} of {total}" in ok["preview"] and "Left out" not in ok["preview"]
