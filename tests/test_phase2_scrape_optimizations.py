"""Tests for Phase 2 fresh-scrape latency optimizations."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
import pytest

from app.models.account import CMSAccount
from app.models.lms_models import LMSAssignment
from app.services.lms_dashboard_service import LMSDashboardService
from app.services.lms_scraper_service import (
    CMSSurveyRequiredError,
    LMSScraperService,
)
from app.services.lms_service import LMSService
from app.utils.enhanced_scraper import (
    EnhancedCMSScraper,
    MultiAccountScraperManager,
    attendance_verified_age_seconds,
    mark_attendance_verified,
)
from app.utils.lms_logger import parse_edge_timing_headers
from app.utils.proxy_manager import FirestoreProxyManager
from app.utils.proxy_transport import proxy_request


VALID_KEY = "a" * 64


@pytest.fixture
def isolate_proxy_env(monkeypatch):
    import app.config as cfg_mod

    for var in (
        "APP_ENV",
        "LMS_TEST_PROXY_PROVIDER",
        "LMS_PROXY_SPLIT_TRAFFIC",
        "LMS_SUPABASE_REGION",
        "LMS_WORKER_ORIGIN",
        "LMS_WORKER_PROXY_KEY",
        "LMS_SUPABASE_ORIGIN",
        "LMS_SUPABASE_PROXY_KEY",
        "LMS_VERCEL_ORIGIN",
        "LMS_VERCEL_PROXY_KEY",
        "LMS_NETLIFY_ORIGIN",
        "LMS_NETLIFY_PROXY_KEY",
        "LMS_VAL_TOWN_ORIGIN",
        "LMS_VAL_TOWN_PROXY_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setattr(cfg_mod, "_config", None)
    yield
    monkeypatch.setattr(cfg_mod, "_config", None)


def test_proxy_request_attaches_supabase_region_header_only_for_supabase(monkeypatch, isolate_proxy_env):
    monkeypatch.setenv("LMS_WORKER_ORIGIN", "https://cf.example.test")
    monkeypatch.setenv("LMS_WORKER_PROXY_KEY", VALID_KEY)
    monkeypatch.setenv("LMS_SUPABASE_ORIGIN", "https://sb.example.test")
    monkeypatch.setenv("LMS_SUPABASE_PROXY_KEY", VALID_KEY)
    monkeypatch.setenv("LMS_SUPABASE_REGION", "ap-south-1")

    captured = []

    def fake_send(url, **kwargs):
        captured.append((url, dict(kwargs.get("headers", {}))))
        return MagicMock(status_code=200)

    proxy_request(fake_send, "https://sb.example.test/functions/v1/proxy?macro=true")
    proxy_request(fake_send, "https://cf.example.test/?macro=true")
    proxy_request(
        fake_send,
        "https://sb.example.test/functions/v1/proxy?macro=true",
        headers={"x-region": "me-central-1"},
    )

    assert captured[0][1].get("x-region") == "ap-south-1"
    assert "x-region" not in {k.lower() for k in captured[1][1]}
    assert captured[2][1].get("x-region") == "me-central-1"


def test_parse_edge_timing_headers_reads_supabase_edge_region():
    colo, timing = parse_edge_timing_headers({
        "x-sb-edge-region": "ap-south-1",
        "X-Edge-Timing": '{"total_ms": 1400, "hops": 4}',
    })
    assert colo == "ap-south-1"
    assert timing == {"total_ms": 1400, "hops": 4}

    colo_cf, _ = parse_edge_timing_headers({
        "X-Edge-Colo": "DXB",
        "x-sb-edge-region": "ap-south-1",
    })
    assert colo_cf == "DXB"


def test_proxy_manager_prefer_primary_prioritizes_cloudflare_and_fails_over(monkeypatch, isolate_proxy_env):
    monkeypatch.setenv("LMS_WORKER_ORIGIN", "https://cf.example.test")
    monkeypatch.setenv("LMS_WORKER_PROXY_KEY", VALID_KEY)
    monkeypatch.setenv("LMS_SUPABASE_ORIGIN", "https://sb.example.test")
    monkeypatch.setenv("LMS_SUPABASE_PROXY_KEY", VALID_KEY)
    monkeypatch.setenv("LMS_VERCEL_ORIGIN", "https://vc.example.test")
    monkeypatch.setenv("LMS_VERCEL_PROXY_KEY", VALID_KEY)
    monkeypatch.setenv("LMS_NETLIFY_ORIGIN", "https://nf.example.test")
    monkeypatch.setenv("LMS_NETLIFY_PROXY_KEY", VALID_KEY)
    monkeypatch.setenv("LMS_VAL_TOWN_ORIGIN", "https://vt.example.test")
    monkeypatch.setenv("LMS_VAL_TOWN_PROXY_KEY", VALID_KEY)
    monkeypatch.delenv("LMS_PROXY_SPLIT_TRAFFIC", raising=False)

    mgr = FirestoreProxyManager.__new__(FirestoreProxyManager)
    mgr.fs = MagicMock(is_available=MagicMock(return_value=False))
    mgr.collection = "system_config"
    mgr.doc_id = "proxy_state"
    mgr.cooldown_period = 900
    mgr._local_state = None
    mgr._last_poll = 0
    mgr._poll_interval = 60

    # Every account gets Cloudflare first when prefer_primary=True
    for idx in range(25):
        assert mgr.get_worker(f"acc-{idx}", prefer_primary=True) == "https://cf.example.test/?url="

    # Circuit breaker failover walks priority order: Cloudflare -> Supabase -> Vercel -> Netlify -> Val.town
    mgr.mark_dead("https://cf.example.test/?url=")
    assert mgr.get_worker("acc-1", prefer_primary=True) == "https://sb.example.test/functions/v1/proxy?url="

    mgr.mark_dead("https://sb.example.test/functions/v1/proxy?url=")
    assert mgr.get_worker("acc-1", prefer_primary=True) == "https://vc.example.test/api/proxy?url="

    mgr.mark_dead("https://vc.example.test/api/proxy?url=")
    assert mgr.get_worker("acc-1", prefer_primary=True) == "https://nf.example.test/?url="

    mgr.mark_dead("https://nf.example.test/?url=")
    assert mgr.get_worker("acc-1", prefer_primary=True) == "https://vt.example.test/?url="

    # Opting back into consistent-hash split restores multi-provider spread
    mgr._local_state = None
    monkeypatch.setenv("LMS_PROXY_SPLIT_TRAFFIC", "true")
    chosen = {mgr.get_worker(f"spread-{i}", prefer_primary=True) for i in range(40)}
    assert len(chosen) > 1


def _sample_options_html():
    return """
    <html><body>
      <select id="semesterId">
        <option value="MjAyNjE%3D" selected>Spring 2026</option>
      </select>
      <select id="courseId">
        <option value="">Select Course</option>
        <option value="QzE%3D">Networks</option>
        <option value="QzI%3D">Algorithms</option>
      </select>
    </body></html>
    """


def _sample_course_html(course_code, course_name, title):
    return f"""
    <html><body>
      <select id="semesterId"><option value="MjAyNjE%3D" selected>Spring 2026</option></select>
      <select id="courseId"><option value="{course_code}" selected>{course_name}</option></select>
      <table class="table table-hover">
        <tr><th>Assign. No</th><th>Title</th><th>Assignment</th><th>Action</th><th>Deadline</th></tr>
        <tr><td>1</td><td>{title}</td><td></td><td>Not Submitted</td><td>20 December 2030 - 11:55 pm</td></tr>
      </table>
    </body></html>
    """


def test_scrape_all_current_assignments_atomic_warm_hit_and_single_course_retry(monkeypatch):
    scraper = LMSScraperService()
    account_id = "acc-phase2-warm"
    LMSScraperService._session_cache.pop(account_id, None)

    warm_sess = MagicMock()
    warm_cookie = MagicMock(name="PHPSESSID", value="warm-php-123")
    warm_cookie.name = "PHPSESSID"
    warm_sess.cookies = [warm_cookie]
    LMSScraperService._set_cached_session_entry(account_id, warm_sess)

    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-001",
        cms_password="secret",
        institute_id="2",
    )

    captured_payloads = []
    macro_resp = MagicMock(
        status_code=200,
        headers={
            "X-Edge-Colo": "DXB",
            "X-Edge-Timing": '{"total_ms": 1100, "hops": 3, "used_warm_lms": true}',
        },
    )
    macro_resp.json.return_value = {
        "success": True,
        "used_warm_lms": True,
        "semester_code": "MjAyNjE=",
        "options_html": _sample_options_html(),
        "courses_html": {
            "QzE=": {"ok": True, "status": 200, "html": _sample_course_html("QzE%3D", "Networks", "Lab 1")},
            # Simulate 1 course failing in the batch so only that course retries
            "QzI=": {"ok": False, "status": 503, "html": ""},
        },
        "cookies": "PHPSESSID=warm-php-123",
    }

    def fake_proxy_request(_send, _url, **kwargs):
        captured_payloads.append(kwargs.get("json"))
        return macro_resp

    retried_courses = []
    fallback_row = LMSAssignment(
        assignment_no=1,
        title="Algo HW 1",
        course_code="QzI=",
        course_name="Algorithms",
        deadline=datetime(2030, 12, 20, 23, 55),
    )

    def fake_single_scrape(self, acc_id, semester_code=None, course_code=None, *, strict=False, expected_course_name=None):
        retried_courses.append((course_code, strict, expected_course_name))
        return [fallback_row]

    with patch.object(scraper, "_resolve_cms_account", return_value=account), \
         patch.object(scraper, "_store_session_cookies") as mock_store, \
         patch("app.services.lms_scraper_service.macro_endpoints", return_value=[("Cloudflare", "https://cf.example.test/?macro=true", 35)]), \
         patch("app.services.lms_scraper_service.proxy_request", side_effect=fake_proxy_request), \
         patch.object(LMSScraperService, "scrape_course_assignments", fake_single_scrape), \
         patch.object(scraper, "_configure_session", side_effect=lambda s, _: s):
        result = scraper.scrape_all_current_assignments_atomic(account_id)

    assert result is not None
    assert result["used_warm_lms"] is True
    assert captured_payloads[0]["action"] == "lms_all_assignments"
    assert captured_payloads[0]["concurrency"] == 3
    assert captured_payloads[0]["lms_cookies"] == {"PHPSESSID": "warm-php-123"}
    assert captured_payloads[0]["skip_cms_dashboard"] is True
    # Warm hit skips Firestore session write
    mock_store.assert_not_called()
    # Networks parsed directly from batch; only Algorithms retried
    assert len(result["assignments_by_course"]["QzE="]) == 1
    assert result["assignments_by_course"]["QzE="][0].title == "Lab 1"
    assert retried_courses == [("QzI=", True, "Algorithms")]
    assert result["assignments_by_course"]["QzI="][0].title == "Algo HW 1"
    assert result["failed_courses"] == []

    LMSScraperService._session_cache.pop(account_id, None)


def test_scrape_all_current_assignments_atomic_survey_block_raises():
    scraper = LMSScraperService()
    account_id = "acc-phase2-survey"
    LMSScraperService._session_cache.pop(account_id, None)
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-002",
        cms_password="secret",
        institute_id="2",
    )
    survey_resp = MagicMock(status_code=409, headers={"X-CMS-Survey-Blocked": "true"})

    with patch.object(scraper, "_resolve_cms_account", return_value=account), \
         patch.object(scraper, "_extract_warm_lms_cookies", return_value={}), \
         patch("app.services.lms_scraper_service.macro_endpoints", return_value=[("Cloudflare", "https://cf.example.test/?macro=true", 35)]), \
         patch("app.services.lms_scraper_service.proxy_request", return_value=survey_resp), \
         patch.object(scraper, "_configure_session", side_effect=lambda s, _: s):
        with pytest.raises(CMSSurveyRequiredError):
            scraper.scrape_all_current_assignments_atomic(account_id)


def test_dashboard_service_uses_atomic_batch_and_caches_options():
    lms = LMSService.__new__(LMSService)
    lms._memory_cache = {}
    lms._cache_assignments = MagicMock()
    lms.scraper_service = LMSScraperService()

    row = LMSAssignment(
        assignment_no=1,
        title="Batch Assignment",
        course_code="QzE=",
        course_name="Networks",
        deadline=datetime(2030, 12, 20, 23, 55),
    )
    atomic_payload = {
        "semesters": [{"code": "MjAyNjE=", "name": "Spring 2026"}],
        "courses": [{"code": "QzE=", "name": "Networks"}],
        "assignments_by_course": {"QzE=": [row]},
        "failed_courses": [],
        "used_warm_lms": True,
    }

    dash = LMSDashboardService.__new__(LMSDashboardService)
    dash.lms_service = lms
    dash.cache = MagicMock()

    with patch.object(LMSScraperService, "scrape_all_current_assignments_atomic", return_value=atomic_payload) as mock_batch, \
         patch("app.utils.data_manager.data_manager.get_unified_dashboard", return_value={}), \
         patch("app.utils.data_manager.data_manager.save_unified_dashboard", return_value=True):
        result = dash._fetch_and_cache_assignments("acc-dash-batch", "pending_assignments:acc-dash-batch")

    mock_batch.assert_called_once_with("acc-dash-batch")
    assert not result.get("error")
    assert result["total_assignments"] == 1
    assert result["latest_semester"] == "MjAyNjE="
    assert lms.get_cached_options("acc-dash-batch", "assignments") == {
        "semesters": atomic_payload["semesters"],
        "courses": atomic_payload["courses"],
    }
    lms._cache_assignments.assert_called_once()


def test_atomic_cms_page_skips_firestore_session_writes_and_sends_skip_dashboard():
    account = CMSAccount(
        account_id="acc-cms-fast",
        cms_username="02-131232-003",
        cms_password="secret",
        institute_id="2",
    )
    with patch("app.utils.proxy_manager.get_proxy_manager") as mock_pm:
        mock_pm.return_value.get_worker.return_value = "https://cf.example.test/?url="
        scraper = EnhancedCMSScraper(account, persist_session=True)

    captured = []
    ok_resp = MagicMock(
        status_code=200,
        text="<html><body><table>Attendance</table></body></html>",
        headers={"X-Proxy-Set-Cookie": "ASP.NET_SessionId=cms123"},
    )

    def fake_proxy(_send, _url, **kwargs):
        captured.append(kwargs.get("json"))
        return ok_resp

    with patch("app.utils.enhanced_scraper.macro_endpoints", return_value=[("Cloudflare", "https://cf.example.test/?macro=true", 20)]), \
         patch("app.utils.enhanced_scraper.proxy_request", side_effect=fake_proxy), \
         patch("app.utils.enhanced_scraper.data_manager.save_session_data") as mock_save_sess, \
         patch("app.services.lms_session_manager.LMSSessionManager.store_session_cookies") as mock_lms_store:
        soup = scraper.scrape_page_atomic("attendance", account.cms_username, account.cms_password, "2")

    assert soup is not None
    assert captured[0]["skip_cms_dashboard"] is True
    # In-memory cookie jar IS updated, while Firestore session writes are skipped
    assert scraper.session.cookies.get("ASP.NET_SessionId") == "cms123"
    assert scraper.save_session(account.cms_username, persist_firestore=False) is False
    mock_save_sess.assert_not_called()
    mock_lms_store.assert_not_called()


def test_ingest_atomic_bundle_with_phpsessid_stores_combined_and_warms_lms_cache():
    account_id = "acc-onboard-warm"
    LMSScraperService._session_cache.pop(account_id, None)
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-004",
        cms_password="secret",
        institute_id="2",
    )
    mgr = MultiAccountScraperManager()
    bundle = {
        "success": True,
        "lms_session_established": True,
        "html": {"profile": "<table><tr><td>Name:</td><td>Ali</td></tr></table>"},
        "cookies": "ASP.NET_SessionId=cms-onb|||PHPSESSID=lms-onb-99",
    }

    with patch("app.utils.proxy_manager.get_proxy_manager") as mock_pm, \
         patch("app.utils.enhanced_scraper.data_manager.save_session_data", return_value=True), \
         patch("app.utils.enhanced_scraper.data_manager.save_account_data", return_value=True), \
         patch("app.services.lms_session_manager.LMSSessionManager.store_session_cookies", return_value=True) as mock_store:
        mock_pm.return_value.get_worker.return_value = "https://cf.example.test/?url="
        ok = mgr.ingest_atomic_bundle(account, bundle, data_types=["profile"])

    assert ok is True
    assert mock_store.call_args.kwargs.get("session_type") == "combined"
    cached_lms = LMSScraperService._get_cached_session_entry(account_id)
    assert cached_lms is not None
    assert cached_lms.cookies.get("PHPSESSID") == "lms-onb-99"
    LMSScraperService._session_cache.pop(account_id, None)


def test_attendance_verified_tracker_prevents_duplicate_refresh_when_unchanged():
    from app.routes.attendance import _snapshot_age_seconds

    account_id = "acc-att-unchanged"
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    stale_snapshot = {"last_updated": old_ts, "courses": [{"code": "CS101"}]}
    stale_unified = {"last_updated": old_ts}

    assert _snapshot_age_seconds(stale_snapshot, stale_unified, account_id=account_id) > 3600
    mark_attendance_verified(account_id)
    assert attendance_verified_age_seconds(account_id) < 5.0
    assert _snapshot_age_seconds(stale_snapshot, stale_unified, account_id=account_id) < 5.0


def test_lms_service_get_cached_options_supports_quizzes():
    lms = LMSService.__new__(LMSService)
    lms._memory_cache = {}
    key = lms._get_cache_key("acc-quiz-1", "quizzes_options")
    opts = {
        "semesters": [{"code": "S1", "name": "Spring 2026"}],
        "courses": [{"code": "C1", "name": "Networks"}],
    }
    lms._memory_cache[key] = (datetime.now() + timedelta(hours=1), opts)
    assert lms.get_cached_options("acc-quiz-1", "quizzes") == opts


def test_weekend_blackout_skips_redundant_cms_login():
    from app.services.background_notification_service import _check_attendance

    account = CMSAccount(
        account_id="acc-wknd",
        cms_username="02-131232-005",
        cms_password="secret",
        institute_id="2",
    )
    saturday = datetime(2026, 12, 26, 12, 0, 0)  # Saturday (weekday == 5)
    with patch("app.services.background_notification_service.datetime") as mock_dt, \
         patch("app.utils.enhanced_scraper.EnhancedCMSScraper.login") as mock_login, \
         patch("app.utils.proxy_manager.get_proxy_manager") as mock_pm:
        mock_dt.now.return_value = saturday
        mock_pm.return_value.get_worker.return_value = "https://cf.example.test/?url="
        sent, sess = _check_attendance(MagicMock(), account)

    assert sent == 0
    assert sess is None
    mock_login.assert_not_called()


def test_scrape_all_current_assignments_atomic_cold_fallback_strict_parse_retry_and_validation():
    scraper = LMSScraperService()
    account_id = "acc-phase2-cold"
    LMSScraperService._session_cache.pop(account_id, None)
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-006",
        cms_password="secret",
        institute_id="2",
    )

    # Course 1 returns valid HTML; Course 2 returns 200 HTML whose selected course mismatches (strict parse fails)
    mismatched_html = _sample_course_html("QzE%3D", "Wrong Course", "Wrong")
    macro_resp = MagicMock(status_code=200, headers={"X-Edge-Colo": "DXB"})
    macro_resp.json.return_value = {
        "success": True,
        "used_warm_lms": False,
        "semester_code": "MjAyNjE=",
        "options_html": _sample_options_html(),
        "courses_html": {
            "QzE=": {
                "ok": True,
                "status": 200,
                "final_url": "https://lms.bahria.edu.pk/Student/Assignments.php?s=MjAyNjE%3D&oc=QzE%3D",
                "html": _sample_course_html("QzE%3D", "Networks", "Lab 1"),
            },
            "QzI=": {
                "ok": True,
                "status": 200,
                "final_url": "https://lms.bahria.edu.pk/Student/Assignments.php?s=MjAyNjE%3D&oc=QzI%3D",
                "html": mismatched_html,
            },
        },
        "cookies": "ASP.NET_SessionId=cms-cold-1|||PHPSESSID=lms-cold-9",
    }

    retried = []
    retry_row = LMSAssignment(
        assignment_no=1,
        title="Algo Retried",
        course_code="QzI=",
        course_name="Algorithms",
        deadline=datetime(2030, 12, 20, 23, 55),
    )

    def fake_single(self, acc_id, semester_code=None, course_code=None, *, strict=False, expected_course_name=None):
        retried.append((course_code, strict, expected_course_name))
        return [retry_row]

    with patch.object(scraper, "_resolve_cms_account", return_value=account), \
         patch.object(scraper, "_extract_warm_lms_cookies", return_value={}), \
         patch.object(scraper, "_store_session_cookies") as mock_store, \
         patch("app.services.lms_scraper_service.macro_endpoints", return_value=[("Cloudflare", "https://cf.example.test/?macro=true", 35)]), \
         patch("app.services.lms_scraper_service.proxy_request", return_value=macro_resp), \
         patch.object(LMSScraperService, "scrape_course_assignments", fake_single), \
         patch.object(scraper, "_configure_session", side_effect=lambda s, _: s):
        result = scraper.scrape_all_current_assignments_atomic(account_id)

    assert result is not None
    assert result["used_warm_lms"] is False
    # Cold path persists combined cookies to Firestore/session manager
    mock_store.assert_called_once()
    assert retried == [("QzI=", True, "Algorithms")]
    assert result["assignments_by_course"]["QzI="][0].title == "Algo Retried"
    LMSScraperService._session_cache.pop(account_id, None)


def test_scrape_all_current_assignments_atomic_zero_courses_and_invalid_courses():
    scraper = LMSScraperService()
    account_id = "acc-phase2-zero"
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-007",
        cms_password="secret",
        institute_id="2",
    )

    zero_course_html = """
    <html><body>
      <select id="semesterId"><option value="MjAyNjE%3D" selected>Spring 2026</option></select>
      <select id="courseId"><option value="">Select Course</option></select>
    </body></html>
    """
    resp_zero = MagicMock(status_code=200, headers={})
    resp_zero.json.return_value = {
        "success": True,
        "used_warm_lms": True,
        "semester_code": "MjAyNjE=",
        "options_html": zero_course_html,
        "courses_html": {},
        "cookies": "PHPSESSID=warm-zero",
    }

    with patch.object(scraper, "_resolve_cms_account", return_value=account), \
         patch.object(scraper, "_extract_warm_lms_cookies", return_value={"PHPSESSID": "warm-zero"}), \
         patch("app.services.lms_scraper_service.macro_endpoints", return_value=[("Cloudflare", "https://cf.example.test/?macro=true", 35)]), \
         patch("app.services.lms_scraper_service.proxy_request", return_value=resp_zero), \
         patch.object(scraper, "_configure_session", side_effect=lambda s, _: s):
        zero_res = scraper.scrape_all_current_assignments_atomic(account_id)

    assert zero_res is not None
    assert zero_res["courses"] == []
    assert zero_res["assignments_by_course"] == {}

    # Duplicate course names fail validate_courses inside scrape_all_current_assignments_atomic
    dup_html = """
    <html><body>
      <select id="semesterId"><option value="MjAyNjE%3D" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="QzE%3D">Networks</option>
        <option value="QzI%3D">Networks</option>
      </select>
    </body></html>
    """
    resp_dup = MagicMock(status_code=200, headers={})
    resp_dup.json.return_value = {
        "success": True,
        "used_warm_lms": True,
        "semester_code": "MjAyNjE=",
        "options_html": dup_html,
        "courses_html": {},
        "cookies": "PHPSESSID=warm-zero",
    }
    with patch.object(scraper, "_resolve_cms_account", return_value=account), \
         patch.object(scraper, "_extract_warm_lms_cookies", return_value={"PHPSESSID": "warm-zero"}), \
         patch("app.services.lms_scraper_service.macro_endpoints", return_value=[("Cloudflare", "https://cf.example.test/?macro=true", 35)]), \
         patch("app.services.lms_scraper_service.proxy_request", return_value=resp_dup), \
         patch.object(scraper, "_configure_session", side_effect=lambda s, _: s):
        with pytest.raises(ValueError):
            scraper.scrape_all_current_assignments_atomic(account_id)

    LMSScraperService._session_cache.pop(account_id, None)


def test_dashboard_service_fallback_propagates_survey_and_does_not_cache_invalid_options():
    lms = LMSService.__new__(LMSService)
    lms._memory_cache = {}
    lms._cache_assignments = MagicMock()
    lms.scraper_service = LMSScraperService()

    dash = LMSDashboardService.__new__(LMSDashboardService)
    dash.lms_service = lms
    dash.cache = MagicMock()

    # 1. Invalid options from atomic batch must NOT be cached before validation raises
    bad_batch = {
        "semesters": [{"code": "MjAyNjE=", "name": "MjAyNjE="}],  # unreadable token-only semester name
        "courses": [{"code": "QzE=", "name": "Networks"}],
        "assignments_by_course": {},
        "failed_courses": [],
        "used_warm_lms": True,
    }
    with patch.object(LMSScraperService, "scrape_all_current_assignments_atomic", return_value=bad_batch):
        res = dash._fetch_and_cache_assignments("acc-bad-opts", "pending_assignments:acc-bad-opts")
    assert res.get("error")
    assert lms.get_cached_options("acc-bad-opts", "assignments") is None

    # 2. Sequential fallback when macro returns None must still propagate CMSSurveyRequiredError
    with patch.object(LMSScraperService, "scrape_all_current_assignments_atomic", return_value=None), \
         patch.object(LMSService, "get_assignments_options", side_effect=CMSSurveyRequiredError("Survey pending")):
        with pytest.raises(CMSSurveyRequiredError):
            dash._fetch_and_cache_assignments("acc-surv-fb", "pending_assignments:acc-surv-fb")

    # 3. _clear_account_cache clears assignments_options:{account_id}
    lms._memory_cache["assignments_options:acc-clr"] = (datetime.now() + timedelta(hours=1), {"semesters": [{"code": "S", "name": "Spring"}], "courses": []})
    with patch.object(lms, "_get_user_and_cms_account", return_value=(None, None)):
        lms._clear_account_cache("acc-clr")
    assert "assignments_options:acc-clr" not in lms._memory_cache


def test_cached_cms_scraper_never_resurrects_stale_phpsessid_and_consumes_survey_blocked():
    account_id = "acc-no-resurrect"
    LMSScraperService._session_cache.pop(account_id, None)
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-008",
        cms_password="secret",
        institute_id="2",
    )
    mgr = MultiAccountScraperManager()

    # Step 1: Initial onboarding with include_lms_gateway=True establishes fresh PHPSESSID
    onboard_bundle = {
        "success": True,
        "lms_session_established": True,
        "html": {"profile": "<table><tr><td>Name:</td><td>Ali</td></tr></table>"},
        "cookies": "ASP.NET_SessionId=cms-1|||PHPSESSID=lms-initial-1",
    }
    with patch("app.utils.proxy_manager.get_proxy_manager") as mock_pm, \
         patch("app.utils.enhanced_scraper.data_manager.save_session_data", return_value=True), \
         patch("app.utils.enhanced_scraper.data_manager.save_account_data", return_value=True), \
         patch("app.services.lms_session_manager.LMSSessionManager.store_session_cookies", return_value=True) as mock_store_1:
        mock_pm.return_value.get_worker.return_value = "https://cf.example.test/?url="
        assert mgr.ingest_atomic_bundle(account, onboard_bundle, data_types=["profile"]) is True

    assert mock_store_1.call_args.kwargs.get("session_type") == "combined"
    # PHPSESSID must NOT linger in the long-lived CMS scraper cookie jar
    scraper = mgr.get_scraper(account)
    assert scraper.session.cookies.get("PHPSESSID") is None

    # Step 2: Later CMS-only login reuses the same cached EnhancedCMSScraper
    LMSScraperService._session_cache.pop(account_id, None)
    cms_only_bundle = {
        "success": True,
        "lms_session_established": False,
        "html": {"profile": "<table><tr><td>Name:</td><td>Ali</td></tr></table>"},
        "cookies": "ASP.NET_SessionId=cms-2",
    }
    with patch("app.utils.enhanced_scraper.data_manager.save_session_data", return_value=True), \
         patch("app.utils.enhanced_scraper.data_manager.save_account_data", return_value=True), \
         patch("app.services.lms_session_manager.LMSSessionManager.store_session_cookies", return_value=True) as mock_store_2:
        assert mgr.ingest_atomic_bundle(account, cms_only_bundle, data_types=["profile"]) is True

    # Must save as 'cms' (NOT 'combined') and must NOT re-warm LMSScraperService with an old PHPSESSID
    assert mock_store_2.call_args.kwargs.get("session_type") == "cms"
    assert LMSScraperService._get_cached_session_entry(account_id) is None

    # Step 3: full_sync survey_blocked=True passes initial_survey_blocked=True to concurrent worker
    survey_bundle = {
        "success": True,
        "lms_session_established": False,
        "survey_blocked": True,
        "html": {"profile": "<table><tr><td>Name:</td><td>Ali</td></tr></table>"},
        "cookies": "ASP.NET_SessionId=cms-3",
    }
    with patch("app.utils.enhanced_scraper.data_manager.save_session_data", return_value=True), \
         patch("app.utils.enhanced_scraper.data_manager.save_account_data", return_value=True), \
         patch("app.services.lms_session_manager.LMSSessionManager.store_session_cookies", return_value=True), \
         patch.object(mgr, "_launch_concurrent_lms_assignments") as mock_launch, \
         patch.object(mgr, "_fetch_and_cache_lms_assignments_step"):
        assert mgr.ingest_atomic_bundle(account, survey_bundle, data_types=["profile", "assignments"]) is True

    assert mock_launch.call_args.kwargs.get("initial_survey_blocked") is True
    LMSScraperService._session_cache.pop(account_id, None)


def test_attendance_background_refresh_route_marks_verified_and_skips_followup_scrape():
    from app import create_app
    from app.routes import attendance as att_routes

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    account_id = "acc-att-bg-route"
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    existing_snapshot = {
        "last_updated": old_ts,
        "courses": [{"code": "CS101", "name": "Intro", "attended": 10, "total": 12}],
    }
    unified = {"last_updated": old_ts, "attendance_snapshot": existing_snapshot}
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-009",
        cms_password="secret",
        institute_id="2",
    )
    fake_user = MagicMock(is_authenticated=True, id="user-att-bg", get_active_account=MagicMock(return_value=account))
    fake_scraper = MagicMock()
    # Unchanged scrape returns identical course counts (so Firestore snapshot timestamp stays old_ts)
    fake_scraper.scrape_attendance.return_value = {
        "last_updated": old_ts,
        "courses": [{"code": "CS101", "name": "Intro", "attended": 10, "total": 12}],
    }

    with app.test_client() as client:
        with patch("flask_login.utils._get_user", return_value=fake_user), \
             patch.object(att_routes, "is_account_authenticated", return_value=True), \
             patch.object(att_routes.data_manager, "get_unified_dashboard", return_value=unified), \
             patch.object(att_routes.scraper_manager, "get_scraper", return_value=fake_scraper):
            r1 = client.post("/attendance/api/background-refresh", json={"force": False})
            assert r1.status_code == 200
            d1 = r1.get_json()
            assert d1["success"] is True
            assert fake_scraper.scrape_attendance.call_count == 1

            # Follow-up request immediately after unchanged refresh must see fresh=True with 0 CMS scrapes
            r2 = client.post("/attendance/api/background-refresh", json={"force": False})
            assert r2.status_code == 200
            d2 = r2.get_json()
            assert d2["success"] is True
            assert d2["fresh"] is True
            assert fake_scraper.scrape_attendance.call_count == 1


def test_account_lock_acquired_across_cms_routes_and_lms_session_warm():
    from app import create_app
    from app.routes import attendance as att_routes
    from app.routes import community as comm_routes
    from app.routes import gpa as gpa_routes
    from app.routes import lms as lms_routes
    from app.routes import timetable as tt_routes

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    account_id = "acc-lock-check"
    account = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-010",
        cms_password="secret",
        institute_id="2",
    )
    fake_user = MagicMock(is_authenticated=True, id="user-lock", get_active_account=MagicMock(return_value=account))

    lock_events = []

    class TrackingLock:
        def __init__(self, aid):
            self.aid = aid

        def __enter__(self):
            lock_events.append(("enter", self.aid))
            return self

        def __exit__(self, exc_type, exc, tb):
            lock_events.append(("exit", self.aid))
            return False

    fake_scraper = MagicMock()
    fake_scraper.scrape_attendance.return_value = {"courses": [{"code": "CS101", "name": "Intro", "attended": 5, "total": 5}]}
    fake_scraper.scrape_gpa.return_value = {"semesters": []}
    fake_scraper.scrape_provisional_results.return_value = {"semesters": []}
    fake_scraper.scrape_timetable.return_value = {"days": {}}
    fake_scraper.scrape_community_service.return_value = {"hours": 0}

    with app.test_client() as client:
        with patch("flask_login.utils._get_user", return_value=fake_user), \
             patch.object(LMSScraperService, "_get_account_lock", side_effect=lambda aid: TrackingLock(aid)), \
             patch.object(att_routes, "is_account_authenticated", return_value=True), \
             patch.object(att_routes.data_manager, "get_unified_dashboard", return_value={}), \
             patch.object(att_routes.scraper_manager, "get_scraper", return_value=fake_scraper), \
             patch.object(gpa_routes, "is_account_authenticated", return_value=True), \
             patch.object(gpa_routes.data_manager, "get_unified_dashboard", return_value={}), \
             patch.object(gpa_routes.scraper_manager, "get_scraper", return_value=fake_scraper), \
             patch.object(tt_routes, "is_account_authenticated", return_value=True), \
             patch.object(tt_routes.data_manager, "get_unified_dashboard", return_value={}), \
             patch.object(tt_routes.scraper_manager, "get_scraper", return_value=fake_scraper), \
             patch.object(comm_routes, "is_account_authenticated", return_value=True), \
             patch.object(comm_routes.data_manager, "get_unified_dashboard", return_value={}), \
             patch.object(comm_routes.scraper_manager, "get_scraper", return_value=fake_scraper), \
             patch.object(lms_routes, "is_account_authenticated", return_value=True), \
             patch.object(lms_routes.lms_service.scraper_service.auth_service.session_manager, "load_session_bundle", return_value=None), \
             patch.object(LMSScraperService, "_get_cached_session_entry", return_value=None), \
             patch.object(LMSScraperService, "_create_authenticated_session", return_value=MagicMock()):
            # 1. Attendance cold load & manual refresh
            lock_events.clear()
            client.get("/attendance")
            assert ("enter", account_id) in lock_events

            lock_events.clear()
            client.get("/attendance/refresh")
            assert ("enter", account_id) in lock_events

            # 2. GPA / Provisional results refresh
            lock_events.clear()
            client.get("/provisional-results/refresh")
            assert ("enter", account_id) in lock_events

            # 3. Timetable refresh
            lock_events.clear()
            client.get("/timetable/refresh")
            assert ("enter", account_id) in lock_events

            # 4. Community service refresh
            lock_events.clear()
            client.get("/community-service/refresh")
            assert ("enter", account_id) in lock_events

            # 5. LMS session warm (acquires the same per-account lock inside _get_or_create_session)
            lock_events.clear()
            r_warm = client.post("/lms/api/session/warm")
            assert r_warm.status_code == 200
            assert ("enter", account_id) in lock_events


def test_create_app_skips_local_disk_migration_when_firestore_enabled(monkeypatch):
    import app.config as cfg_mod
    from app import create_app
    from app.models.account import account_manager
    from app.services import lms_cache_service

    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("USE_FIRESTORE", "true")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-for-cold-start-check")
    monkeypatch.setenv("LMS_MCP_ENABLED", "false")
    monkeypatch.setattr(cfg_mod, "_config", None)
    monkeypatch.setattr(lms_cache_service, "_cache_service", None)

    with patch.object(account_manager, "migrate_existing_accounts_for_lms") as mock_mig, \
         patch.object(account_manager, "verify_lms_compatibility") as mock_compat:
        flask_app = create_app()

    mock_mig.assert_not_called()
    mock_compat.assert_not_called()
    assert flask_app.cache_service is lms_cache_service.get_cache_service()
    monkeypatch.setattr(cfg_mod, "_config", None)
