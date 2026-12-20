"""Subscription limits for Claude, Codex, OpenCode Go, Antigravity and Devin Cloud.

Claude: GET https://api.anthropic.com/api/oauth/usage with the Claude Code OAuth token
(~/.claude/.credentials.json, or the macOS Keychain item "Claude Code-credentials").
Codex: GET https://chatgpt.com/backend-api/wham/usage with the token in ~/.codex/auth.json.
OpenCode Go: GET https://opencode.ai/zen/go/v1/usage with the Go API key OpenCode saved
(~/.local/share/opencode/auth.json, OpenCode 2's opencode.db, or $OPENCODE_API_KEY).
Antigravity: agy usage --json uses the CLI's own login (requires agy 1.5.22 or newer).
Devin Cloud: Enterprise ACU cycle limits via Devin API v3 ($DEVIN_API_KEY, optional $DEVIN_ORG_ID).

Credentials are read into memory only, sent only to the provider's own host over HTTPS with
redirects refused, and never written to the output, logs or error messages. Window and percent
presentation follows T3's claudeUsageLimits.ts, codexUsageLimits.ts, the OpenCode provider's
usageLimits.ts and the shared usageLimits.ts.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

from .model import finite_number, parse_timestamp_ms
from .readers import Env
from .readers.devin import (
    DevinApiError,
    DevinConfig,
    _parse_optional_positive_float as devin_parse_positive_float,
    auth_headers as devin_auth_headers,
    fetch_sessions_pages as devin_fetch_sessions_pages,
    parse_session_item as devin_parse_session_item,
    read_devin_config,
    validate_org_id,
)

CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_URL = "https://chatgpt.com/backend-api/wham/usage"
OPENCODE_GO_URL = "https://opencode.ai/zen/go/v1/usage"
OPENCODE_CONSOLE = "https://opencode.ai/console"
# The OAuth usage endpoint can answer 429 to clients without a Claude Code user agent.
CLAUDE_USER_AGENT = "claude-code/2.1.273"
CODEX_USER_AGENT = "codex_cli_rs/0.1.0"
# opencode.ai answers 403 to the default Python-urllib user agent.
OPENCODE_USER_AGENT = "usage-tracker"
TIMEOUT_S = 10
SESSION_MINS = 5 * 60
WEEK_MINS = 7 * 24 * 60
MONTH_MINS = 30 * 24 * 60


class LimitsError(Exception):
    """A failure whose message is safe to show: it never contains credentials or response bodies."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward a bearer token to another host
        return None


# ProxyHandler({}) ignores HTTPS_PROXY and friends: a proxy that can terminate TLS would
# otherwise see the bearer token, and the token must reach only the provider's own host.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def http_get_json(url: str, headers: Dict[str, str]) -> dict:
    """GET JSON over HTTPS. Raises LimitsError with a credential-free message."""
    if not url.startswith("https://"):
        raise LimitsError("Refusing to send credentials over a non-HTTPS connection.")
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _opener.open(request, timeout=TIMEOUT_S) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise LimitsError(f"The provider rejected the saved login (HTTP {error.code}). Sign in again.",
                              error.code) from None
        if error.code == 429:
            raise LimitsError("The provider is rate limiting this request (HTTP 429). Try again soon.", 429) from None
        raise LimitsError(f"The provider answered HTTP {error.code}.", error.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise LimitsError("The provider could not be reached.") from None
    except ValueError:
        raise LimitsError("The provider returned an unreadable response.") from None


# ---------------------------------------------------------------------------------------------
# Window helpers (T3's makeUsageLimits, clampPercent and window kinds)
# ---------------------------------------------------------------------------------------------

KIND_ORDER = {"session": 0, "weekly": 1, "monthly": 2, "other": 3}


def clamp_percent(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0.0
    return max(0.0, min(100.0, float(value)))


def _iso_from_epoch(value) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_from_string(value) -> Optional[str]:
    parsed_ms = parse_timestamp_ms(value)
    if parsed_ms is None:
        return None
    return dt.datetime.fromtimestamp(parsed_ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _window(window_id: str, kind: str, label: str, used, duration_mins=None, resets_at=None) -> dict:
    out = {"id": window_id, "kind": kind, "label": label, "usedPercent": clamp_percent(used)}
    if duration_mins is not None:
        out["windowDurationMins"] = duration_mins
    if resets_at:
        out["resetsAt"] = resets_at
    return out


def _sorted(windows: List[dict]) -> List[dict]:
    return sorted(windows, key=lambda w: (KIND_ORDER.get(w["kind"], 3), w["id"]))


def _entry(provider: str, checked_at: str, windows: List[dict], plan: Optional[str] = None,
           unavailable: Optional[dict] = None) -> dict:
    out = {"provider": provider, "checkedAt": checked_at, "windows": _sorted(windows)}
    if plan:
        out["plan"] = plan
    if unavailable:
        out["unavailable"] = unavailable
    return out


def unavailable(provider: str, checked_at: str, reason: str, message: str) -> dict:
    return _entry(provider, checked_at, [], unavailable={"reason": reason, "message": message})


# ---------------------------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------------------------

def _percent_from_amounts(used, limit) -> Optional[float]:
    nums = [used, limit]
    if any(isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) for n in nums):
        return None
    if used < 0 or limit <= 0:
        return None
    return clamp_percent(used / limit * 100)


def _spend_percent(response: dict) -> Optional[float]:
    spend = response.get("spend")
    if isinstance(spend, dict) and spend.get("enabled") is True:
        used, limit = spend.get("used"), spend.get("limit")
        if isinstance(used, dict) and isinstance(limit, dict):
            ok = (
                isinstance(used.get("currency"), str)
                and used["currency"].strip()
                and used["currency"].strip() == str(limit.get("currency", "")).strip()
                and used.get("exponent") == limit.get("exponent")
            )
            if ok:
                percent = _percent_from_amounts(used.get("amount_minor"), limit.get("amount_minor"))
                if percent is not None:
                    return percent
    extra = response.get("extra_usage")
    if not isinstance(extra, dict) or extra.get("is_enabled") is not True:
        return None
    percent = _percent_from_amounts(extra.get("used_credits"), extra.get("monthly_limit"))
    if percent is not None:
        return percent
    util = extra.get("utilization")
    if isinstance(util, (int, float)) and not isinstance(util, bool) and math.isfinite(util) and util >= 0:
        return clamp_percent(util)
    return None


def claude_response_to_limits(response, checked_at: str) -> dict:
    """Map /api/oauth/usage to windows. Percentages are already 0-100."""
    if not isinstance(response, dict):
        return unavailable("claude", checked_at, "probeFailed", "Claude returned an unexpected response.")
    windows: List[dict] = []
    for window_id, label, duration in (("five_hour", "Session", SESSION_MINS), ("seven_day", "Weekly", WEEK_MINS)):
        entry = response.get(window_id)
        if isinstance(entry, dict) and isinstance(entry.get("utilization"), (int, float)) and not isinstance(entry.get("utilization"), bool):
            windows.append(_window(window_id, "session" if window_id == "five_hour" else "weekly", label,
                                   entry["utilization"], duration, _iso_from_string(entry.get("resets_at"))))
    # Model-scoped weekly limits (for example a model with its own weekly allowance).
    for limit in response.get("limits") or []:
        if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
            continue
        scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
        model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
        name = model.get("display_name")
        percent = limit.get("percent")
        if not isinstance(name, str) or isinstance(percent, bool) or not isinstance(percent, (int, float)):
            continue
        slug = "".join(ch if ch.isalnum() else "_" for ch in name.lower()).strip("_")
        windows.append(_window(f"seven_day_{slug}", "weekly", f"Weekly · {name}", percent, WEEK_MINS,
                               _iso_from_string(limit.get("resets_at"))))
    spend = _spend_percent(response)
    if spend is not None:
        windows.append(_window("monthly_spend", "monthly", "Monthly spend", spend))
    return _entry("claude", checked_at, windows, plan="Claude Subscription")


def _macos_keychain_credentials() -> Optional[dict]:
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def read_claude_token(env: Env) -> Optional[str]:
    """The Claude Code OAuth access token, held in memory only."""
    configured = env.get("CLAUDE_CONFIG_DIR")
    config_dir = configured or os.path.join(env.home, ".claude")
    path = os.path.join(config_dir, ".credentials.json")
    data = None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = None
    if data is None and sys.platform == "darwin":
        data = _macos_keychain_credentials()
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    return token.strip() if isinstance(token, str) and token.strip() else None


def fetch_claude_limits(env: Env, now_iso: str, get: Callable = http_get_json) -> Optional[dict]:
    token = read_claude_token(env)
    if token is None:
        return None  # not signed in to Claude Code on this machine
    headers = {
        "authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "user-agent": CLAUDE_USER_AGENT,
        "accept": "application/json",
    }
    try:
        body = get(CLAUDE_URL, headers)
    except LimitsError as error:
        return unavailable("claude", now_iso, "probeFailed", str(error))
    return claude_response_to_limits(body, now_iso)


# ---------------------------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------------------------

CODEX_PLANS = {
    "free": "ChatGPT Free Subscription",
    "go": "ChatGPT Go Subscription",
    "plus": "ChatGPT Plus Subscription",
    "pro": "ChatGPT Pro 200 Subscription",
    "prolite": "ChatGPT Pro 100 Subscription",
    "promax": "ChatGPT Pro 500 Subscription",
    "self_serve_business_prolite": "ChatGPT Business Premium Subscription",
    "team": "ChatGPT Business Subscription",
    "self_serve_business_usage_based": "ChatGPT Business Subscription",
    "business": "ChatGPT Business Subscription",
    "ent26": "ChatGPT Enterprise Subscription",
    "enterprise_cbp_automation": "ChatGPT Enterprise Subscription",
    "enterprise_cbp_usage_based": "ChatGPT Enterprise Subscription",
    "enterprise": "ChatGPT Enterprise Subscription",
    "edu": "ChatGPT Edu Subscription",
}


def _kind_for_duration(mins: float) -> str:
    if mins >= MONTH_MINS:
        return "monthly"
    if mins >= WEEK_MINS:
        return "weekly"
    return "session"


def _decode_jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        return data if isinstance(data, dict) else {}
    except (IndexError, ValueError, UnicodeError):
        return {}


def read_codex_auth(env: Env) -> Optional[Tuple[str, Optional[str], Optional[str]]]:
    """(access token, ChatGPT account id, plan type) from the Codex auth file, or None."""
    configured = env.get("CODEX_HOME")
    path = os.path.join(configured or os.path.join(env.home, ".codex"), "auth.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tokens, dict):
        return None
    access = tokens.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    account = tokens.get("account_id") if isinstance(tokens.get("account_id"), str) else None
    plan = None
    id_token = tokens.get("id_token")
    if isinstance(id_token, str):
        claims = _decode_jwt_claims(id_token)
        auth = claims.get("https://api.openai.com/auth")
        if isinstance(auth, dict):
            account = account or (auth.get("chatgpt_account_id") if isinstance(auth.get("chatgpt_account_id"), str) else None)
            plan = auth.get("chatgpt_plan_type") if isinstance(auth.get("chatgpt_plan_type"), str) else None
    return access.strip(), account, plan


def codex_response_to_limits(response, checked_at: str, fallback_plan: Optional[str] = None) -> dict:
    if not isinstance(response, dict):
        return unavailable("codex", checked_at, "probeFailed", "Codex returned an unexpected response.")
    plan_type = response.get("plan_type") if isinstance(response.get("plan_type"), str) else fallback_plan
    rate = response.get("rate_limit") if isinstance(response.get("rate_limit"), dict) else {}
    monthly_plan = plan_type in ("free", "go")
    windows: List[dict] = []
    for window_id, fallback in (("primary", MONTH_MINS if monthly_plan else SESSION_MINS), ("secondary", WEEK_MINS)):
        entry = rate.get(f"{window_id}_window")
        if not isinstance(entry, dict):
            continue
        used = entry.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
            continue
        seconds = entry.get("limit_window_seconds")
        duration = seconds / 60 if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0 else fallback
        kind = _kind_for_duration(duration)
        label = {"session": "Session", "weekly": "Weekly", "monthly": "Monthly"}[kind]
        windows.append(_window(window_id, kind, label, used, duration, _iso_from_epoch(entry.get("reset_at"))))
    return _entry("codex", checked_at, windows, plan=CODEX_PLANS.get(plan_type or ""))


def fetch_codex_limits(env: Env, now_iso: str, get: Callable = http_get_json) -> Optional[dict]:
    auth = read_codex_auth(env)
    if auth is None:
        return None  # not signed in to Codex with ChatGPT on this machine
    token, account, plan = auth
    headers = {
        "authorization": f"Bearer {token}",
        "user-agent": CODEX_USER_AGENT,
        "accept": "application/json",
    }
    if account:
        headers["chatgpt-account-id"] = account
    try:
        body = get(CODEX_URL, headers)
    except LimitsError as error:
        return unavailable("codex", now_iso, "probeFailed", str(error))
    return codex_response_to_limits(body, now_iso, plan)


# ---------------------------------------------------------------------------------------------
# OpenCode Go (T3's packages/provider-opencode/src/server/usageLimits.ts)
# ---------------------------------------------------------------------------------------------

def _clean_key(value) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _stored_opencode_key(database_path: str, integration_id: str) -> Optional[str]:
    """The active key OpenCode 2 stored for an integration, if it belongs to opencode.ai."""
    if not os.path.isfile(database_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True, timeout=0.1)
        try:
            row = conn.execute(
                "SELECT value FROM credential WHERE integration_id = ? AND active IS NOT 0 "
                "ORDER BY active DESC, time_created DESC, id DESC LIMIT 1",
                (integration_id,),
            ).fetchone()
        finally:
            conn.close()
        stored = json.loads(row[0]) if row and isinstance(row[0], str) else None
    except (sqlite3.Error, ValueError):
        return None
    if not isinstance(stored, dict) or stored.get("type") != "key":
        return None
    metadata = stored.get("metadata")
    server = metadata.get("server") if isinstance(metadata, dict) else None
    if isinstance(server, str) and server.rstrip("/") != OPENCODE_CONSOLE:
        return None  # a self-hosted console owns its own credentials
    return _clean_key(stored.get("key"))


def read_opencode_go_keys(env: Env) -> List[str]:
    """Candidate Go keys in T3's order: OpenCode 2's stored keys, then auth.json or the environment."""
    data_home = env.get("XDG_DATA_HOME") or os.path.join(env.home, ".local", "share")
    inline = env.get("OPENCODE_AUTH_CONTENT")
    contents = inline
    if not contents:
        try:
            with open(os.path.join(data_home, "opencode", "auth.json"), "r", encoding="utf-8") as handle:
                contents = handle.read()
        except OSError:
            contents = "{}"
    try:
        auth = json.loads(contents)
    except ValueError:
        auth = {}
    go = auth.get("opencode-go") if isinstance(auth, dict) else None
    go_key = _clean_key(go.get("key")) if isinstance(go, dict) and go.get("type") == "api" else None
    go_key = go_key or _clean_key(env.get("OPENCODE_API_KEY"))
    database_file = env.get("OPENCODE_DB") or "opencode.db"
    stored: List[Optional[str]] = []
    if not inline and database_file != ":memory:":
        database_path = os.path.join(data_home, "opencode", database_file)
        # OpenCode 2 imports auth.json once, so a replaced Go key only exists in the database.
        stored = [_stored_opencode_key(database_path, "opencode"), _stored_opencode_key(database_path, "opencode-go")]
    keys: List[str] = []
    for key in stored + [go_key]:
        if key and key not in keys:
            keys.append(key)
    return keys


def opencode_go_response_to_limits(response, checked_at: str) -> dict:
    usage = response.get("usage") if isinstance(response, dict) else None
    windows: List[dict] = []
    for name, window_id, kind, label, duration in (
        ("rolling", "go_rolling", "session", "Go · Session", SESSION_MINS),
        ("weekly", "go_weekly", "weekly", "Go · Weekly", WEEK_MINS),
        ("monthly", "go_monthly", "monthly", "Go · Monthly", None),
    ):
        entry = usage.get(name) if isinstance(usage, dict) else None
        percent = entry.get("percent") if isinstance(entry, dict) else None
        resets_at = _iso_from_string(entry.get("resetsAt")) if isinstance(entry, dict) else None
        if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not math.isfinite(percent) or not resets_at:
            return unavailable("opencode", checked_at, "probeFailed", "OpenCode Go could not read usage.")
        windows.append(_window(window_id, kind, label, percent, duration, resets_at))
    return _entry("opencode", checked_at, windows, plan="OpenCode Go")


def fetch_opencode_limits(env: Env, now_iso: str, get: Callable = http_get_json) -> Optional[dict]:
    keys = read_opencode_go_keys(env)
    if not keys:
        return None  # no OpenCode Go key on this machine
    body = None
    for key in keys:
        headers = {"authorization": f"Bearer {key}", "user-agent": OPENCODE_USER_AGENT, "accept": "application/json"}
        try:
            body = get(OPENCODE_GO_URL, headers)
            break
        except LimitsError as error:
            if error.status in (401, 403) and key != keys[-1]:
                continue  # T3 tries the next saved key after a rejected one
            if error.status == 403:
                return None  # a valid Zen key without a Go subscription
            return unavailable("opencode", now_iso, "probeFailed", str(error))
    return opencode_go_response_to_limits(body, now_iso)


# ---------------------------------------------------------------------------------------------
# Antigravity
# ---------------------------------------------------------------------------------------------

def _antigravity_windows(response) -> List[dict]:
    if not isinstance(response, dict) or response.get("status") != "SUCCESS":
        return []
    command = response.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []
    windows: List[dict] = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        group_name = group.get("name")
        if not isinstance(group_name, str):
            continue
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("id"), str):
                continue
            fraction = bucket.get("remaining_fraction")
            if (isinstance(fraction, bool) or not isinstance(fraction, (int, float))
                    or (isinstance(fraction, float) and not math.isfinite(fraction))):
                continue
            if bucket.get("window") == "5h":
                kind, label, duration = "session", "5-hour", SESSION_MINS
            elif bucket.get("window") == "weekly":
                kind, label, duration = "weekly", "Weekly", WEEK_MINS
            else:
                kind, label, duration = "other", bucket.get("name"), None
                if not isinstance(label, str):
                    label = bucket["id"]
            reset_ms = parse_timestamp_ms(bucket.get("reset_time"))
            resets_at = _iso_from_epoch(reset_ms / 1000) if reset_ms is not None else None
            used = (1 - max(0, min(1, fraction))) * 100
            windows.append(_window(bucket["id"], kind, f"{group_name} · {label}", used, duration, resets_at))
    return windows


def fetch_antigravity_limits(env: Env, now_iso: str, get: Callable = http_get_json, *,
                             run: Optional[Callable] = None) -> Optional[dict]:
    failed = unavailable("antigravity", now_iso, "probeFailed", "Could not read Antigravity limits.")
    try:
        agy = env.get("ANTIGRAVITY_BIN") or shutil.which("agy", path=env.environ.get("PATH", ""))
        if not agy:
            return None
        result = (run or subprocess.run)(
            [agy, "usage", "--json"], stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=20, check=False,
            env={**env.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
        )
        stderr = result.stderr.lower()
        if "please sign in" in stderr:
            return unavailable("antigravity", now_iso, "unsupported", "Sign in with Antigravity to see limits.")
        if 'unexpected argument "usage"' in stderr:
            return unavailable("antigravity", now_iso, "unsupported",
                               "Update Antigravity to 1.5.22 or newer to see limits.")
        if result.returncode != 0:
            return failed
        windows = _antigravity_windows(json.loads(result.stdout))
    except (OSError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError):
        return failed
    return _entry("antigravity", now_iso, windows) if windows else failed


# ---------------------------------------------------------------------------------------------
# Devin Cloud (Devin API v3 Enterprise ACU cycle limits)
# ---------------------------------------------------------------------------------------------

def _pick_devin_cycle(cycles_body, now_s: float) -> Optional[Tuple[int, int]]:
    if not isinstance(cycles_body, dict) or not isinstance(cycles_body.get("items"), list):
        return None
    valid: List[Tuple[int, int]] = []
    for item in cycles_body["items"]:
        if not isinstance(item, dict):
            continue
        after = finite_number(item.get("after"))
        before = finite_number(item.get("before"))
        if after is None or before is None or before <= after:
            continue
        valid.append((int(after), int(before)))
    if not valid:
        return None
    for after, before in valid:
        if after <= now_s < before:
            return after, before
    return max(valid, key=lambda pair: pair[1])


def _pick_devin_acu_limit(limits_body, org_id: str) -> Optional[float]:
    """Return the cycle ACU limit scoped to org_id, ignoring shared enterprise-wide caps."""
    if not isinstance(limits_body, dict) or not isinstance(limits_body.get("items"), list):
        return None
    for item in limits_body["items"]:
        if not isinstance(item, dict):
            continue
        cap = finite_number(item.get("cycle_acu_limit"))
        if cap is None or cap <= 0:
            continue
        if item.get("org_id") == org_id:
            return cap
    return None


def _sum_devin_daily_acus(daily_body) -> Optional[float]:
    if not isinstance(daily_body, dict):
        return None
    total = finite_number(daily_body.get("total_acus"))
    if total is not None and total >= 0:
        return total
    entries = daily_body.get("consumption_by_date")
    if not isinstance(entries, list):
        return None
    acc = 0.0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        val = finite_number(entry.get("acus"))
        if val is not None and val >= 0:
            acc += val
    return acc


def devin_responses_to_limits(cycles_body, limits_body, daily_body, org_id: str, checked_at: str) -> dict:
    """Combine Devin Enterprise cycles, ACU limits and daily consumption into a limits entry."""
    now_ms = parse_timestamp_ms(checked_at)
    now_s = (now_ms / 1000.0) if now_ms is not None else 0.0
    cycle = _pick_devin_cycle(cycles_body, now_s)
    if cycle is None:
        return unavailable("devin", checked_at, "unsupported", "No active Devin billing cycle was reported.")
    cap = _pick_devin_acu_limit(limits_body, org_id)
    if cap is None:
        return unavailable("devin", checked_at, "unsupported",
                           "No Devin cycle ACU limit is configured for this organization.")
    used = _sum_devin_daily_acus(daily_body)
    if used is None:
        return unavailable("devin", checked_at, "probeFailed", "Devin returned an unexpected consumption response.")
    percent = _percent_from_amounts(used, cap)
    if percent is None:
        return unavailable("devin", checked_at, "probeFailed", "Devin returned an unreadable ACU limit.")
    after, before = cycle
    duration_mins = (before - after) / 60
    resets_at = _iso_from_epoch(before)
    windows = [_window("cycle_acu", "monthly", "Cycle ACUs", percent, duration_mins, resets_at)]
    return _entry("devin", checked_at, windows, plan="Devin Enterprise")


def _weekly_window_bounds(now_iso: str) -> Tuple[int, int]:
    """Current UTC calendar week [Monday 00:00Z, next Monday 00:00Z) in epoch seconds."""
    now_ms = parse_timestamp_ms(now_iso)
    now_dt = dt.datetime.fromtimestamp((now_ms or 0) / 1000.0, tz=dt.timezone.utc)
    week_start = (now_dt - dt.timedelta(days=now_dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    week_end = week_start + dt.timedelta(days=7)
    return int(week_start.timestamp()), int(week_end.timestamp())


def _devin_weekly_fallback(
    config: DevinConfig,
    org_id: str,
    headers: Dict[str, str],
    now_iso: str,
    weekly_acu_limit: float,
    get: Callable,
) -> dict:
    """Compute a weekly ACU window from session ACUs against operator-configured DEVIN_WEEKLY_ACU_LIMIT."""
    week_start_s, week_end_s = _weekly_window_bounds(now_iso)
    week_start_ms = week_start_s * 1000
    try:
        items, truncated = devin_fetch_sessions_pages(
            config.base_url, org_id, headers, week_start_ms, get=get
        )
    except (LimitsError, DevinApiError) as error:
        return unavailable("devin", now_iso, "probeFailed", str(error))
    if truncated:
        return unavailable(
            "devin",
            now_iso,
            "probeFailed",
            "Session list exceeded pagination cap for weekly ACU budget calculation.",
        )

    used = 0.0
    seen_sessions = set()
    for item in items:
        parsed, _bad = devin_parse_session_item(item, config.acu_usd_rate)
        if parsed is None:
            continue
        ts_ms, _model, session_key, acus, _od = parsed
        if ts_ms < week_start_ms:
            continue
        if session_key:
            if session_key in seen_sessions:
                continue
            seen_sessions.add(session_key)
        used += acus

    percent = _percent_from_amounts(used, weekly_acu_limit)
    if percent is None:
        return unavailable("devin", now_iso, "probeFailed", "DEVIN_WEEKLY_ACU_LIMIT must be a positive number.")
    windows = [
        _window("weekly_acu", "weekly", "Weekly ACUs", percent, 7 * 24 * 60, _iso_from_epoch(week_end_s))
    ]
    return _entry("devin", now_iso, windows, plan="Devin Cloud (configured weekly budget)")


def _devin_weekly_fallback_from_env(
    env: Env,
    config: DevinConfig,
    org_id: str,
    headers: Dict[str, str],
    now_iso: str,
    get: Callable,
    default_entry: dict,
) -> dict:
    raw_weekly = env.get("DEVIN_WEEKLY_ACU_LIMIT")
    if not raw_weekly:
        return default_entry
    try:
        weekly_limit = devin_parse_positive_float(raw_weekly, "DEVIN_WEEKLY_ACU_LIMIT")
    except DevinApiError as error:
        return unavailable("devin", now_iso, "probeFailed", str(error))
    if weekly_limit is None:
        return default_entry
    return _devin_weekly_fallback(config, org_id, headers, now_iso, weekly_limit, get)


def fetch_devin_limits(env: Env, now_iso: str, get: Callable = http_get_json) -> Optional[dict]:
    """Read Devin Enterprise cycle ACU limits, or fall back to DEVIN_WEEKLY_ACU_LIMIT on self-serve/Teams."""
    try:
        config = read_devin_config(env)
    except DevinApiError as error:
        return unavailable("devin", now_iso, "probeFailed", str(error))
    if config is None:
        return None  # Devin Cloud not configured on this machine

    headers = devin_auth_headers(config.api_key)
    org_id = config.org_id
    try:
        if not org_id:
            self_body = get(f"{config.base_url}/v3/self", headers)
            raw_org = self_body.get("org_id") if isinstance(self_body, dict) else None
            if not isinstance(raw_org, str) or not raw_org.strip():
                return unavailable("devin", now_iso, "probeFailed",
                                   "DEVIN_ORG_ID is required (GET /v3/self did not return an org_id).")
            org_id = validate_org_id(raw_org)
    except (LimitsError, DevinApiError) as error:
        return unavailable("devin", now_iso, "probeFailed", str(error))

    try:
        cycles_body = get(f"{config.base_url}/v3/enterprise/consumption/cycles?first=20", headers)
        limits_body = get(f"{config.base_url}/v3/enterprise/consumption/acu-limits/devin?first=200", headers)
        now_ms = parse_timestamp_ms(now_iso)
        cycle = _pick_devin_cycle(cycles_body, (now_ms / 1000.0) if now_ms is not None else 0.0)
        if cycle is None:
            return _devin_weekly_fallback_from_env(
                env,
                config,
                org_id,
                headers,
                now_iso,
                get,
                unavailable("devin", now_iso, "unsupported", "No active Devin billing cycle was reported."),
            )
        daily_body = get(
            f"{config.base_url}/v3/organizations/{org_id}/consumption/daily"
            f"?time_after={cycle[0]}&time_before={cycle[1]}",
            headers,
        )
    except (LimitsError, DevinApiError) as error:
        if error.status == 403:
            return _devin_weekly_fallback_from_env(
                env,
                config,
                org_id,
                headers,
                now_iso,
                get,
                unavailable(
                    "devin",
                    now_iso,
                    "unsupported",
                    "Devin API v3 ACU limits require an Enterprise plan with ViewAccountConsumption. "
                    "On self-serve or Teams plans, set DEVIN_WEEKLY_ACU_LIMIT or check Devin Settings > Usage & limits.",
                ),
            )
        return unavailable("devin", now_iso, "probeFailed", str(error))
    entry = devin_responses_to_limits(cycles_body, limits_body, daily_body, org_id, now_iso)
    if not entry.get("windows") and (entry.get("unavailable") or {}).get("reason") == "unsupported":
        return _devin_weekly_fallback_from_env(env, config, org_id, headers, now_iso, get, entry)
    return entry


def fetch_limits(env: Env, now_iso: str, get: Callable = http_get_json) -> List[dict]:
    """Limits for every provider that has a saved login on this machine."""
    out = []
    for fetch in (
        fetch_claude_limits,
        fetch_codex_limits,
        fetch_opencode_limits,
        fetch_antigravity_limits,
        fetch_devin_limits,
    ):
        result = fetch(env, now_iso, get)
        if result is not None:
            out.append(result)
    return out
