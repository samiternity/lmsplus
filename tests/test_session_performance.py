"""Unit tests for scraper performance optimizations: single-flight, session manager,
atomic lms_fetch recovery, CMSAccount bloat guard, non-blocking SWR, session warm,
attendance background refresh, and HTTP/2 transport routing."""

import os
import sys
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.models.account import CMSAccount
from app.routes import attendance as attendance_routes
from app.routes import lms as lms_routes
from app.services.lms_scraper_service import LMSScraperService
from app.services.lms_session_manager import LMSSessionManager
from app.utils import proxy_transport


@pytest.fixture
def isolated_mgr(tmp_path, monkeypatch):
    mgr = LMSSessionManager()
    fs_reads = {'count': 0}
    fs_writes = {'count': 0}
    fs_store = {}

    def fake_load(account_id):
        fs_reads['count'] += 1
        return fs_store.get(account_id)

    def fake_save(account_id, data):
        fs_writes['count'] += 1
        fs_store[account_id] = dict(data)
        return True

    def fake_delete(account_id):
        fs_store.pop(account_id, None)
        return True

    def fake_path(account_id):
        d = tmp_path / account_id / 'lms'
        d.mkdir(parents=True, exist_ok=True)
        return str(d / 'session_data.pkl')

    monkeypatch.setattr(mgr, '_load_from_firestore', fake_load)
    monkeypatch.setattr(mgr, '_save_to_firestore', fake_save)
    monkeypatch.setattr(mgr, '_delete_from_firestore', fake_delete)
    monkeypatch.setattr(mgr, '_get_session_data_path', fake_path)
    return mgr, fs_reads, fs_writes


def test_session_manager_combined_write_skips_preread_and_reads_from_memory(isolated_mgr):
    mgr, fs_reads, fs_writes = isolated_mgr
    account_id = 'perf-acct-1'

    ok = mgr.store_session_cookies(
        account_id,
        {'ASP.NET_SessionId': 'cms1', 'PHPSESSID': 'lms1'},
        expires_at=datetime.now() + timedelta(minutes=25),
        session_type='combined',
    )
    assert ok is True
    # Combined write must not perform a pre-read from Firestore
    assert fs_reads['count'] == 0
    assert fs_writes['count'] == 1

    # Repeated reads & bundle lookups hit memory cache (0 Firestore reads, 0 Firestore writes)
    for _ in range(5):
        cookies = mgr.load_session_cookies(account_id, 'lms')
        assert cookies == {'PHPSESSID': 'lms1'}
        bundle = mgr.load_session_bundle(account_id)
        assert bundle is not None
        assert bundle['lms_cookies'] == {'PHPSESSID': 'lms1'}
    assert fs_reads['count'] == 0
    assert fs_writes['count'] == 1


def test_single_flight_get_or_create_session_coalesces_concurrent_calls(monkeypatch):
    account_id = 'single-flight-acct'
    scraper = LMSScraperService()
    scraper.invalidate_session_cache(account_id)

    create_calls = {'count': 0}
    create_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def slow_create(self, aid, retry_count=0):
        with create_lock:
            create_calls['count'] += 1
        time.sleep(0.08)
        sess = requests.Session()
        sess.cookies.set('PHPSESSID', 'shared-session-id')
        return sess

    monkeypatch.setattr(LMSScraperService, '_create_authenticated_session', slow_create)

    results = []
    errors = []

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(scraper._get_or_create_session(account_id))
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    scraper.invalidate_session_cache(account_id)

    assert not errors
    assert len(results) == 6
    assert create_calls['count'] == 1
    assert len({id(r) for r in results}) == 1


def test_cms_account_to_dict_strips_lms_cache_to_prevent_1mb_bloat():
    acct = CMSAccount(
        cms_username='02-136262-046',
        cms_password='secret',
        account_id='acct-bloat-test',
        lms_cache={'huge_blob': 'x' * 50000},
    )
    serialized = acct.to_dict()
    assert serialized['lms_cache'] == {}


def test_make_request_uses_single_shot_atomic_lms_fetch_on_expired_session(monkeypatch):
    account_id = 'expired-atomic-acct'
    scraper = LMSScraperService()
    scraper.invalidate_session_cache(account_id)

    expired_resp = requests.Response()
    expired_resp.status_code = 200
    expired_resp.url = 'https://lms.bahria.edu.pk/Student/Login.php'
    expired_resp._content = b'<html>Please log in</html>'

    fresh_resp = requests.Response()
    fresh_resp.status_code = 200
    fresh_resp.url = 'https://lms.bahria.edu.pk/Student/Assignments.php'
    fresh_resp._content = b'<html><body><table>Assignments</table></body></html>'

    monitored_mock = Mock(return_value=expired_resp)
    atomic_mock = Mock(return_value=fresh_resp)
    legacy_create_mock = Mock(side_effect=AssertionError('Should not fall back to _create_authenticated_session'))

    monkeypatch.setattr(scraper, '_monitored_request', monitored_mock)
    monkeypatch.setattr(scraper, '_fetch_via_atomic_lms_macro', atomic_mock)
    monkeypatch.setattr(scraper, '_create_authenticated_session', legacy_create_mock)
    monkeypatch.setattr(scraper.auth_service, 'logout', Mock())
    monkeypatch.setattr(scraper.auth_service.session_manager, 'touch_lms_session_memory', Mock())

    sess = requests.Session()
    sess.worker_url = 'https://worker.example.test/?url='

    res = scraper._make_request(
        sess,
        'https://lms.bahria.edu.pk/Student/Assignments.php',
        params={'oc': 'CS101'},
        account_id=account_id,
    )

    assert res is fresh_resp
    atomic_mock.assert_called_once()
    args, kwargs = atomic_mock.call_args
    assert args[0] == account_id
    assert args[1] == 'https://lms.bahria.edu.pk/Student/Assignments.php?oc=CS101'
    legacy_create_mock.assert_not_called()


def test_swr_assignments_data_returns_stale_immediately_without_blocking_auth(monkeypatch):
    app = create_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False

    fake_account = SimpleNamespace(
        account_id='swr-acct',
        cms_username='02-136262-046',
        cms_password='secret',
    )
    fake_user = SimpleNamespace(
        id='swr-user',
        is_authenticated=True,
        account_id='swr-acct',
        cms_account=fake_account,
        last_active_at=datetime.utcnow().isoformat() + 'Z',
        get_active_account=lambda: fake_account,
        save=lambda: True,
    )

    stale_item = {'assignment_no': 1, 'title': 'HW 1'}
    monkeypatch.setattr(lms_routes, 'current_user', fake_user)
    monkeypatch.setattr(lms_routes, 'is_account_authenticated', lambda aid: True)
    monkeypatch.setattr(
        lms_routes.lms_service,
        '_get_cached_assignments',
        lambda aid, key, course, allow_stale=False: [stale_item] if allow_stale else None,
    )
    blocking_auth = Mock(side_effect=AssertionError('SWR stale hit must not block on _get_or_create_session'))
    monkeypatch.setattr(lms_routes.lms_service.scraper_service, '_get_or_create_session', blocking_auth)

    with app.test_client() as client:
        with patch('flask_login.utils._get_user', return_value=fake_user):
            resp = client.get('/lms/api/assignments/data?course=CS101&semester=20261')

    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload['success'] is True
    assert payload['from_cache'] is True
    assert payload['is_stale'] is True
    assert payload['needs_refresh'] is True
    assert payload['task_id'] is None
    assert payload['assignments'] == [stale_item]
    blocking_auth.assert_not_called()


def test_lms_session_warm_short_circuits_when_already_warm(monkeypatch):
    app = create_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False

    fake_account = SimpleNamespace(
        account_id='warm-acct',
        cms_username='02-136262-046',
        cms_password='secret',
    )
    fake_user = SimpleNamespace(
        id='warm-user',
        is_authenticated=True,
        account_id='warm-acct',
        cms_account=fake_account,
        last_active_at=datetime.utcnow().isoformat() + 'Z',
        get_active_account=lambda: fake_account,
        save=lambda: True,
    )

    monkeypatch.setattr(lms_routes, 'current_user', fake_user)
    monkeypatch.setattr(lms_routes, 'is_account_authenticated', lambda aid: True)
    monkeypatch.setattr(
        lms_routes.lms_service.scraper_service.auth_service.session_manager,
        'load_session_bundle',
        lambda aid, expiring_threshold_seconds=420: {
            'cookies': {'PHPSESSID': 'warm'},
            'lms_cookies': {'PHPSESSID': 'warm'},
            'lms_time_remaining': 1200.0,
            'expiring_soon': False,
        },
    )
    auth_mock = Mock(side_effect=AssertionError('Already-warm session should not trigger upstream auth'))
    monkeypatch.setattr(lms_routes.lms_service.scraper_service, '_get_or_create_session', auth_mock)

    with app.test_client() as client:
        with patch('flask_login.utils._get_user', return_value=fake_user):
            resp = client.post('/lms/api/session/warm', json={})

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    assert data['warmed'] is False
    assert data['status'] == 'already_warm'
    auth_mock.assert_not_called()


def test_attendance_background_refresh_skips_when_fresh_and_refreshes_when_stale(monkeypatch):
    app = create_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False

    fake_account = SimpleNamespace(account_id='att-bg-acct', cms_username='02-136262-046')
    fake_user = SimpleNamespace(
        id='att-bg-user',
        is_authenticated=True,
        cms_account=fake_account,
        get_active_account=lambda: fake_account,
    )

    monkeypatch.setattr(attendance_routes, 'current_user', fake_user)
    monkeypatch.setattr(attendance_routes, 'is_account_authenticated', lambda aid: True)

    fresh_iso = datetime.utcnow().isoformat() + 'Z'
    monkeypatch.setattr(
        attendance_routes.data_manager,
        'get_unified_dashboard',
        lambda aid: {
            'attendance_snapshot': {
                'last_updated': fresh_iso,
                'courses': [{'code': 'CS101', 'total_classes': 10, 'attended_classes': 9, 'absences': 1}],
            }
        },
    )
    scraper_mock = Mock()
    monkeypatch.setattr(attendance_routes.scraper_manager, 'get_scraper', lambda acct: scraper_mock)

    with app.test_client() as client:
        with patch('flask_login.utils._get_user', return_value=fake_user):
            resp = client.post('/attendance/api/background-refresh', json={})

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    assert data['refreshed'] is False
    assert data['fresh'] is True
    scraper_mock.scrape_attendance.assert_not_called()

    # Now make snapshot stale (2 hours old) and verify scrape runs + detects change
    stale_iso = (datetime.utcnow() - timedelta(hours=2)).isoformat() + 'Z'
    monkeypatch.setattr(
        attendance_routes.data_manager,
        'get_unified_dashboard',
        lambda aid: {
            'attendance_snapshot': {
                'last_updated': stale_iso,
                'courses': [{'code': 'CS101', 'total_classes': 10, 'attended_classes': 9, 'absences': 1}],
            }
        },
    )
    scraper_mock.scrape_attendance.return_value = {
        'last_updated': fresh_iso,
        'overall_percentage': 81.8,
        'courses': [{'code': 'CS101', 'name': 'Intro', 'total_classes': 11, 'attended_classes': 9, 'absences': 2, 'attendance_percentage': 81.8}],
    }

    with app.test_client() as client:
        with patch('flask_login.utils._get_user', return_value=fake_user):
            resp2 = client.post('/attendance/api/background-refresh', json={})

    assert resp2.status_code == 200
    data2 = resp2.get_json()
    assert data2['success'] is True
    assert data2['refreshed'] is True
    assert data2['changed'] is True
    scraper_mock.scrape_attendance.assert_called_once_with('02-136262-046')


def test_proxy_request_routes_real_session_through_http2_client(monkeypatch):
    key = 'a' * 64
    monkeypatch.setenv('LMS_WORKER_ORIGIN', 'https://worker.example.test')
    monkeypatch.setenv('LMS_WORKER_PROXY_KEY', key)
    monkeypatch.setenv('USE_HTTP2_PROXY', 'true')

    fake_httpx_resp = Mock()
    fake_httpx_resp.status_code = 200
    fake_httpx_resp.headers = proxy_transport.httpx.Headers({'X-Edge-Colo': 'KHI', 'X-Edge-Timing': '{"total_ms":12}'})
    fake_httpx_resp.url = 'https://worker.example.test/?macro=true'
    fake_httpx_resp.reason_phrase = 'OK'
    fake_httpx_resp.encoding = 'utf-8'
    fake_httpx_resp.cookies = {}
    fake_httpx_resp.text = 'ok'
    fake_httpx_resp.content = b'ok'

    fake_client = Mock()
    fake_client.request.return_value = fake_httpx_resp
    monkeypatch.setattr(proxy_transport, '_get_http2_client', lambda: fake_client)

    session = requests.Session()
    session.cookies.set('PHPSESSID', 'sess123')
    resp = proxy_transport.proxy_request(
        session.post,
        'https://worker.example.test/?macro=true',
        json={'action': 'lms_gateway'},
        timeout=10,
    )

    assert resp.status_code == 200
    assert resp.headers['X-Edge-Colo'] == 'KHI'
    assert resp.text == 'ok'
    fake_client.request.assert_called_once()
    call_args, call_kwargs = fake_client.request.call_args
    assert call_args == ('POST', 'https://worker.example.test/?macro=true')
    assert call_kwargs['headers']['X-LMS-Proxy-Key'] == key
    assert 'PHPSESSID=sess123' in call_kwargs['headers']['Cookie']


def test_fetch_lms_page_uses_single_shot_lms_fetch_when_session_cold(monkeypatch):
    account_id = 'cold-lms-fetch-acct'
    scraper = LMSScraperService()
    scraper.invalidate_session_cache(account_id)

    monkeypatch.setattr(scraper.auth_service.session_manager, 'load_session_bundle', lambda aid: None)
    monkeypatch.setattr(scraper.auth_service.session_manager, 'touch_lms_session_memory', Mock())

    fake_resp = requests.Response()
    fake_resp.status_code = 200
    fake_resp._content = b'<html><select id="semesterId"><option value="20261">Spring</option></select></html>'
    atomic_mock = Mock(return_value=fake_resp)
    gateway_mock = Mock(side_effect=AssertionError('Cold session should use lms_fetch directly, not 2-hop gateway'))

    monkeypatch.setattr(scraper, '_fetch_via_atomic_lms_macro', atomic_mock)
    monkeypatch.setattr(LMSScraperService, '_create_authenticated_session', gateway_mock)

    res = scraper._fetch_lms_page(account_id, 'https://lms.bahria.edu.pk/Student/Assignments.php', {'s': '20261'})

    assert res is fake_resp
    atomic_mock.assert_called_once_with(account_id, 'https://lms.bahria.edu.pk/Student/Assignments.php?s=20261')
    gateway_mock.assert_not_called()


def test_create_authenticated_session_atomic_gateway_does_not_hit_time_unbound_local(monkeypatch):
    monkeypatch.setenv('LMS_WORKER_ORIGIN', 'https://worker.example.test')
    monkeypatch.setenv('LMS_WORKER_PROXY_KEY', 'a' * 64)
    account_id = 'warm-atomic-gw-acct'
    scraper = LMSScraperService()
    scraper.invalidate_session_cache(account_id)

    monkeypatch.setattr(scraper, '_try_cached_session', lambda aid: None)

    fake_account = Mock()
    fake_account.cms_username = '02-136242-013'
    fake_account.cms_password = 'secret'
    fake_account.institute_id = '2'

    monkeypatch.setattr(scraper, '_resolve_cms_account', lambda aid: fake_account)
    monkeypatch.setattr(scraper, '_store_session_cookies', Mock())
    monkeypatch.setattr(
        'app.services.lms_scraper_service.macro_endpoints',
        lambda *a, **kw: [('Cloudflare', 'https://worker.example.test/?macro=true', 10)],
    )

    fake_resp = requests.Response()
    fake_resp.status_code = 200
    fake_resp._content = b''
    fake_resp.headers['X-Final-Url'] = 'https://lms.bahria.edu.pk/Student/Dashboard.php'
    fake_resp.headers['X-Proxy-Set-Cookie'] = 'PHPSESSID=warm123; Path=/'
    fake_resp.headers['X-Edge-Colo'] = 'ORD'
    fake_resp.headers['X-Edge-Timing'] = '{"total_ms":1800,"skipped_dashboard":true}'

    proxy_mock = Mock(return_value=fake_resp)
    monkeypatch.setattr('app.services.lms_scraper_service.proxy_request', proxy_mock)
    monkeypatch.setattr(
        scraper,
        '_perform_cms_login',
        Mock(side_effect=AssertionError('Should not fall back to legacy CMS login when atomic gateway succeeds')),
    )

    session = scraper._create_authenticated_session(account_id)

    assert isinstance(session, requests.Session)
    assert session.cookies.get('PHPSESSID') == 'warm123'
    proxy_mock.assert_called_once()


def test_static_asset_cache_headers_versioned_and_unversioned(monkeypatch):
    monkeypatch.setenv('APP_ENV', 'testing')
    monkeypatch.setenv('USE_FIRESTORE', 'false')
    monkeypatch.setenv('SECRET_KEY', 'test-secret-key-for-static-headers')
    from app import create_app

    app = create_app()
    client = app.test_client()

    res_versioned = client.get('/static/js/main.js?v=2')
    assert res_versioned.status_code == 200
    assert res_versioned.headers.get('Cache-Control') == 'public, max-age=31536000, immutable'

    res_unversioned = client.get('/static/js/main.js')
    assert res_unversioned.status_code == 200
    assert res_unversioned.headers.get('Cache-Control') == 'public, max-age=86400, stale-while-revalidate=604800'


def test_lms_service_get_cached_options_non_blocking():
    from app.services.lms_service import LMSService

    svc = LMSService()
    account_id = 'opts-cache-test-acct'
    assert svc.get_cached_options(account_id, 'assignments') is None

    sample = {
        'semesters': [{'code': 'S1', 'name': 'Fall 2026'}],
        'courses': [{'code': 'C1', 'name': 'Algorithms'}],
    }
    svc._memory_cache[f'assignments_options:{account_id}'] = (datetime.now() + timedelta(hours=1), sample)
    assert svc.get_cached_options(account_id, 'assignments') == sample

    svc._memory_cache[f'assignments_options:{account_id}'] = (datetime.now() - timedelta(minutes=1), sample)
    assert svc.get_cached_options(account_id, 'assignments') is None


def test_snapshot_age_seconds_uses_freshest_of_last_updated_and_scraped_at():
    from app.routes.attendance import _snapshot_age_seconds
    from datetime import timezone as dt_tz

    old_iso = (datetime.now(dt_tz.utc) - timedelta(days=10)).isoformat().replace('+00:00', 'Z')
    fresh_iso = (datetime.now(dt_tz.utc) - timedelta(seconds=30)).isoformat().replace('+00:00', 'Z')

    # Even when unified.last_updated is 10 days old, a recent scraped_at on attendance_snapshot is respected
    age = _snapshot_age_seconds({'scraped_at': fresh_iso}, {'last_updated': old_iso})
    assert 0 <= age < 120

