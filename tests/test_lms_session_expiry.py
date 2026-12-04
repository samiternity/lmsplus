"""Unit tests for LMS vs CMS session isolation and expiry enforcement."""

import json
import os
import pickle
import sys
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.services.lms_scraper_service import LMSScraperService
from app.services.lms_session_manager import LMSSessionManager


@pytest.fixture
def isolated_session_manager(tmp_path, monkeypatch):
    """Return an LMSSessionManager writing strictly to a temp directory."""
    mgr = LMSSessionManager()
    monkeypatch.setattr(mgr, '_load_from_firestore', lambda account_id: None)
    monkeypatch.setattr(mgr, '_save_to_firestore', lambda account_id, data: True)
    monkeypatch.setattr(mgr, '_delete_from_firestore', lambda account_id: True)

    def _session_path(account_id: str) -> str:
        acct_dir = tmp_path / account_id / 'lms'
        acct_dir.mkdir(parents=True, exist_ok=True)
        return str(acct_dir / 'session_data.pkl')

    monkeypatch.setattr(mgr, '_get_session_data_path', _session_path)
    return mgr


def test_cms_save_does_not_extend_or_resurrect_expired_lms_session(isolated_session_manager):
    mgr = isolated_session_manager
    account_id = 'test-account-1'

    past = datetime.now() - timedelta(minutes=5)
    assert mgr.store_session_cookies(
        account_id,
        {'ASP.NET_SessionId': 'old-cms', 'PHPSESSID': 'dead-lms'},
        expires_at=past,
        session_type='combined',
    )

    future = datetime.now() + timedelta(hours=2)
    assert mgr.store_session_cookies(
        account_id,
        {'ASP.NET_SessionId': 'fresh-cms'},
        expires_at=future,
        session_type='cms',
    )

    assert mgr.is_session_valid(account_id) is True
    assert mgr.is_lms_session_valid(account_id) is False
    assert mgr.get_lms_cookies(account_id) == {}
    all_cookies = mgr.load_session_cookies(account_id, 'all')
    assert 'PHPSESSID' not in all_cookies
    assert all_cookies.get('ASP.NET_SessionId') == 'fresh-cms'


def test_cms_save_preserves_unexpired_lms_cookies_without_extending_lms_ttl(isolated_session_manager):
    mgr = isolated_session_manager
    account_id = 'test-account-2'

    lms_exp = datetime.now() + timedelta(minutes=15)
    assert mgr.store_session_cookies(
        account_id,
        {'ASP.NET_SessionId': 'cms-1', 'PHPSESSID': 'live-lms'},
        expires_at=lms_exp,
        session_type='combined',
    )

    cms_exp = datetime.now() + timedelta(hours=2)
    assert mgr.store_session_cookies(
        account_id,
        {'ASP.NET_SessionId': 'cms-2'},
        expires_at=cms_exp,
        session_type='cms',
    )

    info = mgr.get_session_info(account_id)
    assert info is not None
    assert info['lms_expires_at'] <= lms_exp + timedelta(seconds=1)
    assert mgr.is_lms_session_valid(account_id) is True


def test_legacy_record_without_lms_expiry_expires_after_25_minutes(isolated_session_manager):
    mgr = isolated_session_manager
    account_id = 'test-account-legacy'

    path = mgr._get_session_data_path(account_id)
    old_created = datetime.now() - timedelta(minutes=40)
    future_cms = datetime.now() + timedelta(hours=2)
    legacy_record = {
        'account_id': account_id,
        'created_at': old_created.isoformat(),
        'expires_at': future_cms.isoformat(),
        'last_accessed': datetime.now().isoformat(),
        'session_type': 'combined',
        'cms_cookies': {'ASP.NET_SessionId': 'cms'},
        'lms_cookies': {'PHPSESSID': 'stale-legacy'},
        'cookies': {'ASP.NET_SessionId': 'cms', 'PHPSESSID': 'stale-legacy'},
    }
    with open(path, 'wb') as f:
        pickle.dump(legacy_record, f)

    assert mgr.is_session_valid(account_id) is True
    assert mgr.is_lms_session_valid(account_id) is False


def test_try_cached_session_rejects_cms_only_or_missing_phpsessid(isolated_session_manager, monkeypatch):
    mgr = isolated_session_manager
    account_id = 'test-account-cms-only'
    mgr.store_session_cookies(
        account_id,
        {'ASP.NET_SessionId': 'cms-only'},
        expires_at=datetime.now() + timedelta(hours=1),
        session_type='cms',
    )

    scraper = LMSScraperService()
    monkeypatch.setattr(scraper.auth_service, 'session_manager', mgr)
    monkeypatch.setattr(scraper.auth_service, 'get_session_cookies', lambda aid: mgr.load_session_cookies(aid, 'all'))

    assert scraper._try_cached_session(account_id) is None


def test_upload_token_refresh_clears_cached_session():
    app = create_app()
    app.config['TESTING'] = True
    app.config['LOGIN_DISABLED'] = True
    app.config['SECRET_KEY'] = 'test-secret-key'
    app.config['WTF_CSRF_ENABLED'] = False
    client = app.test_client()

    mock_account = Mock()
    mock_account.account_id = 'acct-upload-1'
    mock_account.cms_username = '02-136242-013'
    mock_account.cms_password = 'secret'
    mock_user = Mock()
    mock_user.id = 'user-1'
    mock_user.is_authenticated = True
    mock_user.get_active_account = Mock(return_value=mock_account)

    mock_session = Mock()
    mock_session.cookies.get_dict.return_value = {'PHPSESSID': 'fresh-php'}

    with client.session_transaction() as sess:
        sess['_user_id'] = 'user-1'
        sess['authenticated_accounts'] = ['acct-upload-1']

    with patch('app.routes.lms.current_user', mock_user), \
         patch('app.routes.lms.get_active_account_id', return_value='acct-upload-1'), \
         patch('app.routes.lms.file_worker_origin', return_value='https://worker.example.test'), \
         patch('app.utils.download_token.generate_download_token', return_value='tok-123'), \
         patch('app.services.lms_session_manager.LMSSessionManager.clear_session', return_value=True) as mock_clear, \
         patch('app.services.lms_scraper_service.LMSScraperService.invalidate_session_cache') as mock_invalidate, \
         patch('app.services.lms_scraper_service.LMSScraperService._create_authenticated_session', return_value=mock_session) as mock_create:
        resp = client.post(
            '/lms/api/assignments/upload-token',
            data=json.dumps({'refresh': True}),
            content_type='application/json',
        )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    assert data['upload_url'] == 'https://worker.example.test/upload?token=tok-123'
    mock_invalidate.assert_called_once_with('acct-upload-1')
    mock_clear.assert_called_once_with('acct-upload-1')
    mock_create.assert_called_once_with('acct-upload-1')
