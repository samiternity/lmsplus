"""Phase 3 tests: cold-load reduction, zero-Firestore hot paths, instant course picker,
speculative options prefetch, and rotated-token auto-recovery.
"""

from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.models.account import CMSAccount, User
from app.services.lms_scraper_service import LMSScraperService
from app.services.lms_service import LMSService


def test_lazy_asgi_import_skips_mcp_and_pydantic():
    """Importing asgi must not pull in mcp or pydantic on cold boot (even with LMS_MCP_ENABLED=true)."""
    import os
    env = dict(os.environ)
    env["LMS_MCP_ENABLED"] = "true"
    env["APP_URL"] = "https://lmsplus.xyz"
    env["LMS_MCP_WORKER_URL"] = "https://worker.example.test"
    env["LMS_MCP_DOWNLOAD_KEY"] = "a" * 64
    env["LMS_MCP_ALLOWED_ACCOUNTS"] = "acc-1"
    code = (
        "import sys, asgi; "
        "loaded = [m for m in sys.modules if m == 'mcp' or m.startswith('mcp.')]; "
        "assert not loaded, f'Unexpected mcp modules: {loaded}'; "
        "assert 'pydantic' not in sys.modules, 'Unexpected pydantic import'; "
        "assert 'lms_mcp_loader' in asgi.flask_app.extensions"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_healthz_endpoint_zero_firestore_and_exempt():
    """GET /healthz returns 200 ok with zero auth or Firestore calls."""
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()

    with patch("app.models.account.User.get", side_effect=AssertionError("User.get must not run")), \
         patch("app.utils.enhanced_scraper.scraper_manager.get_sync_status", side_effect=AssertionError("get_sync_status must not run")):
        for path in ("/ping", "/healthz"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.get_data(as_text=True) == "ok"


def test_lazy_asgi_wrapper_routes_web_directly_and_inits_mcp_on_demand():
    """Lazy ASGI wrapper serves web routes without calling runtime loader, then lazily loads MCP on /mcp."""
    import asyncio
    from flask import Flask
    from lms_mcp.asgi import create_asgi_app

    flask_app = Flask(__name__)

    @flask_app.route("/healthz")
    def healthz():
        return "ok", 200

    loader_calls = []

    class FakeGuard:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            })
            await send({"type": "http.response.body", "body": b'{"mcp":"lazy-ok"}'})

    def fake_loader():
        loader_calls.append(1)
        return MagicMock()

    async def fake_http(scope, receive, send, app):
        messages = []

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            messages.append(msg)

        await app(scope, _recv, _send)
        return messages

    wrapped = create_asgi_app(flask_app, runtime=fake_loader, lazy=True)

    async def run_checks():
        # 1. Normal web route must NOT invoke fake_loader
        web_scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/healthz",
            "raw_path": b"/healthz",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
        web_msgs = await fake_http(web_scope, None, None, wrapped)
        assert web_msgs[0]["status"] == 200
        assert loader_calls == []

        # 2. MCP path lazily triggers fake_loader once
        fake_student = MagicMock()
        fake_student.router.routes = []

        with patch("lms_mcp.server.build_student_server", return_value=fake_student), \
             patch("lms_mcp.http_security.ConnectorHTTPGuard", side_effect=lambda inner, origin: FakeGuard(inner)):
            mcp_scope = {**web_scope, "path": "/mcp", "raw_path": b"/mcp"}
            mcp_msgs = await fake_http(mcp_scope, None, None, wrapped)
            assert mcp_msgs[0]["status"] == 200
            assert len(loader_calls) == 1
            # Second MCP call reuses initialized app (still 1 loader call)
            await fake_http(mcp_scope, None, None, wrapped)
            assert len(loader_calls) == 1

    asyncio.run(run_checks())


async def _async_noop(*_args, **_kwargs):
    return None


def test_cms_account_fetched_name_prefers_student_name_without_firestore():
    """CMSAccount.fetched_name returns student_name directly without touching data_manager."""
    acct = CMSAccount(
        account_id="acc-name-1",
        cms_username="02-131232-001",
        cms_password="pw",
        student_name="Sami Student",
    )
    with patch("app.utils.data_manager.data_manager.load_account_data", side_effect=AssertionError("must not query")):
        assert acct.fetched_name == "Sami Student"

    acct_empty = CMSAccount(
        account_id="acc-name-2",
        cms_username="02-131232-002",
        cms_password="pw",
        student_name="",
    )
    with patch("app.utils.data_manager.data_manager.load_account_data", return_value={"name": "Fallback Name"}) as mock_load:
        assert acct_empty.fetched_name == "Fallback Name"
        mock_load.assert_called_once()


def test_resolve_enrollment_uses_request_context_without_firestore():
    """resolve_enrollment checks Flask current_user before querying Firestore."""
    from flask import Flask, g
    from app.utils import lms_logger

    app = Flask(__name__)
    acct_uuid = "11111111-2222-3333-4444-555555555555"
    lms_logger._account_enrollment_cache.pop(acct_uuid, None)

    fake_user = MagicMock(
        is_authenticated=True,
        account_id=acct_uuid,
        cms_account=MagicMock(account_id=acct_uuid, cms_username="02-131232-099"),
    )
    with app.test_request_context("/lms/api/lecture-notes/options"):
        g.cms_id = None
        with patch("flask_login.current_user", fake_user), \
             patch("app.models.account.User.get_by_account_id", side_effect=AssertionError("must not query User")):
            assert lms_logger.resolve_enrollment(acct_uuid) == "02-131232-099"


def test_load_user_readonly_cache_and_invalidation():
    """User readonly cache returns cached user within TTL and evicts immediately on save/invalidate."""
    User.invalidate_readonly_cache()
    user = User(id="u-cache-1", username="u1", email="u1@test.local")
    User.cache_readonly(user)

    assert User.get_readonly_cached("u-cache-1", max_age_seconds=15.0) is user
    assert User.get_readonly_cached("u-cache-1", max_age_seconds=0.0) is None

    User.cache_readonly(user)
    with patch("app.models.account.account_manager.load_users", return_value={}), \
         patch("app.models.account.account_manager.save_users", return_value=True):
        user.save()
    assert User.get_readonly_cached("u-cache-1", max_age_seconds=15.0) is None


def test_utility_processor_skips_firestore_on_non_sync_pages():
    """utility_processor skips Firestore sync_status on /lms/lectures unless sync is active."""
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    fake_account = CMSAccount(
        account_id="acc-util-1",
        cms_username="02-131232-001",
        cms_password="pw",
        student_name="Test Student",
    )
    fake_user = User(id="u-util-1", username="u1", email="u1@test.local", cms_account=fake_account)

    # Grab utility_processor registered on app
    processors = app.template_context_processors[None]
    util_fn = next(fn for fn in processors if fn.__name__ == "utility_processor")

    with app.test_request_context("/lms/lectures"):
        with patch("flask_login.current_user", fake_user), \
             patch("app.utils.enhanced_scraper.scraper_manager.has_active_sync", return_value=False), \
             patch("app.utils.enhanced_scraper.scraper_manager.get_sync_status", side_effect=AssertionError("must not read Firestore")):
            ctx = util_fn()
            assert ctx["is_syncing"] is False

    # When session['sync_in_progress'] is True, it DOES check get_sync_status and clears the flag when done
    with app.test_request_context("/lms/lectures"):
        from flask import session
        session["sync_in_progress"] = True
        with patch("flask_login.current_user", fake_user), \
             patch("app.utils.enhanced_scraper.scraper_manager.has_active_sync", return_value=False), \
             patch("app.utils.enhanced_scraper.scraper_manager.get_sync_status", return_value={"is_syncing": False, "progress": 100}) as mock_get:
            ctx = util_fn()
            mock_get.assert_called_once_with("acc-util-1")
            assert ctx["is_syncing"] is False
            assert "sync_in_progress" not in session


def test_configure_session_is_lazy_and_proxy_resolves_worker_lazily():
    """_configure_session never reads proxy_state; _proxy resolves worker_url only when needed."""
    scraper = LMSScraperService()
    with patch.object(scraper, "_select_worker", side_effect=AssertionError("must not select worker eagerly")):
        sess = scraper._configure_session(MagicMock(headers={}), "acc-lazy-w")
        assert sess.account_id == "acc-lazy-w"

    import requests
    real_sess = scraper._configure_session(requests.Session(), "acc-lazy-w")
    assert getattr(real_sess, "worker_url", None) is None
    with patch.object(scraper, "_select_worker", return_value="https://cf.example.test/?url=") as mock_sel:
        proxied = scraper._proxy("https://lms.bahria.edu.pk/Student/LectureNotes.php", session=real_sess)
        mock_sel.assert_called_once_with("acc-lazy-w")
        assert proxied.startswith("https://cf.example.test/?url=")
        # Cached on session for subsequent calls
        scraper._proxy("https://lms.bahria.edu.pk/Student/Assignments.php", session=real_sess)
        assert mock_sel.call_count == 1


def test_proxy_manager_cold_non_pytest_uses_optimistic_defaults_and_async_refresh(monkeypatch):
    """Outside pytest, cold _get_state avoids blocking Firestore read and refreshes asynchronously."""
    from app.utils.proxy_manager import FirestoreProxyManager

    mgr = FirestoreProxyManager()
    fake_fs = MagicMock()
    fake_fs.is_available.return_value = True
    fake_fs.get_document.return_value = {"workers": ["https://cf.example.test/?url="], "dead_workers": {}}
    mgr.fs = fake_fs

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with patch("app.utils.proxy_manager.proxy_workers", return_value=["https://cf.example.test/?url="]), \
         patch.object(mgr, "_refresh_state_async") as mock_async:
        state = mgr._get_state()
        assert state["workers"] == ["https://cf.example.test/?url="]
        fake_fs.get_document.assert_not_called()
        mock_async.assert_called_once()

    # mark_dead stays synchronous
    mgr._local_state = None
    mgr._last_poll = 0
    with patch("app.utils.proxy_manager.proxy_workers", return_value=["https://cf.example.test/?url="]):
        mgr.mark_dead("https://cf.example.test/?url=")
    fake_fs.get_document.assert_called_once()


def test_lms_service_persists_options_with_change_detection_and_hydrates_from_persistent():
    """Fresh options persist into user_dashboards.lms_options, skip duplicate writes, and hydrate on cold boot."""
    lms = LMSService()
    account_id = "acc-persist-opts"
    opts = {
        "semesters": [{"code": "S1", "name": "Spring 2026"}],
        "courses": [{"code": "C1", "name": "Operating Systems"}],
    }
    saved_docs = {}

    def fake_get_dashboard(acct_id, bypass_cache=False):
        return saved_docs.get(acct_id)

    def fake_save_dashboard(acct_id, payload, merge=True):
        cur = dict(saved_docs.get(acct_id) or {})
        cur.update(payload)
        saved_docs[acct_id] = cur
        return True

    with patch.object(lms, "_ensure_valid_session"), \
         patch.object(lms.scraper_service, "get_lecture_notes_options", return_value=opts), \
         patch("app.utils.data_manager.data_manager.get_unified_dashboard", side_effect=fake_get_dashboard), \
         patch("app.utils.data_manager.data_manager.save_unified_dashboard", side_effect=fake_save_dashboard) as mock_save:
        res = lms.get_lecture_notes_options(account_id)
        assert res == opts
        assert mock_save.call_count == 1
        assert "lecture_notes" in saved_docs[account_id]["lms_options"]

        # Same options after RAM clear -> change detection skips Firestore write
        lms._memory_cache.clear()
        lms._persisted_options_sig.clear()
        lms.get_lecture_notes_options(account_id)
        assert mock_save.call_count == 1

    # Simulate cold container restart (new LMSService with empty RAM cache)
    cold_lms = LMSService()
    with patch("app.utils.data_manager.data_manager.get_unified_dashboard", side_effect=fake_get_dashboard):
        hydrated = cold_lms.get_cached_options(account_id, "lecture_notes")
        assert hydrated is not None
        assert hydrated["semesters"] == opts["semesters"]
        assert hydrated["courses"] == opts["courses"]
        assert hydrated["from_persistent"] is True

        # >14 days old persistent cache must be rejected
        saved_docs[account_id]["lms_options"]["lecture_notes"]["updated_at"] = (
            datetime.now(timezone.utc) - timedelta(days=15)
        ).isoformat()
        assert cold_lms.get_cached_options(account_id, "lecture_notes") is None


def test_lms_service_speculative_options_prefetch_coalesces_single_flight():
    """start_options_prefetch runs once in background and get_lecture_notes_options joins the Future."""
    lms = LMSService()
    account_id = "acc-prefetch-1"
    fake_acct = CMSAccount(
        account_id=account_id,
        cms_username="02-131232-055",
        cms_password="secret",
    )
    started = threading.Event()
    release = threading.Event()
    scrape_calls = []
    expected_opts = {
        "semesters": [{"code": "S26", "name": "Spring 2026"}],
        "courses": [{"code": "CS1", "name": "Networks"}],
    }

    def slow_scrape(acct_id):
        # Verify thread-local CMS account is bound with 0 Firestore lookups
        with patch("app.models.account.User.get_by_account_id", side_effect=AssertionError("must not query User")):
            resolved = lms.scraper_service._resolve_cms_account(acct_id)
            assert resolved is fake_acct
        scrape_calls.append(acct_id)
        started.set()
        release.wait(timeout=3.0)
        return expected_opts

    with patch.object(lms.scraper_service, "has_warm_session", return_value=False), \
         patch.object(lms.scraper_service, "get_lecture_notes_options", side_effect=slow_scrape), \
         patch.object(lms, "_persist_options_async"), \
         patch.object(lms, "_ensure_valid_session"):
        assert lms.start_options_prefetch(account_id, "lecture_notes", cms_account=fake_acct) is True
        # Second concurrent prefetch call coalesces onto the same in-flight Future
        assert lms.start_options_prefetch(account_id, "lecture_notes", cms_account=fake_acct) is True
        assert started.wait(timeout=2.0)

        release.set()
        result = lms.get_lecture_notes_options(account_id)
        assert result == expected_opts
        assert len(scrape_calls) == 1


def test_rotated_token_auto_recovery_across_lectures_assignments_and_quizzes():
    """When Bahria rotates a course token, matching course_name triggers one clean retry with the fresh token."""
    scraper = LMSScraperService()
    account_id = "acc-rotated-1"

    stale_html = """
    <html><body>
      <select id="semesterId"><option value="NEW_SEM" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="">Select Course</option>
        <option value="NEW_TOKEN_99">Computer Networks</option>
      </select>
      <table><tr><th>No</th><th>Title</th></tr></table>
    </body></html>
    """
    fresh_lecture_html = """
    <html><body>
      <select id="semesterId"><option value="NEW_SEM" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="NEW_TOKEN_99" selected>Computer Networks</option>
      </select>
      <table class="table lecture-table">
        <thead><tr><th>Week #</th><th>Lecture Title</th><th>Lecture File(s)</th><th>Self Recorded Video</th><th>Other Video</th><th>Remarks</th></tr></thead>
        <tbody><tr><td>1</td><td>Intro Slides</td><td><a href="/Student/Download.php?f=1">Download</a></td><td>-</td><td>-</td><td>OK</td></tr></tbody>
      </table>
    </body></html>
    """
    fresh_quiz_html = """
    <html><body>
      <select id="semesterId"><option value="NEW_SEM" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="NEW_TOKEN_99" selected>Computer Networks</option>
      </select>
      <table>
        <tr><th>Quiz No</th><th>Title</th><th>Quiz</th><th>Marks</th><th>Solution</th></tr>
        <tr><td>1</td><td>Quiz 1</td><td>-</td><td>9/10</td><td>-</td></tr>
      </table>
    </body></html>
    """
    fresh_asg_html = """
    <html><body>
      <select id="semesterId"><option value="NEW_SEM" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="NEW_TOKEN_99" selected>Computer Networks</option>
      </select>
      <table class="table">
        <thead><tr><th>Assignment No</th><th>Title</th><th>Assignment</th><th>Submission</th><th>Extended</th><th>Marks</th><th>Comments</th><th>Action</th><th>Deadline</th></tr></thead>
        <tbody><tr><td>1</td><td>Lab 1</td><td>-</td><td>-</td><td>-</td><td>10</td><td>-</td><td>-</td><td>30 December 2030</td></tr></tbody>
      </table>
    </body></html>
    """

    def make_resp(html):
        r = MagicMock(status_code=200, text=html, url="https://lms.bahria.edu.pk/Student/Page.php", is_redirect=False)
        r.raise_for_status = MagicMock()
        return r

    # 1. Lecture notes recovery
    lec_calls = []
    def fake_fetch_lec(_acct, _url, params):
        lec_calls.append(dict(params))
        return make_resp(stale_html if params.get("oc") == "OLD_TOKEN" else fresh_lecture_html)

    with patch.object(scraper, "_fetch_lms_page", side_effect=fake_fetch_lec):
        notes = scraper.scrape_course_lecture_notes(
            account_id, "OLD_SEM", "OLD_TOKEN", expected_course_name="Computer Networks"
        )
    assert len(lec_calls) == 2
    assert lec_calls[1] == {"s": "NEW_SEM", "oc": "NEW_TOKEN_99"}
    assert len(notes) == 1
    assert notes[0].title == "Intro Slides"

    # 2. Assignments recovery
    asg_calls = []
    def fake_fetch_asg(_acct, _url, params):
        asg_calls.append(dict(params))
        return make_resp(stale_html if params.get("oc") == "OLD_TOKEN" else fresh_asg_html)

    with patch.object(scraper, "_fetch_lms_page", side_effect=fake_fetch_asg):
        asgs = scraper.scrape_course_assignments(
            account_id, "OLD_SEM", "OLD_TOKEN", expected_course_name="Computer Networks"
        )
    assert len(asg_calls) == 2
    assert asg_calls[1] == {"s": "NEW_SEM", "oc": "NEW_TOKEN_99"}
    assert len(asgs) == 1
    assert asgs[0].title == "Lab 1"

    # 3. Quizzes recovery
    quiz_calls = []
    def fake_fetch_quiz(_acct, _url, params):
        quiz_calls.append(dict(params))
        return make_resp(stale_html if params.get("oc") == "OLD_TOKEN" else fresh_quiz_html)

    with patch.object(scraper, "_fetch_lms_page", side_effect=fake_fetch_quiz):
        quizzes = scraper.scrape_course_quizzes(
            account_id, "OLD_SEM", "OLD_TOKEN", expected_course_name="Computer Networks"
        )
    assert len(quiz_calls) == 2
    assert quiz_calls[1] == {"s": "NEW_SEM", "oc": "NEW_TOKEN_99"}
    assert len(quizzes) == 1
    assert quizzes[0].title == "Quiz 1"


def test_templates_non_blocking_head_and_14d_ttl():
    """Verify Chart.js removed from base.html and LMS pages have early fetch + 14-day SWR + deferred TomSelect."""
    base_html = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert "chart.js" not in base_html.lower()
    results_html = Path("app/templates/provisional_results.html").read_text(encoding="utf-8")
    assert "chart.js" in results_html.lower()

    for path, early_var in [
        ("app/templates/lms_lecture_notes_new.html", "__EARLY_LECTURE_OPTIONS__"),
        ("app/templates/lms_assignments_new.html", "__EARLY_ASSIGNMENT_OPTIONS__"),
        ("app/templates/lms_quizzes.html", "__EARLY_QUIZ_OPTIONS__"),
    ]:
        text = Path(path).read_text(encoding="utf-8")
        assert early_var in text, f"Missing early fetch var {early_var} in {path}"
        assert "tom-select.complete.min.js" in text
        assert "defer" in text
        assert "from_persistent" in text or path.endswith("lms_quizzes.html")


def test_lazy_asgi_lifespan_clean_shutdown_with_anyio_task_group():
    """Lazily initialized MCP sub-app enters and exits its anyio task group in the SAME task on shutdown."""
    import asyncio
    from contextlib import asynccontextmanager
    import anyio
    from flask import Flask
    from lms_mcp.asgi import create_asgi_app

    flask_app = Flask(__name__)
    entered = []
    exited = []

    @asynccontextmanager
    async def fake_lifespan(_app):
        async with anyio.create_task_group():
            entered.append(asyncio.current_task())
            try:
                yield
            finally:
                exited.append(asyncio.current_task())

    class FakeGuard:
        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    fake_student = MagicMock()
    fake_student.router.routes = []
    fake_student.router.lifespan_context = fake_lifespan

    wrapped = create_asgi_app(flask_app, runtime=lambda: MagicMock(), lazy=True)

    async def run_lifecycle():
        in_q = asyncio.Queue()
        out_msgs = []
        await in_q.put({"type": "lifespan.startup"})

        async def recv():
            return await in_q.get()

        async def send(msg):
            out_msgs.append(msg)

        lifespan_task = asyncio.create_task(wrapped({"type": "lifespan"}, recv, send))
        while not any(m["type"] == "lifespan.startup.complete" for m in out_msgs):
            await asyncio.sleep(0.01)

        with patch("lms_mcp.server.build_student_server", return_value=fake_student), \
             patch("lms_mcp.http_security.ConnectorHTTPGuard", side_effect=lambda inner, origin: FakeGuard()):
            http_msgs = []
            async def h_recv():
                return {"type": "http.request", "body": b"", "more_body": False}
            async def h_send(msg):
                http_msgs.append(msg)
            await wrapped(
                {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "GET", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp",
                    "query_string": b"", "headers": [], "client": ("127.0.0.1", 1), "server": ("test", 80),
                },
                h_recv,
                h_send,
            )
            assert http_msgs[0]["status"] == 200

        await in_q.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(lifespan_task, timeout=3.0)
        assert any(m["type"] == "lifespan.shutdown.complete" for m in out_msgs)
        assert len(entered) == 1 and len(exited) == 1
        assert entered[0] is exited[0]

    asyncio.run(run_lifecycle())


def test_persisted_options_refresh_updated_at_after_7_days_even_when_unchanged():
    """Unchanged options older than 7 days must refresh updated_at so 14-day cache never permanently expires."""
    lms = LMSService()
    account_id = "acc-refresh-ts"
    opts = {
        "semesters": [{"code": "S1", "name": "Spring 2026"}],
        "courses": [{"code": "C1", "name": "Operating Systems"}],
    }
    old_ts = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    doc = {"lms_options": {"lecture_notes": {**opts, "updated_at": old_ts}}}
    saved = []

    with patch("app.utils.data_manager.data_manager.get_unified_dashboard", return_value=doc), \
         patch("app.utils.data_manager.data_manager.save_unified_dashboard", side_effect=lambda aid, d, merge=True: (saved.append(d), True)[1]):
        lms._persist_options_now(account_id, "lecture_notes", opts, lms._options_signature(opts))

    assert len(saved) == 1
    assert saved[0]["lms_options"]["lecture_notes"]["updated_at"] != old_ts


def test_session_manager_clear_prevents_stale_async_write_resurrection(monkeypatch, tmp_path):
    """If clear_session runs after store_session_cookies queues an async write, the stale write is dropped."""
    from app.services.lms_session_manager import LMSSessionManager

    mgr = LMSSessionManager()
    account_id = "acc-gen-race"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    submitted = []
    fs_saves = []

    class FakeExecutor:
        def submit(self, fn, *args, **kwargs):
            submitted.append(lambda: fn(*args, **kwargs))

    with patch.object(mgr, "_get_session_data_path", return_value=str(tmp_path / "sess.pkl")), \
         patch.object(LMSSessionManager, "_persist_executor", FakeExecutor()), \
         patch.object(mgr, "_save_to_firestore", side_effect=lambda a, d: fs_saves.append((a, d))):
        assert mgr.store_session_cookies(account_id, {"PHPSESSID": "old-cookie"}, session_type="lms") is True
        assert len(submitted) == 1
        # Logout / clear invalidates generation before the queued task executes
        mgr.clear_session(account_id)
        submitted[0]()

    assert fs_saves == [], "Stale async Firestore write must be skipped after clear_session"


def test_load_user_hosted_caches_get_lms_api_only(monkeypatch):
    """Hosted load_user uses 15s readonly cache on GET /lms/api/* and stays fresh=True on HTML and POST."""
    from app import create_app

    User.invalidate_readonly_cache()
    monkeypatch.setenv("K_SERVICE", "university-portal-test")
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("SECRET_KEY", "test-hosted-secret-key-for-pytest")
    app = create_app()
    app.config["TESTING"] = True

    acct = CMSAccount(account_id="acc-lu-1", cms_username="02-131232-010", cms_password="pw")
    user = User(id="u-lu-1", username="02-131232-010", email="u@test.local", cms_account=acct, session_version="v1")

    get_calls = []

    def fake_user_get(uid, fresh=False):
        get_calls.append((uid, fresh))
        return user if uid == "u-lu-1" else None

    loader = app.login_manager._user_callback
    fake_bl = MagicMock(is_allowed=MagicMock(return_value=True))

    with patch("app.models.account.User.get", side_effect=fake_user_get), \
         patch("app.services.cms_blacklist.get_blacklist_service", return_value=fake_bl), \
         patch("app.services.testing_access.testing_login_allowed", return_value=True):
        # 1. HTML GET loads fresh=True and warms readonly cache
        with app.test_request_context("/lms/lectures", method="GET"):
            from flask import session
            session["auth_version"] = "v1"
            assert loader("u-lu-1") is user
        assert get_calls == [("u-lu-1", True)]

        # 2. Subsequent GET /lms/api/* hits readonly cache (0 extra User.get calls)
        with app.test_request_context("/lms/api/lecture-notes/options", method="GET"):
            from flask import session
            session["auth_version"] = "v1"
            assert loader("u-lu-1") is user
        assert len(get_calls) == 1

        # 3. POST /lms/api/* MUST bypass readonly cache and call User.get(..., fresh=True)
        with app.test_request_context("/lms/api/session/warm", method="POST"):
            from flask import session
            session["auth_version"] = "v1"
            assert loader("u-lu-1") is user
        assert len(get_calls) == 2 and get_calls[-1] == ("u-lu-1", True)


def test_kill_switch_status_caches_non_fresh_and_refreshes_on_fresh(monkeypatch):
    """HTML context (fresh=False) uses 5m in-memory cache; scheduler (fresh=True) reads Firestore live."""
    from app.services.notification_scheduler import NotificationScheduler
    import pytz

    sched = NotificationScheduler()
    month = datetime.now(pytz.UTC).strftime("%Y-%m")
    fake_fs = MagicMock()
    fake_fs.get_document.return_value = {month: {"total_cpu_seconds": 120}}

    with patch.object(sched, "_get_firestore", return_value=fake_fs):
        # Scheduler authoritative call (fresh=True) populates cache
        s1 = sched.get_kill_switch_status(fresh=True)
        assert s1 == {"active": False, "usage_seconds": 120}
        assert fake_fs.get_document.call_count == 1

        # HTML template call (fresh=False) hits cache with 0 Firestore reads
        s2 = sched.get_kill_switch_status(fresh=False)
        assert s2 == {"active": False, "usage_seconds": 120}
        assert fake_fs.get_document.call_count == 1

        # Cold non-pytest HTML call returns optimistic default immediately and refreshes async
        sched._kill_switch_cache = None
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        with patch.object(sched, "_refresh_kill_switch_async") as mock_async:
            s3 = sched.get_kill_switch_status(fresh=False)
            assert s3 == {"active": False, "usage_seconds": 0}
            mock_async.assert_called_once()
            assert fake_fs.get_document.call_count == 1


