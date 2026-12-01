"""PYTEST_DONT_REWRITE

Read tier: the installer's `snapstream-mcp check` against the live instance. cli.collect_online
uses the session's runtime and makes one token request at most plus three reads:
AuthenticationManager/GetUserEmail, Library/GetMediaItems (count 1) and
Configuration/GetPublicMachineName. No writes."""

from __future__ import annotations

import re

from snapstream_mcp import cli

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def test_check_reports_token_user_and_instance(live):
    out = live.run(cli.collect_online(live.rt))
    assert isinstance(out, dict), "collect_online did not return a dict"
    assert (out.get("token") or {}).get("ok") is True, "check: token request failed"
    who = out.get("whoami") or {}
    assert who.get("ok") is True and EMAIL_RE.match(str(who.get("email") or "")), "check: GetUserEmail did not return an email address"
    machine = str(out.get("instance_machine") or "").lower()
    assert machine in live.options["allowed_names"], "check: the instance machine name is not the demo instance"
    cat = out.get("catalog") or {}
    assert cat.get("read", 0) > 0 and cat.get("methods", 0) >= cat.get("read", 0), "check: catalog counts are missing"
    assert out.get("write_profile"), "check: write profile is missing"
    live.assert_no_leaks(out, "cli check")
