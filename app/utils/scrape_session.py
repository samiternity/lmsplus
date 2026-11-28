"""Reuse upstream sessions on the proxy that authenticated them."""

import hashlib
import json
import logging
import os
import threading
import time
from uuid import uuid4

import requests

from app.config import get_config
from app.utils.proxy_transport import macro_endpoints, proxy_request
from app.utils.session_encryption import decrypt_session, encrypt_session
from lms_mcp.store import FirestoreStore, MemoryStore


logger = logging.getLogger(__name__)
_local_store = MemoryStore()
_transport = threading.local()
_refresh_timeout = 24
_session_lifetime = 30 * 60
_failure_lifetime = 2
_session_failure_stages = frozenset({
    "saved_cookies", "profile", "timetable", "attendance", "community_service", "gpa", "lms_gateway",
})


class ScrapeRefreshError(RuntimeError):
    def __init__(self, code, *, stage=None):
        self.code = code
        self.stage = stage if isinstance(stage, str) and stage in _session_failure_stages else "unknown"
        super().__init__(f"University refresh failed ({code})")


def fast_scraping_enabled():
    config = get_config()
    return (config.is_testing or config.is_local) and os.getenv("LMS_FAST_SCRAPE") == "true"


def _get_store():
    from app.services.firestore_service import get_firestore_service

    service = get_firestore_service()
    if service.is_available():
        return FirestoreStore(service.db)
    if get_config().is_local or os.getenv("PYTEST_CURRENT_TEST"):
        return _local_store
    raise ScrapeRefreshError("SESSION_STORE_UNAVAILABLE")


def _document_id(account_id):
    return f"{account_id}_scrape_session"


def clear_scrape_session(account_id):
    if not fast_scraping_enabled():
        return
    key = "account_data/" + _document_id(account_id)
    _get_store().run([key], lambda docs: ({key: None}, None))


def _request(endpoint, payload, deadline):
    remaining = deadline - time.monotonic()
    if remaining < 1.5:
        raise ScrapeRefreshError("DEADLINE")
    timeout = min(remaining, 18)
    if not hasattr(_transport, "session"):
        _transport.session = requests.Session()
    session = _transport.session
    try:
        with proxy_request(
            session.post, endpoint, timeout=(min(2, timeout), timeout),
            json={**payload, "timeout_ms": int((timeout - 0.5) * 1000)},
        ) as response:
            body = response.json()
            if not isinstance(body, dict):
                raise ScrapeRefreshError("PROXY_UNAVAILABLE")
            if response.ok and body.get("success") and isinstance(body.get("session"), dict):
                return body
            code = body.get("error_code")
            if code in {"SESSION_LOST", "UPSTREAM_PAGE", "UPSTREAM_GATEWAY"}:
                raise ScrapeRefreshError(code, stage=body.get("stage"))
            if response.status_code == 401 and code == "REAL_BAD_PASSWORD":
                raise ScrapeRefreshError("BAD_CREDENTIALS")
            if response.status_code == 409 and code == "SURVEY_REQUIRED":
                raise ScrapeRefreshError(code)
            if response.status_code == 400 and body.get("error") == "Unknown action: refresh":
                raise ScrapeRefreshError("UNSUPPORTED")
            if response.status_code == 503 and body.get("cms_down"):
                raise ScrapeRefreshError("CMS_DOWN")
            raise ScrapeRefreshError("PROXY_UNAVAILABLE")
    except (requests.RequestException, ValueError) as error:
        raise ScrapeRefreshError("PROXY_UNAVAILABLE") from error
    finally:
        session.cookies.clear()


def refresh_university(account, datasets, *, institute_id=None, rejected_lms=None):
    """Fetch fresh pages, opening CMS once only when a saved session cannot be used."""
    started = time.monotonic()
    try:
        result = _refresh(account, tuple(datasets), institute_id, rejected_lms, started + _refresh_timeout)
    except ScrapeRefreshError as error:
        _log_refresh(started, datasets, error.code)
        raise
    except Exception as error:
        _log_refresh(started, datasets, "SESSION_STORE_UNAVAILABLE")
        raise ScrapeRefreshError("SESSION_STORE_UNAVAILABLE") from error
    _log_refresh(started, datasets, result["mode"], result.get("resume_failure"))
    return result


def _log_refresh(started, datasets, outcome, resume_failure=None):
    detail = ""
    if resume_failure:
        detail = f" resume_error={resume_failure['code']} resume_stage={resume_failure['stage']}"
    logger.info("University refresh datasets=%s outcome=%s elapsed_ms=%d%s",
                ",".join(datasets), outcome, (time.monotonic() - started) * 1000, detail)


def _refresh(account, datasets, institute_id, rejected_lms, deadline):
    store = _get_store()
    doc_id = _document_id(account.account_id)
    key = "account_data/" + doc_id
    endpoints = [url for _, url, _ in macro_endpoints(18, 18)]
    if not endpoints:
        raise ScrapeRefreshError("PROXY_UNAVAILABLE")
    institute = str(institute_id or account.institute_id)
    fingerprint = hashlib.sha256(json.dumps(
        [account.cms_username, account.cms_password, institute]
    ).encode()).hexdigest()
    payload = {
        "action": "refresh", "username": account.cms_username,
        "institute_id": institute, "datasets": datasets,
    }
    owner = uuid4().hex
    record = store.get(key) or {}
    resume_error = None

    def usable(record):
        if record.get("expires_at", 0) <= time.time():
            return None
        state = decrypt_session(doc_id, record)
        if state and state["fingerprint"] == fingerprint and state["endpoint"] in endpoints:
            return state
        return None

    while deadline - time.monotonic() >= 1.5:
        state = usable(record)
        generation = record.get("generation")
        if state:
            cookies = state["cookies"]
            reopen_lms = bool(rejected_lms and rejected_lms == generation)
            if datasets == ("lms_gateway",) and cookies["lms"] and not reopen_lms:
                return {"html": {}, "session": cookies, "endpoint": state["endpoint"],
                        "generation": generation, "mode": "cached_lms"}
            if not reopen_lms:
                try:
                    data = _request(state["endpoint"], {**payload, "session": cookies}, deadline)
                except ScrapeRefreshError as error:
                    if error.code not in {"SESSION_LOST", "PROXY_UNAVAILABLE"}:
                        raise
                    resume_error = error
                else:
                    return _publish_warm(store, key, doc_id, record, state, data)

        def claim(docs):
            current = docs[key] or {}
            now = time.time()
            if current.get("generation") != generation:
                return {}, ("changed", current)
            if current.get("lease_until", 0) > now:
                return {}, ("wait", current)
            if (current.get("failure_until", 0) > now
                    and current.get("failure_code") != "BAD_CREDENTIALS"):
                return {}, ("failed", current)
            leased = {**current, "lease_owner": owner,
                      "lease_until": now + deadline - time.monotonic()}
            return {key: leased}, ("claimed", leased)

        action, current = store.run([key], claim)
        if action == "changed":
            record = current
            continue
        if action == "wait":
            # Wait for the lease owner without reissuing the rejected upstream request.
            while current.get("lease_until", 0) > time.time() and deadline - time.monotonic() >= 1.5:
                time.sleep(0.25)
                current = store.get(key) or {}
            record = current
            continue
        if action == "failed":
            raise ScrapeRefreshError(current["failure_code"])

        failure = None
        published = False
        try:
            if state and reopen_lms:
                try:
                    data = _request(state["endpoint"], {**payload, "session": state["cookies"],
                                                       "reopen_lms": True}, deadline)
                except ScrapeRefreshError as error:
                    if error.code not in {"SESSION_LOST", "PROXY_UNAVAILABLE"}:
                        raise
                    resume_error = error
                else:
                    result = _publish_recovery(store, key, doc_id, owner, fingerprint,
                                               state["endpoint"], data, record["expires_at"], "reopened_lms")
                    published = True
                    return result
            last_error = None
            for index, endpoint in enumerate(endpoints):
                # Reserve part of the total budget for a configured fallback.
                attempt_deadline = min(deadline, time.monotonic() + 13) if index + 1 < len(endpoints) else deadline
                try:
                    data = _request(endpoint, {**payload, "password": account.cms_password}, attempt_deadline)
                except ScrapeRefreshError as error:
                    if error.code in {"BAD_CREDENTIALS", "SURVEY_REQUIRED", "DEADLINE"}:
                        raise
                    last_error = error
                else:
                    result = _publish_recovery(store, key, doc_id, owner, fingerprint, endpoint,
                                               data, time.time() + _session_lifetime, "cold")
                    if resume_error:
                        result["resume_failure"] = {"code": resume_error.code, "stage": resume_error.stage}
                    published = True
                    return result
            raise last_error
        except ScrapeRefreshError as error:
            failure = error.code
            raise
        finally:
            def release(docs):
                current = docs[key] or {}
                if current.get("lease_owner") != owner:
                    return {}, None
                current.pop("lease_owner", None)
                current.pop("lease_until", None)
                if failure:
                    current.update(failure_code=failure, failure_until=time.time() + _failure_lifetime)
                return {key: current}, None

            if not published:
                try:
                    store.run([key], release)
                except Exception:
                    logger.warning("University session lease could not be released")
    raise ScrapeRefreshError("DEADLINE")


def _publish_warm(store, key, doc_id, record, state, data):
    generation = record["generation"]
    if state["cookies"] != data["session"]:
        state["cookies"] = data["session"]
        encoded = encrypt_session(doc_id, state)

        renewed_generation = uuid4().hex

        def publish(docs):
            current = docs[key] or {}
            if current.get("generation") != generation or current.get("lease_until", 0) > time.time():
                return {}, generation
            return {key: {**current, **encoded, "generation": renewed_generation}}, renewed_generation

        generation = store.run([key], publish)
    return {**data, "endpoint": state["endpoint"], "generation": generation, "mode": "warm"}


def _publish_recovery(store, key, doc_id, owner, fingerprint, endpoint, data, expires_at, mode):
    generation = uuid4().hex
    encoded = encrypt_session(doc_id, {"fingerprint": fingerprint, "endpoint": endpoint,
                                       "cookies": data["session"]})

    def publish(docs):
        current = docs[key] or {}
        if current.get("lease_owner") != owner or current.get("lease_until", 0) <= time.time():
            raise ScrapeRefreshError("SESSION_SUPERSEDED")
        return {key: {**encoded, "generation": generation, "expires_at": expires_at}}, None

    store.run([key], publish)
    return {**data, "endpoint": endpoint, "generation": generation, "mode": mode}
