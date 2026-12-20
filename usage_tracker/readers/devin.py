"""Devin Cloud usage reader (Devin API v3 organization sessions and consumption).

Reads organization-scoped Devin Cloud usage from https://api.devin.ai/v3/organizations/{org_id}/sessions
(available on Teams, self-serve and Enterprise plans with the ViewOrgSessions permission).

Devin API v3 reports Agent Compute Units (ACUs) and, on Teams plans, per-session USD overage spend
(`on_demand_usage`). It does not expose raw LLM token counts, underlying model names, or a
universal ACU-to-USD price. Accordingly:
- Token fields are always 0 (never fabricated).
- Model names reflect `devin_mode` (e.g. `devin-normal`, `devin-ultra`, `devin-lite`, or
  `devin-cloud` when absent).
- Cost is `unpriced` by default unless `on_demand_usage > 0` (Teams overage reported by the API)
  or the operator explicitly configures `DEVIN_ACU_USD_RATE`.

Credentials (`DEVIN_API_KEY`, or optional 1Password CLI reference `DEVIN_API_KEY_OP_REF`) are read
into memory only, sent only over HTTPS to the configured Devin API host with proxies ignored and
redirects refused, and never written to output, caches, logs or error messages.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from ..model import Record, finite_number, parse_timestamp_ms
from ..pricing import cache_dir
from ..transcripts import FileScan, SourceScan
from . import Env

DEFAULT_BASE_URL = "https://api.devin.ai"
DEVIN_USER_AGENT = "usage-tracker"
TIMEOUT_S = 15
PAGE_SIZE = 100
MAX_PAGES = 50
DEFAULT_CACHE_MAX_AGE_MINUTES = 15.0

ORG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_MODE_SANITIZE_RE = re.compile(r"[^a-z0-9_-]+")

_PRODUCT_MODELS = {
    "devin": "devin-cloud",
    "automation": "devin-automation",
    "cascade": "devin-cascade",
    "terminal": "devin-terminal",
    "review": "devin-review",
}


class DevinApiError(Exception):
    """A failure whose message is safe to show: it never contains credentials or response bodies."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class DevinConfig(NamedTuple):
    api_key: str
    org_id: Optional[str]
    base_url: str
    acu_usd_rate: Optional[float]
    cache_max_age_minutes: float
    weekly_acu_limit: Optional[float] = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward a bearer token to another host
        return None


# Ignore proxy env vars so a TLS-terminating proxy never sees the bearer token.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def validate_base_url(raw: str) -> str:
    """Validate an HTTPS base URL for Devin API requests."""
    text = (raw or "").strip().rstrip("/")
    if not text:
        return DEFAULT_BASE_URL
    try:
        parsed = urllib.parse.urlsplit(text)
        hostname = parsed.hostname
    except ValueError:
        raise DevinApiError("DEVIN_API_BASE_URL must be an https:// URL with a valid host.") from None
    if parsed.scheme != "https" or not hostname:
        raise DevinApiError("DEVIN_API_BASE_URL must be an https:// URL with a valid host.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise DevinApiError("DEVIN_API_BASE_URL must not contain credentials, query strings or fragments.")
    return text


def validate_org_id(raw: str) -> str:
    value = (raw or "").strip()
    if not value or not ORG_ID_RE.fullmatch(value):
        raise DevinApiError("DEVIN_ORG_ID contains invalid characters.")
    return value


def http_get_json(url: str, headers: Dict[str, str]) -> dict:
    """GET JSON over HTTPS. Raises DevinApiError with a credential-free message."""
    if not url.startswith("https://"):
        raise DevinApiError("Refusing to send Devin credentials over a non-HTTPS connection.")
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _opener.open(request, timeout=TIMEOUT_S) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise DevinApiError(
                f"Devin API rejected the credential or lacked permission (HTTP {error.code}).",
                error.code,
            ) from None
        if error.code == 429:
            raise DevinApiError("Devin API is rate limiting requests (HTTP 429). Try again soon.", 429) from None
        raise DevinApiError(f"Devin API answered HTTP {error.code}.", error.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DevinApiError("Devin API could not be reached.") from None
    except ValueError:
        raise DevinApiError("Devin API returned an unreadable response.") from None
    if not isinstance(data, dict):
        raise DevinApiError("Devin API returned an unexpected response.")
    return data


def _read_op_secret(ref: str, env: Env, run_op: Optional[Callable] = None) -> str:
    """Read an optional 1Password secret reference (`op://vault/item/field`) into memory only."""
    cleaned = ref.strip()
    if not cleaned.startswith("op://") or any(ch.isspace() for ch in cleaned):
        raise DevinApiError("DEVIN_API_KEY_OP_REF must be a valid op:// reference.")
    op_bin = shutil.which("op", path=env.environ.get("PATH", ""))
    if not op_bin and run_op is None:
        raise DevinApiError("DEVIN_API_KEY_OP_REF is set, but the 1Password CLI (`op`) was not found.")
    runner = run_op or subprocess.run
    try:
        result = runner(
            [op_bin or "op", "read", cleaned],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise DevinApiError("Could not read Devin API key from 1Password CLI.") from None
    token = (result.stdout or "").strip() if result.returncode == 0 else ""
    if not token:
        raise DevinApiError("Could not read Devin API key from 1Password CLI.")
    return token


def _parse_optional_positive_float(raw: str, name: str) -> Optional[float]:
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise DevinApiError(f"{name} must be a positive number.") from None
    if not math.isfinite(value) or value <= 0:
        raise DevinApiError(f"{name} must be a positive number.")
    return value


def _parse_cache_max_age(raw: str) -> float:
    if not raw:
        return DEFAULT_CACHE_MAX_AGE_MINUTES
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CACHE_MAX_AGE_MINUTES
    if not math.isfinite(value) or value < 0:
        return DEFAULT_CACHE_MAX_AGE_MINUTES
    return value


def read_devin_config(env: Env, *, run_op: Optional[Callable] = None) -> Optional[DevinConfig]:
    """Read Devin Cloud config from environment variables. Returns None when unconfigured."""
    api_key = env.get("DEVIN_API_KEY")
    if not api_key:
        op_ref = env.get("DEVIN_API_KEY_OP_REF")
        if not op_ref:
            return None
        api_key = _read_op_secret(op_ref, env, run_op=run_op)
    raw_org = env.get("DEVIN_ORG_ID")
    org_id = validate_org_id(raw_org) if raw_org else None
    base_url = validate_base_url(env.get("DEVIN_API_BASE_URL"))
    acu_usd_rate = _parse_optional_positive_float(env.get("DEVIN_ACU_USD_RATE"), "DEVIN_ACU_USD_RATE")
    weekly_acu_limit = _parse_optional_positive_float(env.get("DEVIN_WEEKLY_ACU_LIMIT"), "DEVIN_WEEKLY_ACU_LIMIT")
    cache_max_age = _parse_cache_max_age(env.get("DEVIN_USAGE_CACHE_MAX_AGE_MINUTES"))
    return DevinConfig(api_key, org_id, base_url, acu_usd_rate, cache_max_age, weekly_acu_limit)


def auth_headers(api_key: str) -> Dict[str, str]:
    return {
        "authorization": f"Bearer {api_key}",
        "user-agent": DEVIN_USER_AGENT,
        "accept": "application/json",
    }


def resolve_org_id(config: DevinConfig, headers: Dict[str, str], get: Callable = http_get_json) -> str:
    """Return configured org_id, or discover it via GET /v3/self for org-scoped service users."""
    if config.org_id:
        return config.org_id
    body = get(f"{config.base_url}/v3/self", headers)
    org_id = body.get("org_id") if isinstance(body, dict) else None
    if not isinstance(org_id, str) or not org_id.strip():
        raise DevinApiError("DEVIN_ORG_ID is required (GET /v3/self did not return an org_id).")
    return validate_org_id(org_id)


def _timestamp_ms(value) -> Optional[int]:
    if isinstance(value, str):
        return parse_timestamp_ms(value)
    num = finite_number(value)
    if num is None or num <= 0:
        return None
    return int(num if num > 1e12 else num * 1000)


def _model_for_mode(mode) -> str:
    if not isinstance(mode, str) or not mode.strip():
        return "devin-cloud"
    slug = _MODE_SANITIZE_RE.sub("-", mode.strip().lower()).strip("-")
    return f"devin-{slug}" if slug else "devin-cloud"


def _session_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]


def _record_from_values(
    ts_ms: int,
    model: str,
    session_key: str,
    acus: float,
    on_demand_usd: Optional[float],
    acu_usd_rate: Optional[float],
) -> Record:
    reported_cost: Optional[float] = None
    if acu_usd_rate is not None and acus > 0:
        reported_cost = acus * acu_usd_rate
    elif on_demand_usd is not None and on_demand_usd > 0:
        reported_cost = on_demand_usd
    dedupe = f"devin:{session_key}" if session_key else None
    return Record(
        "devin",
        ts_ms,
        model,
        None,
        session_key,
        0,
        0,
        0,
        0,
        0,
        reported_cost,
        "standard",
        dedupe,
        acus,
    )


def parse_session_item(
    item,
    acu_usd_rate: Optional[float] = None,
) -> Tuple[Optional[Tuple[int, str, str, float, Optional[float]]], bool]:
    """Parse one item from GET /v3/organizations/{org_id}/sessions.

    Returns (compact_tuple_or_None, malformed).
    """
    if not isinstance(item, dict):
        return None, True
    ts_ms = _timestamp_ms(item.get("updated_at"))
    if ts_ms is None:
        ts_ms = _timestamp_ms(item.get("created_at"))
    if ts_ms is None:
        return None, True

    raw_acus = item.get("acus_consumed")
    if raw_acus is None:
        acus = 0.0
    else:
        parsed_acus = finite_number(raw_acus)
        if parsed_acus is None or parsed_acus < 0:
            return None, True
        acus = parsed_acus

    raw_on_demand = item.get("on_demand_usage")
    on_demand_usd: Optional[float] = None
    if raw_on_demand is not None:
        parsed_od = finite_number(raw_on_demand)
        if parsed_od is None or parsed_od < 0:
            return None, True
        on_demand_usd = parsed_od

    if acus <= 0 and (on_demand_usd is None or on_demand_usd <= 0):
        return None, False

    raw_sid = item.get("session_id")
    session_key = _session_hash(raw_sid.strip()) if isinstance(raw_sid, str) and raw_sid.strip() else ""
    model = _model_for_mode(item.get("devin_mode"))
    return (ts_ms, model, session_key, acus, on_demand_usd), False


def parse_daily_consumption(document, acu_usd_rate: Optional[float] = None) -> Tuple[List[Record], int]:
    """Parse GET /v3/organizations/{org_id}/consumption/daily (Enterprise plan) into records."""
    if not isinstance(document, dict) or not isinstance(document.get("consumption_by_date"), list):
        return [], 1
    records: List[Record] = []
    malformed = 0
    for entry in document["consumption_by_date"]:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        ts_ms = _timestamp_ms(entry.get("date"))
        if ts_ms is None:
            malformed += 1
            continue
        by_product = entry.get("acus_by_product")
        emitted = False
        if isinstance(by_product, dict):
            for product, model_name in _PRODUCT_MODELS.items():
                raw = by_product.get(product)
                if raw is None:
                    continue
                val = finite_number(raw)
                if val is None or val < 0:
                    malformed += 1
                    continue
                if val > 0:
                    emitted = True
                    records.append(
                        _record_from_values(ts_ms, model_name, "", val, None, acu_usd_rate)
                    )
        if not emitted:
            total = finite_number(entry.get("acus"))
            if total is None or total < 0:
                malformed += 1
                continue
            if total > 0:
                records.append(_record_from_values(ts_ms, "devin-cloud", "", total, None, acu_usd_rate))
    return records, malformed


def fetch_sessions_pages(
    base_url: str,
    org_id: str,
    headers: Dict[str, str],
    window_start_ms: float,
    get: Callable = http_get_json,
    max_pages: int = MAX_PAGES,
) -> Tuple[List[dict], bool]:
    """Cursor-paginate GET /v3/organizations/{org_id}/sessions bounded by window_start_ms and max_pages."""
    since_s = max(0, int(window_start_ms // 1000))
    items: List[dict] = []
    cursor: Optional[str] = None
    seen_cursors = set()
    truncated = False

    for _page in range(max_pages):
        params = {"first": str(PAGE_SIZE), "updated_after": str(since_s)}
        if cursor:
            params["after"] = cursor
        query = urllib.parse.urlencode(params)
        url = f"{base_url}/v3/organizations/{org_id}/sessions?{query}"
        body = get(url, headers)
        if not isinstance(body, dict):
            raise DevinApiError("Devin API returned an unexpected sessions payload.")
        page_items = body.get("items")
        if not isinstance(page_items, list):
            raise DevinApiError("Devin API returned an unexpected sessions payload.")
        items.extend(page_items)
        has_next = body.get("has_next_page") is True
        next_cursor = body.get("end_cursor")
        if not has_next or not isinstance(next_cursor, str) or not next_cursor:
            return items, False
        if next_cursor in seen_cursors:
            truncated = True
            return items, truncated
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return items, True


def usage_cache_path() -> str:
    return os.path.join(cache_dir(), "devin-usage.json")


def _cache_key(base_url: str, org_id: str) -> str:
    return hashlib.sha256(f"{base_url}\0{org_id}".encode("utf-8")).hexdigest()[:24]


def _read_usage_cache(
    path: str,
    key: str,
    window_start_ms: float,
    now_ms: int,
    max_age_ms: int,
) -> Optional[Tuple[List[tuple], int, bool]]:
    if max_age_ms <= 0:
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
        if not isinstance(doc, dict) or doc.get("cacheKey") != key:
            return None
        fetched = int(doc["fetchedAtMs"])
        cached_since = float(doc["windowStartMs"])
        if not 0 <= now_ms - fetched <= max_age_ms:
            return None
        if cached_since > window_start_ms:
            return None
        rows = doc["rows"]
        if not isinstance(rows, list):
            return None
        parsed_rows = [
            (int(r[0]), str(r[1]), str(r[2]), float(r[3]), None if r[4] is None else float(r[4]))
            for r in rows
            if isinstance(r, list) and len(r) == 5
        ]
        return parsed_rows, int(doc.get("malformed", 0)), bool(doc.get("truncated", False))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_usage_cache(
    path: str,
    key: str,
    window_start_ms: float,
    now_ms: int,
    rows: List[tuple],
    malformed: int,
    truncated: bool,
) -> None:
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".devin-usage-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "cacheKey": key,
                        "fetchedAtMs": now_ms,
                        "windowStartMs": window_start_ms,
                        "malformed": malformed,
                        "truncated": truncated,
                        "rows": [list(row) for row in rows],
                    },
                    handle,
                    separators=(",", ":"),
                )
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass  # Without a cache the next run simply asks the API again.


def _host_label(base_url: str) -> str:
    return urllib.parse.urlsplit(base_url).hostname or "api.devin.ai"


def scan(
    env: Env,
    window_start_ms: float,
    cache=None,
    *,
    get: Callable = http_get_json,
    now_ms: Optional[int] = None,
    cache_path: Optional[str] = None,
    run_op: Optional[Callable] = None,
) -> List[SourceScan]:
    """Fetch Devin Cloud org sessions for the window, or silently skip when unconfigured."""
    try:
        config = read_devin_config(env, run_op=run_op)
    except DevinApiError as error:
        return [SourceScan("devin", "api.devin.ai", [], "failed", str(error))]
    if config is None:
        return [
            SourceScan(
                "devin",
                "api.devin.ai",
                None,
                "missing",
                "Devin Cloud not configured (set DEVIN_API_KEY).",
            )
        ]

    host = _host_label(config.base_url)
    headers = auth_headers(config.api_key)
    now = int(time.time() * 1000) if now_ms is None else now_ms

    try:
        org_id = resolve_org_id(config, headers, get)
    except DevinApiError as error:
        return [SourceScan("devin", host, [], "failed", str(error))]

    cpath = cache_path or usage_cache_path()
    ckey = _cache_key(config.base_url, org_id)
    max_age_ms = int(config.cache_max_age_minutes * 60_000) if cache is not None else 0

    cached = _read_usage_cache(cpath, ckey, window_start_ms, now, max_age_ms)
    if cached is not None:
        rows, malformed, truncated = cached
    else:
        try:
            items, truncated = fetch_sessions_pages(config.base_url, org_id, headers, window_start_ms, get)
        except DevinApiError as error:
            return [SourceScan("devin", host, [], "failed", str(error))]
        rows = []
        malformed = 0
        for item in items:
            parsed, bad = parse_session_item(item, config.acu_usd_rate)
            if bad:
                malformed += 1
            elif parsed is not None:
                rows.append(parsed)
        if cache is not None and config.cache_max_age_minutes > 0:
            _write_usage_cache(cpath, ckey, window_start_ms, now, rows, malformed, truncated)

    records = [
        _record_from_values(ts_ms, model, session_key, acus, on_demand_usd, config.acu_usd_rate)
        for ts_ms, model, session_key, acus, on_demand_usd in rows
    ]
    status = "partial" if truncated else "ok"
    message = (
        f"Devin session list reached the {MAX_PAGES * PAGE_SIZE} session cap; older sessions in the window may be omitted."
        if truncated
        else None
    )
    return [SourceScan("devin", host, [FileScan(f"{host}/v3/organizations/sessions", records, malformed)], status, message)]
