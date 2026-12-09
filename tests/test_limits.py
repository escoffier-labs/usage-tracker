"""Limits parsing and credential handling, with HTTP mocked. No real network or tokens."""

import base64
import json
import subprocess
import urllib.error

import pytest

from usage_tracker import limits
from usage_tracker.export import read_limits
from usage_tracker.readers import Env

SECRET = "tok-SECRET-do-not-leak-1234567890"
NOW = "2026-11-18T12:00:00Z"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def jwt(claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{body}.y"


@pytest.fixture
def home(tmp_path):
    write(tmp_path / ".claude" / ".credentials.json", {"claudeAiOauth": {"accessToken": SECRET, "refreshToken": "r"}})
    write(tmp_path / ".codex" / "auth.json", {"tokens": {
        "access_token": SECRET, "account_id": "acct-1",
        "id_token": jwt({"https://api.openai.com/auth": {"chatgpt_plan_type": "pro"}})}})
    return Env({}, str(tmp_path))


CLAUDE_BODY = {
    "five_hour": {"utilization": 12.5, "resets_at": "2026-11-18T15:00:00.123456+00:00"},
    "seven_day": {"utilization": 39, "resets_at": "2026-11-24T17:59:59Z"},
    "limits": [
        {"kind": "weekly_scoped", "percent": 17, "resets_at": "2026-11-24T17:59:59Z", "scope": {"model": {"display_name": "Fable 5"}}},
        {"kind": "something_else", "percent": 99},
    ],
    "extra_usage": {"is_enabled": True, "monthly_limit": 2000, "used_credits": 500, "utilization": 25},
}

CODEX_BODY = {
    "plan_type": "pro",
    "rate_limit": {
        "primary_window": {"used_percent": 7, "reset_at": 1795000000, "limit_window_seconds": 18000},
        "secondary_window": {"used_percent": 82, "reset_at": 1795400000, "limit_window_seconds": 604800},
    },
}


def test_claude_windows_percent_reset_and_scoped_limits():
    entry = limits.claude_response_to_limits(CLAUDE_BODY, NOW)
    by_id = {w["id"]: w for w in entry["windows"]}
    assert [w["id"] for w in entry["windows"]] == ["five_hour", "seven_day", "seven_day_fable_5", "monthly_spend"]
    assert by_id["five_hour"]["kind"] == "session" and by_id["five_hour"]["windowDurationMins"] == 300
    assert by_id["five_hour"]["resetsAt"] == "2026-11-18T15:00:00Z"
    assert by_id["seven_day_fable_5"]["label"] == "Weekly · Fable 5"
    assert by_id["monthly_spend"]["usedPercent"] == 25.0  # 500 of 2000, not the rounded utilization
    assert entry["plan"] == "Claude Subscription"


def test_claude_percentages_are_clamped():
    entry = limits.claude_response_to_limits({"five_hour": {"utilization": 140, "resets_at": None}}, NOW)
    window = entry["windows"][0]
    assert window["usedPercent"] == 100.0 and "resetsAt" not in window


def test_claude_unexpected_response_is_unavailable_not_a_crash():
    assert limits.claude_response_to_limits(["x"], NOW)["unavailable"]["reason"] == "probeFailed"
    assert limits.claude_response_to_limits({}, NOW)["windows"] == []


def test_codex_windows_and_plan_label():
    entry = limits.codex_response_to_limits(CODEX_BODY, NOW)
    kinds = {w["id"]: w["kind"] for w in entry["windows"]}
    assert kinds == {"primary": "session", "secondary": "weekly"}
    assert entry["plan"] == "ChatGPT Pro 200 Subscription"
    assert entry["windows"][1]["usedPercent"] == 82.0


def test_codex_free_plan_without_duration_is_monthly():
    body = {"plan_type": "free", "rate_limit": {"primary_window": {"used_percent": 3}}}
    window = limits.codex_response_to_limits(body, NOW)["windows"][0]
    assert window["kind"] == "monthly" and window["windowDurationMins"] == 30 * 24 * 60


def test_fetch_sends_token_only_to_the_providers_own_host(home):
    calls = []

    def get(url, headers):
        calls.append((url, dict(headers)))
        return CLAUDE_BODY if "anthropic" in url else CODEX_BODY

    entries = limits.fetch_limits(home, NOW, get)
    assert [e["provider"] for e in entries] == ["claude", "codex"]
    assert [c[0] for c in calls] == [limits.CLAUDE_URL, limits.CODEX_URL]
    assert calls[0][0].startswith("https://api.anthropic.com/")
    assert calls[1][0].startswith("https://chatgpt.com/")
    assert calls[0][1]["authorization"] == f"Bearer {SECRET}"
    assert calls[0][1]["anthropic-beta"] == "oauth-2025-04-20"
    assert calls[1][1]["chatgpt-account-id"] == "acct-1"
    assert SECRET not in json.dumps(entries)


def test_no_saved_login_means_no_entry(tmp_path):
    assert limits.fetch_limits(Env({}, str(tmp_path)), NOW, lambda u, h: pytest.fail("no request expected")) == []


AGY_BODY = {
    "status": "SUCCESS",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.71,
             "reset_time": "2026-12-12T23:28:26Z"},
            {"id": "gemini-rolling", "window": "5h", "remaining_fraction": 0.96,
             "reset_time": "2026-12-09T16:39:33-05:00"},
            {"id": "missing", "window": "weekly"},
            {"id": "infinite", "remaining_fraction": float("inf")},
            {"id": "nan", "remaining_fraction": float("nan")},
            {"id": "boolean", "remaining_fraction": True},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "shared-rolling", "window": "5h", "remaining_fraction": 1,
             "reset_time": "1970-01-01T00:00:00Z"},
            {"id": "shared-custom", "window": "custom", "name": "Extra quota",
             "remaining_fraction": -1, "reset_time": "bad date"},
            {"id": "above-one", "window": "weekly", "remaining_fraction": 2,
             "reset_time": "1969-12-31T23:00:00Z"},
            {"id": "no-reset", "window": "weekly", "remaining_fraction": 0.5},
        ]},
    ]}},
    "usage": {"ignored": True},
}


def test_antigravity_limits_maps_cli_buckets_and_runs_with_safe_options(tmp_path):
    agy = tmp_path / "agy"
    agy.touch(mode=0o700)
    home_dir = str(tmp_path / "login-home")
    env = Env({"PATH": str(tmp_path), "HOME": home_dir}, str(tmp_path))

    def run(args, **kwargs):
        assert args == [str(agy), "usage", "--json"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] == 20
        assert kwargs["env"] == {**env.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        return subprocess.CompletedProcess(args, 0, json.dumps(AGY_BODY), "")

    entry = limits.fetch_antigravity_limits(env, NOW, run=run)
    assert (entry["provider"], entry["checkedAt"]) == ("antigravity", NOW)
    assert [w["kind"] for w in entry["windows"]] == ["session"] * 2 + ["weekly"] * 3 + ["other"]
    windows = {window["id"]: window for window in entry["windows"]}
    assert windows["gemini-rolling"] == {
        "id": "gemini-rolling", "kind": "session", "label": "Gemini Models · 5-hour",
        "usedPercent": pytest.approx(4), "windowDurationMins": 300, "resetsAt": "2026-12-09T21:39:33Z",
    }
    assert windows["gemini-weekly"] == {
        "id": "gemini-weekly", "kind": "weekly", "label": "Gemini Models · Weekly",
        "usedPercent": pytest.approx(29), "windowDurationMins": 10080, "resetsAt": "2026-12-12T23:28:26Z",
    }
    assert windows["shared-custom"] == {
        "id": "shared-custom", "kind": "other", "label": "Claude and GPT models · Extra quota",
        "usedPercent": 100,
    }
    assert windows["shared-rolling"]["usedPercent"] == windows["above-one"]["usedPercent"] == 0
    assert all("resetsAt" not in windows[key] for key in ("shared-rolling", "above-one", "no-reset"))


def test_antigravity_without_cli_has_no_entry(tmp_path):
    env = Env({"PATH": str(tmp_path)}, str(tmp_path))
    assert limits.fetch_antigravity_limits(env, NOW, run=lambda *a, **kw: pytest.fail("unexpected probe")) is None


@pytest.mark.parametrize(("returncode", "stdout", "stderr", "message"), [
    (1, "", f"PLEASE SIGN IN ({SECRET})", "Sign in with Antigravity to see limits."),
    (2, "", f'unexpected argument "usage" ({SECRET})', "Update Antigravity to 1.5.22 or newer to see limits."),
    (1, json.dumps(AGY_BODY), SECRET, None),
    (0, "{", SECRET, None),
    (0, json.dumps({**AGY_BODY, "status": "FAILURE"}), "", None),
    (0, '{"status":"SUCCESS","command":{"data":{"groups":[{"buckets":[{}]}]}}}', "", None),
    (0, '{"status":"SUCCESS","command":{"data":{"groups":[{"buckets":45}]}}}', "", None),
])
def test_antigravity_limits_reports_safe_errors(tmp_path, returncode, stdout, stderr, message):
    env = Env({"ANTIGRAVITY_BIN": "/custom/agy"}, str(tmp_path))

    def run(args, **kwargs):
        assert args == ["/custom/agy", "usage", "--json"]
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)

    entry = limits.fetch_antigravity_limits(env, NOW, run=run)
    assert entry["windows"] == []
    assert SECRET not in json.dumps(entry)
    if message:
        assert entry["unavailable"]["message"] == message
    else:
        assert entry["unavailable"]["reason"] == "probeFailed"


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("agy", 20), OSError(SECRET)])
def test_antigravity_limits_handles_runner_failure(tmp_path, error):
    def run(*args, **kwargs):
        raise error

    env = Env({"ANTIGRAVITY_BIN": "/custom/agy"}, str(tmp_path))
    entry = limits.fetch_antigravity_limits(env, NOW, run=run)
    assert entry["unavailable"]["reason"] == "probeFailed"
    assert SECRET not in json.dumps(entry)


def test_antigravity_limits_shares_the_export_cache(tmp_path, monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return subprocess.CompletedProcess(args, 0, json.dumps(AGY_BODY), "")
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(limits, "_macos_keychain_credentials", lambda: None)
    env = Env({"ANTIGRAVITY_BIN": "/custom/agy"}, str(tmp_path))
    path = str(tmp_path / "limits.json")
    now = 1_797_000_000_000
    first = read_limits(env, now, path=path)
    assert [entry["provider"] for entry in first["providers"]] == ["antigravity"]
    assert first["providers"][0]["windows"]
    assert read_limits(env, now + 1, max_age_minutes=1, path=path) == first
    assert len(calls) == 1
    failed = read_limits(env, now + 2, path=path)["providers"][0]
    assert failed["stale"] and failed["windows"] == first["providers"][0]["windows"]


def test_failure_message_never_contains_the_token(home):
    def get(url, headers):
        raise limits.LimitsError("The provider rejected the saved login (HTTP 401). Sign in again.")

    entries = limits.fetch_limits(home, NOW, get)
    assert all(e["unavailable"]["reason"] == "probeFailed" for e in entries)
    assert SECRET not in json.dumps(entries)


class FakeOpener:
    def __init__(self, error):
        self.error = error

    def open(self, request, timeout=None):
        raise self.error


@pytest.mark.parametrize("code,text", [(401, "Sign in again"), (403, "Sign in again"), (429, "rate limiting"), (500, "HTTP 500")])
def test_http_errors_become_safe_messages(monkeypatch, code, text):
    error = urllib.error.HTTPError("https://x", code, "msg", {}, None)
    monkeypatch.setattr(limits, "_opener", FakeOpener(error))
    with pytest.raises(limits.LimitsError) as info:
        limits.http_get_json("https://api.anthropic.com/x", {"authorization": f"Bearer {SECRET}"})
    assert text in str(info.value) and SECRET not in str(info.value)


def test_network_failure_is_reported_without_details(monkeypatch):
    monkeypatch.setattr(limits, "_opener", FakeOpener(urllib.error.URLError("dns")))
    with pytest.raises(limits.LimitsError, match="could not be reached"):
        limits.http_get_json("https://chatgpt.com/x", {})


def test_refuses_plain_http_and_redirects():
    with pytest.raises(limits.LimitsError):
        limits.http_get_json("http://api.anthropic.com/x", {"authorization": f"Bearer {SECRET}"})
    assert limits._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example/") is None


def test_claude_config_dir_override(tmp_path):
    write(tmp_path / "alt" / ".credentials.json", {"claudeAiOauth": {"accessToken": SECRET}})
    env = Env({"CLAUDE_CONFIG_DIR": str(tmp_path / "alt")}, str(tmp_path))
    assert limits.read_claude_token(env) == SECRET


def test_credential_requests_ignore_proxy_environment(monkeypatch):
    import urllib.request
    from usage_tracker import limits as lim
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    # A default opener picks the proxy up from the environment...
    default = urllib.request.build_opener(lim._NoRedirect)
    assert any(isinstance(h, urllib.request.ProxyHandler) for h in default.handlers)
    # ...the credential opener has no proxy handler at all.
    rebuilt = urllib.request.build_opener(urllib.request.ProxyHandler({}), lim._NoRedirect)
    for opener in (lim._opener, rebuilt):
        assert not any(isinstance(h, urllib.request.ProxyHandler) for h in opener.handlers)


# ---------------------------------------------------------------------------------------------
# OpenCode Go
# ---------------------------------------------------------------------------------------------

GO_BODY = {"usage": {
    "rolling": {"status": "ok", "percent": 3, "resetsAt": "2026-11-18T15:41:50.000Z"},
    "weekly": {"status": "ok", "percent": 27, "resetsAt": "2026-11-23T00:00:00.000Z"},
    "monthly": {"status": "ok", "percent": 51, "resetsAt": "2026-12-16T00:44:55.000Z"},
}}


def go_home(tmp_path, auth=None, stored=None):
    if auth is not None:
        write(tmp_path / ".local" / "share" / "opencode" / "auth.json", auth)
    if stored is not None:
        import sqlite3
        db = tmp_path / ".local" / "share" / "opencode" / "opencode.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE credential (id INTEGER, integration_id TEXT, value TEXT, active INTEGER, time_created INTEGER)")
        for i, (integration, value) in enumerate(stored):
            conn.execute("INSERT INTO credential VALUES (?, ?, ?, 1, ?)", (i, integration, json.dumps(value), i))
        conn.commit()
        conn.close()
    return Env({}, str(tmp_path))


def test_opencode_go_reads_auth_json_and_maps_windows(tmp_path):
    env = go_home(tmp_path, {"opencode-go": {"type": "api", "key": SECRET}})
    calls = []

    def get(url, headers):
        calls.append((url, headers))
        return GO_BODY

    entry = limits.fetch_opencode_limits(env, NOW, get)
    assert calls[0][0] == "https://opencode.ai/zen/go/v1/usage"
    assert calls[0][1]["authorization"] == f"Bearer {SECRET}"
    assert calls[0][1]["user-agent"] == limits.OPENCODE_USER_AGENT
    assert entry["provider"] == "opencode" and entry["plan"] == "OpenCode Go"
    assert [(w["id"], w["kind"], w["label"], w["usedPercent"]) for w in entry["windows"]] == [
        ("go_rolling", "session", "Go · Session", 3.0),
        ("go_weekly", "weekly", "Go · Weekly", 27.0),
        ("go_monthly", "monthly", "Go · Monthly", 51.0),
    ]
    assert entry["windows"][0]["resetsAt"] == "2026-11-18T15:41:50Z"
    assert "windowDurationMins" not in entry["windows"][2]
    assert SECRET not in json.dumps(entry)


def test_opencode_go_without_a_key_is_skipped(tmp_path):
    env = go_home(tmp_path, {"opencode": {"type": "api", "key": SECRET}})  # a Zen key alone is not Go
    assert limits.fetch_opencode_limits(env, NOW, lambda u, h: pytest.fail("no request expected")) is None


def test_opencode_go_env_key_is_used_when_auth_json_has_none(tmp_path):
    env = Env({"OPENCODE_API_KEY": SECRET}, str(tmp_path))
    assert limits.fetch_opencode_limits(env, NOW, lambda u, h: GO_BODY)["windows"]


def test_opencode_go_403_means_no_go_plan(tmp_path):
    env = go_home(tmp_path, {"opencode-go": {"type": "api", "key": SECRET}})

    def get(url, headers):
        raise limits.LimitsError("rejected", 403)

    assert limits.fetch_opencode_limits(env, NOW, get) is None


def test_opencode_go_tries_the_next_key_after_a_rejection(tmp_path):
    env = go_home(tmp_path, {"opencode-go": {"type": "api", "key": "auth-json-key"}},
                  stored=[("opencode", {"type": "key", "key": "old-db-key"})])
    seen = []

    def get(url, headers):
        seen.append(headers["authorization"])
        if headers["authorization"].endswith("old-db-key"):
            raise limits.LimitsError("rejected", 401)
        return GO_BODY

    assert limits.fetch_opencode_limits(env, NOW, get)["windows"]
    assert seen == ["Bearer old-db-key", "Bearer auth-json-key"]


def test_opencode_go_ignores_a_self_hosted_console_key(tmp_path):
    env = go_home(tmp_path, stored=[("opencode-go", {"type": "key", "key": SECRET,
                                                      "metadata": {"server": "https://console.example.com"}})])
    assert limits.read_opencode_go_keys(env) == []


def test_opencode_go_failure_is_unavailable_without_secrets(tmp_path):
    env = go_home(tmp_path, {"opencode-go": {"type": "api", "key": SECRET}})

    def get(url, headers):
        raise limits.LimitsError("The provider answered HTTP 500.", 500)

    entry = limits.fetch_opencode_limits(env, NOW, get)
    assert entry["unavailable"]["reason"] == "probeFailed" and entry["windows"] == []
    assert SECRET not in json.dumps(entry)


def test_opencode_go_unexpected_body_is_unavailable(tmp_path):
    env = go_home(tmp_path, {"opencode-go": {"type": "api", "key": SECRET}})
    entry = limits.fetch_opencode_limits(env, NOW, lambda u, h: {"usage": {"rolling": {"percent": 3}}})
    assert entry["unavailable"]["message"] == "OpenCode Go could not read usage."
