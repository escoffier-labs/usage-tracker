"""Tests for Devin Cloud usage reader and Enterprise ACU limits, with HTTP mocked."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import NOW_MS, load_rates_document
from usage_tracker import export, limits
from usage_tracker.aggregate import Aggregator, make_local_fn
from usage_tracker.readers import Env
from usage_tracker.readers import devin

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SECRET = "cog_SYNTHETIC_TOKEN_DO_NOT_LEAK_123456"  # secret-scan: allow
ORG_ID = "org-example123"
NOW_ISO = "2026-11-18T12:00:00Z"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_unconfigured_devin_is_silently_skipped_with_no_http(tmp_path):
    env = Env({}, str(tmp_path))
    scans = devin.scan(env, 0, get=lambda u, h: pytest.fail("no HTTP expected"))
    assert len(scans) == 1
    assert scans[0].provider == "devin"
    assert scans[0].status == "missing"
    assert scans[0].files is None


def test_sessions_pagination_parsing_and_aggregation(tmp_path):
    page1 = load_fixture("devin-sessions-page1.json")
    page2 = load_fixture("devin-sessions-page2.json")
    calls = []

    def fake_get(url, headers):
        calls.append((url, dict(headers)))
        if "after=cursor-page-2" in url:
            return page2
        return page1

    env = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    scans = devin.scan(
        env,
        window_start_ms=1794800000 * 1000,
        cache=object(),
        get=fake_get,
        now_ms=NOW_MS,
        cache_path=str(tmp_path / "devin-usage.json"),
    )
    assert len(calls) == 2
    assert calls[0][0].startswith(f"https://api.devin.ai/v3/organizations/{ORG_ID}/sessions?")
    assert calls[0][1]["authorization"] == f"Bearer {SECRET}"

    assert len(scans) == 1
    src = scans[0]
    assert src.status == "ok" and src.files is not None and len(src.files) == 1
    recs = src.files[0].records
    # synth004 has 0 ACUs and no on_demand_usage, so 3 active sessions are emitted.
    assert len(recs) == 3
    assert [r.model for r in recs] == ["devin-normal", "devin-ultra", "devin-cloud"]
    assert [r.acus for r in recs] == [2.5, 4.0, 1.25]
    # Tokens are never fabricated.
    assert all(r.uncached == 0 and r.cached == 0 and r.cache_write == 0 and r.output == 0 for r in recs)
    # synth001 and synth003 have no USD cost -> unpriced; synth002 has Teams on_demand_usage=8.5.
    assert [r.reported_cost for r in recs] == [None, 8.5, None]

    # Aggregate into daily and hourly buckets.
    agg = Aggregator({}, make_local_fn("UTC"), "2026-11-16", "2026-11-18", NOW_MS - 72 * 3_600_000)
    for rec in recs:
        agg.add(rec)
    daily, hourly = agg.finish()
    by_model = {b["model"]: b for b in daily}
    assert by_model["devin-normal"]["costSource"] == "unpriced"
    assert by_model["devin-normal"]["costUsd"] == 0.0
    assert by_model["devin-normal"]["acus"] == 2.5
    assert by_model["devin-ultra"]["costSource"] == "providerReported"
    assert by_model["devin-ultra"]["costUsd"] == 8.5
    assert by_model["devin-ultra"]["acus"] == 4.0
    assert by_model["devin-cloud"]["acus"] == 1.25
    assert len(hourly) == 3
    # Raw session IDs and credentials never leak into buckets or cache.
    serialized = json.dumps({"daily": daily, "hourly": hourly})
    assert SECRET not in serialized
    assert "devin-synth001" not in serialized
    cache_text = (tmp_path / "devin-usage.json").read_text(encoding="utf-8")
    assert SECRET not in cache_text
    assert ORG_ID not in cache_text
    assert "devin-synth001" not in cache_text
    assert oct(os.stat(tmp_path / "devin-usage.json").st_mode & 0o777) == "0o600"


def test_operator_acu_usd_rate_prices_acus_explicitly(tmp_path):
    page2 = load_fixture("devin-sessions-page2.json")
    env = Env(
        {"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID, "DEVIN_ACU_USD_RATE": "2.0"},
        str(tmp_path),
    )
    scans = devin.scan(env, 0, cache=None, get=lambda u, h: page2, now_ms=NOW_MS)
    recs = scans[0].files[0].records
    assert len(recs) == 1
    assert recs[0].acus == 1.25
    assert recs[0].reported_cost == pytest.approx(2.5)


def test_org_id_discovered_via_v3_self_when_omitted(tmp_path):
    page2 = load_fixture("devin-sessions-page2.json")
    urls = []

    def fake_get(url, headers):
        urls.append(url)
        if url.endswith("/v3/self"):
            return {"principal_type": "service_user", "service_user_id": "su-1", "org_id": ORG_ID}
        return page2

    env = Env({"DEVIN_API_KEY": SECRET}, str(tmp_path))
    scans = devin.scan(env, 0, cache=None, get=fake_get, now_ms=NOW_MS)
    assert urls[0] == "https://api.devin.ai/v3/self"
    assert f"/v3/organizations/{ORG_ID}/sessions?" in urls[1]
    assert scans[0].status == "ok"


def test_usage_cache_reused_within_ttl_and_bypassed_without_cache(tmp_path):
    page2 = load_fixture("devin-sessions-page2.json")
    calls = 0

    def fake_get(url, headers):
        nonlocal calls
        calls += 1
        return page2

    env = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    cpath = str(tmp_path / "devin-usage.json")
    devin.scan(env, 1000, cache=object(), get=fake_get, now_ms=NOW_MS, cache_path=cpath)
    assert calls == 1
    # Within 15 min TTL: reused, 0 extra HTTP requests.
    devin.scan(env, 1000, cache=object(), get=fake_get, now_ms=NOW_MS + 5 * 60_000, cache_path=cpath)
    assert calls == 1
    # --no-cache (cache=None): bypasses cache.
    devin.scan(env, 1000, cache=None, get=fake_get, now_ms=NOW_MS + 5 * 60_000, cache_path=cpath)
    assert calls == 2


def test_api_failure_returns_failed_source_without_leaking_credentials(tmp_path):
    def boom(url, headers):
        raise devin.DevinApiError("Devin API rejected the credential or lacked permission (HTTP 401).", 401)

    env = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    scans = devin.scan(env, 0, cache=None, get=boom, now_ms=NOW_MS)
    assert scans[0].status == "failed"
    assert "401" in scans[0].message
    assert SECRET not in scans[0].message


def test_invalid_config_values_rejected_cleanly(tmp_path):
    bad_url = Env({"DEVIN_API_KEY": SECRET, "DEVIN_API_BASE_URL": "http://api.devin.ai"}, str(tmp_path))
    assert devin.scan(bad_url, 0)[0].status == "failed"

    malformed_url = Env({"DEVIN_API_KEY": SECRET, "DEVIN_API_BASE_URL": "https://[bad"}, str(tmp_path))
    assert devin.scan(malformed_url, 0)[0].status == "failed"
    lim = limits.fetch_devin_limits(malformed_url, NOW_ISO, lambda u, h: pytest.fail("no HTTP expected"))
    assert lim is not None and lim["unavailable"]["reason"] == "probeFailed"

    bad_org = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": "../other"}, str(tmp_path))
    assert devin.scan(bad_org, 0)[0].status == "failed"

    bad_rate = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID, "DEVIN_ACU_USD_RATE": "-1"}, str(tmp_path))
    assert devin.scan(bad_rate, 0)[0].status == "failed"


def test_optional_1password_ref_reads_key_in_memory_only(tmp_path):
    page2 = load_fixture("devin-sessions-page2.json")
    seen_auth = []

    def fake_op(cmd, **_kwargs):
        assert cmd[-2:] == ["read", "op://Vault/Devin/api_key"]
        return SimpleNamespace(returncode=0, stdout=SECRET + "\n", stderr="")

    def fake_get(url, headers):
        seen_auth.append(headers["authorization"])
        return page2

    env = Env({"DEVIN_API_KEY_OP_REF": "op://Vault/Devin/api_key", "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    scans = devin.scan(env, 0, cache=None, get=fake_get, run_op=fake_op, now_ms=NOW_MS)
    assert scans[0].status == "ok"
    assert seen_auth == [f"Bearer {SECRET}"]

    bad_ref = Env({"DEVIN_API_KEY_OP_REF": "https://not-op"}, str(tmp_path))
    assert devin.scan(bad_ref, 0, run_op=fake_op)[0].status == "failed"


def test_malformed_session_items_and_repeated_cursor_mark_partial(tmp_path):
    body = {
        "items": [
            "not-a-dict",
            {"session_id": "s1", "updated_at": 1794920400, "acus_consumed": -5},
            {"session_id": "s2", "updated_at": 1794920400, "acus_consumed": 1.5},
        ],
        "has_next_page": True,
        "end_cursor": "stuck-cursor",
    }
    env = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    scans = devin.scan(env, 0, cache=None, get=lambda u, h: body, now_ms=NOW_MS)
    assert scans[0].status == "partial"
    assert scans[0].files[0].malformed == 4  # 2 bad items * 2 pages before stuck cursor stopped
    assert len(scans[0].files[0].records) == 2


def test_parse_daily_consumption_enterprise_fixture():
    doc = load_fixture("devin-daily-consumption.json")
    recs, malformed = devin.parse_daily_consumption(doc)
    assert malformed == 0
    models = [(r.model, r.acus) for r in recs]
    assert models == [
        ("devin-cloud", 8.0),
        ("devin-automation", 2.5),
        ("devin-terminal", 0.5),
        ("devin-review", 1.5),
        ("devin-cloud", 4.0),
    ]
    assert all(r.reported_cost is None and r.uncached == 0 for r in recs)


def test_devin_limits_enterprise_cycle_and_stale_carryover(tmp_path):
    cycles = {"items": [{"after": 1793491200, "before": 1796083200}]}
    acu_limits = {"items": [{"cycle_acu_limit": 100, "scope": "org", "org_id": ORG_ID}]}
    daily = load_fixture("devin-daily-consumption.json")  # total_acus = 16.5

    def ok_get(url, headers):
        assert headers["authorization"] == f"Bearer {SECRET}"
        if "/consumption/cycles" in url:
            return cycles
        if "/acu-limits/devin" in url:
            return acu_limits
        if f"/organizations/{ORG_ID}/consumption/daily" in url:
            return daily
        pytest.fail(f"unexpected url: {url}")

    env = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    entry = limits.fetch_devin_limits(env, NOW_ISO, ok_get)
    assert entry is not None
    assert entry["provider"] == "devin"
    assert entry["plan"] == "Devin Enterprise"
    assert len(entry["windows"]) == 1
    win = entry["windows"][0]
    assert win["id"] == "cycle_acu"
    assert win["kind"] == "monthly"
    assert win["usedPercent"] == pytest.approx(16.5)
    assert win["windowDurationMins"] == pytest.approx((1796083200 - 1793491200) / 60)
    assert win["resetsAt"] == "2026-12-01T00:00:00Z"
    assert SECRET not in json.dumps(entry)

    # Verify stale carry-over when a subsequent probe fails transiently (429).
    cache_file = str(tmp_path / "limits.json")
    first = export.read_limits(env, NOW_MS, limits_get=ok_get, max_age_minutes=0, path=cache_file)
    assert [p["provider"] for p in first["providers"]] == ["devin"]

    def rate_limited(url, headers):
        raise limits.LimitsError("The provider is rate limiting this request (HTTP 429). Try again soon.", 429)

    second = export.read_limits(env, NOW_MS + 60_000, limits_get=rate_limited, max_age_minutes=0, path=cache_file)
    devin_entry = second["providers"][0]
    assert devin_entry["stale"] is True
    assert devin_entry["windows"][0]["usedPercent"] == pytest.approx(16.5)
    assert "429" in devin_entry["error"]


def test_devin_limits_403_on_teams_plan_reports_unsupported(tmp_path):
    def forbidden(url, headers):
        raise limits.LimitsError("The provider rejected the saved login (HTTP 403). Sign in again.", 403)

    env = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID}, str(tmp_path))
    entry = limits.fetch_devin_limits(env, NOW_ISO, forbidden)
    assert entry is not None
    assert entry["windows"] == []
    assert entry["unavailable"]["reason"] == "unsupported"
    assert "Enterprise" in entry["unavailable"]["message"]
    assert SECRET not in json.dumps(entry)


def test_devin_limits_weekly_acu_fallback_on_self_serve_403(tmp_path):
    page1 = load_fixture("devin-sessions-page1.json")  # 2.5 + 4.0 = 6.5 ACUs on 2026-11-17
    page2 = load_fixture("devin-sessions-page2.json")  # 1.25 ACUs on 2026-11-18

    def self_serve_get(url, headers):
        if "/enterprise/consumption/" in url:
            raise limits.LimitsError("The provider rejected the saved login (HTTP 403). Sign in again.", 403)
        if "after=cursor-page-2" in url:
            return page2
        return page1

    env = Env(
        {"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID, "DEVIN_WEEKLY_ACU_LIMIT": "50"},
        str(tmp_path),
    )
    entry = limits.fetch_devin_limits(env, NOW_ISO, self_serve_get)
    assert entry is not None
    assert entry["plan"] == "Devin Cloud (configured weekly budget)"
    assert len(entry["windows"]) == 1
    win = entry["windows"][0]
    assert win["id"] == "weekly_acu"
    assert win["kind"] == "weekly"
    assert win["label"] == "Weekly ACUs"
    # 7.75 / 50 = 15.5%
    assert win["usedPercent"] == pytest.approx(15.5)
    assert win["windowDurationMins"] == 10080
    # NOW_ISO is Wed 2026-11-18 -> resets next Monday 2026-11-23T00:00:00Z
    assert win["resetsAt"] == "2026-11-23T00:00:00Z"
    assert SECRET not in json.dumps(entry)

    bad_weekly = Env({"DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": ORG_ID, "DEVIN_WEEKLY_ACU_LIMIT": "0"}, str(tmp_path))
    # Invalid DEVIN_WEEKLY_ACU_LIMIT must not block session usage scans.
    assert devin.scan(bad_weekly, 0, cache=None, get=lambda u, h: page2, now_ms=NOW_MS)[0].status == "ok"
    err_entry = limits.fetch_devin_limits(bad_weekly, NOW_ISO, self_serve_get)
    assert err_entry is not None and err_entry["unavailable"]["reason"] == "probeFailed"

    def non_dict_sessions(url, headers):
        if "/enterprise/consumption/" in url:
            raise limits.LimitsError("forbidden", 403)
        return []

    non_dict = limits.fetch_devin_limits(env, NOW_ISO, non_dict_sessions)
    assert non_dict is not None and non_dict["unavailable"]["reason"] == "probeFailed"

    def truncated_sessions(url, headers):
        if "/enterprise/consumption/" in url:
            raise limits.LimitsError("forbidden", 403)
        return {"items": page1["items"], "has_next_page": True, "end_cursor": "stuck"}

    trunc = limits.fetch_devin_limits(env, NOW_ISO, truncated_sessions)
    assert trunc is not None and trunc["unavailable"]["reason"] == "probeFailed"


def test_devin_limits_unconfigured_returns_none(tmp_path):
    env = Env({}, str(tmp_path))
    assert limits.fetch_devin_limits(env, NOW_ISO, lambda u, h: pytest.fail("no HTTP expected")) is None


def test_devin_limits_ignores_shared_enterprise_cap_without_org_cap():
    cycles = {"items": [{"after": 1793491200, "before": 1796083200}]}
    shared_only = {"items": [{"cycle_acu_limit": 1000, "scope": "enterprise"}]}
    daily = load_fixture("devin-daily-consumption.json")
    entry = limits.devin_responses_to_limits(cycles, shared_only, daily, ORG_ID, NOW_ISO)
    assert entry["windows"] == []
    assert entry["unavailable"]["reason"] == "unsupported"


def test_mixed_quota_and_overage_bucket_stays_provider_reported():
    agg = Aggregator({}, make_local_fn("UTC"), "2026-11-16", "2026-11-18", NOW_MS - 72 * 3_600_000)
    agg.add(devin._record_from_values(1794920400 * 1000, "devin-normal", "s1", 2.0, None, None))
    agg.add(devin._record_from_values(1794920500 * 1000, "devin-normal", "s2", 3.0, 6.0, None))
    daily, _ = agg.finish()
    assert len(daily) == 1
    assert daily[0]["costSource"] == "providerReported"
    assert daily[0]["costUsd"] == 6.0
    assert daily[0]["acus"] == 5.0
    assert daily[0]["unpricedRecords"] == 1


def test_export_build_payload_includes_devin_source_missing_when_unconfigured(tmp_path):
    payload = export.build_payload(
        Env({}, str(tmp_path)),
        tz_name="UTC",
        now_ms=NOW_MS,
        with_limits=False,
        providers=["devin"],
        rates_fetch=lambda url, accept: load_rates_document(),
        rates_path=str(tmp_path / "rates.json"),
    )
    assert payload["daily"] == []
    assert payload["sources"][0]["provider"] == "devin"
    assert payload["sources"][0]["status"] == "missing"
