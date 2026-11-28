from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from app.utils import enhanced_scraper
from app.utils import scrape_session as scraper
from lms_mcp.store import MemoryStore


FIRST = "https://edge.example.test/?macro=true"
SECOND = "https://backup.example.test/functions/v1/proxy?macro=true"


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setattr(scraper, "_get_store", lambda: store)
    monkeypatch.setattr(scraper, "macro_endpoints", lambda *_: [("primary", FIRST, 18), ("backup", SECOND, 18)])
    store = MemoryStore()
    return SimpleNamespace(account_id="fixture", cms_username="fixture", cms_password="password", institute_id="2")


def bundle(cms_cookie="cms", lms_cookie=None):
    return {
        "html": {"profile": "<html>profile</html>"},
        "session": {"cms": {"cms": cms_cookie}, "lms": {"PHPSESSID": lms_cookie} if lms_cookie else {}},
    }


def test_resumes_on_issuing_proxy_and_reuses_combined_lms_session(account, monkeypatch):
    calls = []

    def request(endpoint, payload, _deadline):
        calls.append((endpoint, payload))
        if endpoint == FIRST:
            raise scraper.ScrapeRefreshError("PROXY_UNAVAILABLE")
        return bundle(lms_cookie="combined")

    monkeypatch.setattr(scraper, "_request", request)
    first = scraper.refresh_university(account, ("profile", "lms_gateway"))
    assert first["mode"] == "cold"
    options = scraper.refresh_university(account, ("lms_gateway",))
    assert options["mode"] == "cached_lms"
    assert options["endpoint"] == SECOND
    assert len(calls) == 2

    warm = scraper.refresh_university(account, ("profile",))
    assert warm["mode"] == "warm"
    assert calls[-1] == (SECOND, {
        "action": "refresh", "username": account.cms_username,
        "institute_id": "2", "datasets": ("profile",), "session": first["session"],
    })


def test_overlapping_expired_scrapes_share_one_cms_recovery(account, monkeypatch):
    recovery_started = Event()
    release_recovery = Event()
    second_request = Event()
    logins = []

    def request(endpoint, payload, _deadline):
        if "session" not in payload:
            logins.append(endpoint)
            if len(logins) == 1:
                return bundle(cms_cookie="expired")
            recovery_started.set()
            assert release_recovery.wait(2)
            return bundle(cms_cookie="renewed")
        if payload["session"]["cms"]["cms"] == "expired":
            if recovery_started.is_set():
                second_request.set()
            raise scraper.ScrapeRefreshError("SESSION_LOST")
        return bundle(cms_cookie="renewed")

    monkeypatch.setattr(scraper, "_request", request)
    scraper.refresh_university(account, ("profile",))
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(scraper.refresh_university, account, ("profile",))
        assert recovery_started.wait(2)
        second = workers.submit(scraper.refresh_university, account, ("profile",))
        try:
            assert second_request.wait(2)
        finally:
            release_recovery.set()
        assert first.result(timeout=3)["mode"] == "cold"
        assert second.result(timeout=3)["mode"] == "warm"
    assert logins == [FIRST, FIRST]


def test_cold_recovery_logs_why_the_saved_session_was_rejected(account, monkeypatch, caplog):
    def request(endpoint, payload, _deadline):
        if 'session' in payload:
            raise scraper.ScrapeRefreshError('SESSION_LOST', stage='profile')
        return bundle()

    monkeypatch.setattr(scraper, '_request', request)
    scraper.refresh_university(account, ('profile',))
    with caplog.at_level('INFO', logger=scraper.__name__):
        result = scraper.refresh_university(account, ('profile',))
    assert result['mode'] == 'cold'
    assert 'resume_error=SESSION_LOST resume_stage=profile' in caplog.text
    assert scraper.ScrapeRefreshError('SESSION_LOST', stage='custom value').stage == 'unknown'


def test_changed_credentials_do_not_reuse_saved_cookies(account, monkeypatch):
    calls = []

    def request(_endpoint, payload, _deadline):
        calls.append(payload)
        return bundle(cms_cookie=payload["password"])

    monkeypatch.setattr(scraper, "_request", request)
    scraper.refresh_university(account, ("profile",))
    account.cms_password = "updated"
    refreshed = scraper.refresh_university(account, ("profile",))
    assert len(calls) == 2
    assert "session" not in calls[-1]
    assert refreshed["session"]["cms"] == {"cms": "updated"}


def test_rejected_lms_session_reopens_gateway_with_existing_cms_cookie(account, monkeypatch):
    calls = []

    def request(endpoint, payload, _deadline):
        calls.append((endpoint, payload))
        return bundle(lms_cookie="new" if payload.get("reopen_lms") else "old")

    monkeypatch.setattr(scraper, "_request", request)
    first = scraper.refresh_university(account, ("lms_gateway",))
    second = scraper.refresh_university(account, ("lms_gateway",), rejected_lms=first["generation"])
    assert second["session"]["lms"] == {"PHPSESSID": "new"}
    assert second["generation"] != first["generation"]
    assert calls[-1][1]["session"]["cms"] == first["session"]["cms"]
    assert calls[-1][1]["reopen_lms"] is True


def test_verified_bad_password_does_not_fail_over(account, monkeypatch):
    calls = []

    def request(endpoint, _payload, _deadline):
        calls.append(endpoint)
        raise scraper.ScrapeRefreshError("BAD_CREDENTIALS")

    monkeypatch.setattr(scraper, "_request", request)
    with pytest.raises(scraper.ScrapeRefreshError, match="BAD_CREDENTIALS"):
        scraper.refresh_university(account, ("profile",))
    assert calls == [FIRST]


@pytest.mark.parametrize(("worker_finishes_at", "expected_outcome"), [(22, "completed"), (46, "timeout")])
def test_assignment_sync_waits_for_the_worker(account, monkeypatch, caplog, worker_finishes_at, expected_outcome):
    manager = enhanced_scraper.MultiAccountScraperManager()
    monkeypatch.setattr(manager, "_update_sync_status", lambda *args, **kwargs: None)
    worker = {"done": False, "success": False}
    manager._lms_workers[account.account_id] = worker
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        if elapsed >= worker_finishes_at:
            worker.update(success=True, done=True)

    monkeypatch.setattr(enhanced_scraper, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    completed = []
    failed = []
    with caplog.at_level("INFO", logger=enhanced_scraper.__name__):
        manager._fetch_and_cache_lms_assignments_step(account, None, completed, failed)
    successful = expected_outcome == "completed"
    assert completed == (["assignments"] if successful else [])
    assert failed == ([] if successful else ["assignments"])
    assert f"LMS assignments wait outcome={expected_outcome}" in caplog.text


def test_assignment_worker_marks_partial_results_as_failed(account, monkeypatch):
    from app.services import lms_dashboard_service, lms_service

    manager = enhanced_scraper.MultiAccountScraperManager()
    monkeypatch.setattr(lms_service, "LMSService", lambda **kwargs: None)
    monkeypatch.setattr(
        lms_dashboard_service.LMSDashboardService,
        "_fetch_and_cache_assignments",
        lambda *args: {"all_assignments": [{"title": "Fixture"}], "failed_courses": ["Fixture"]},
    )
    manager._launch_concurrent_lms_assignments(account, SimpleNamespace(session=None))
    worker = manager._lms_workers[account.account_id]
    worker["thread"].join(timeout=2)
    assert worker["done"] is True
    assert worker["success"] is False
