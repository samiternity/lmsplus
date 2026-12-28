"""Route server requests through explicitly configured, authenticated proxies."""

import functools
import os
import re
import threading
from urllib.parse import urlsplit

import requests
from requests.structures import CaseInsensitiveDict

from app.config import get_config

_ORIG_SESSION_GET = requests.Session.get
_ORIG_SESSION_POST = requests.Session.post
_ORIG_SESSION_REQUEST = requests.Session.request

try:
    import httpx
    import h2  # noqa: F401
    _HTTP2_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore
    _HTTP2_AVAILABLE = False

_http2_client = None
_http2_client_lock = threading.Lock()
_prewarm_started = False
_prewarm_lock = threading.Lock()


def prewarm_edge_connection():
    """Establish a pooled HTTP/2 TLS 1.3 connection to the primary Cloudflare Worker asynchronously."""
    global _prewarm_started
    if not _HTTP2_AVAILABLE or os.environ.get("USE_HTTP2_PROXY", "true").lower() == "false":
        return
    with _prewarm_lock:
        if _prewarm_started:
            return
        _prewarm_started = True

    def _warm():
        try:
            primary_origin = next(
                (origin for provider, origin, _, _, _ in _configured() if provider == "WORKER"),
                None,
            )
            if not primary_origin:
                return
            client = _get_http2_client()
            if client is not None:
                client.request("OPTIONS", f"{primary_origin}/", timeout=5.0)
        except Exception:
            pass

    threading.Thread(target=_warm, daemon=True, name="edge-h2-prewarm").start()


def _get_http2_client():
    """Return a process-wide pooled HTTP/2 httpx.Client (multiplexed TLS keep-alive to edge)."""
    global _http2_client
    if not _HTTP2_AVAILABLE:
        return None
    if _http2_client is None:
        with _http2_client_lock:
            if _http2_client is None:
                _http2_client = httpx.Client(
                    http2=True,
                    follow_redirects=False,
                    limits=httpx.Limits(
                        max_keepalive_connections=20,
                        max_connections=50,
                        keepalive_expiry=30.0,
                    ),
                )
    return _http2_client


class _RawHeadersShim:
    def __init__(self, httpx_headers):
        self._headers = httpx_headers

    def getlist(self, name):
        return self._headers.get_list(name)


class _RawResponseShim:
    def __init__(self, httpx_headers):
        self.headers = _RawHeadersShim(httpx_headers)


class _HttpxResponseAdapter:
    """Thin requests.Response-compatible wrapper around httpx.Response."""

    def __init__(self, resp):
        self._resp = resp
        self.status_code = resp.status_code
        self.headers = CaseInsensitiveDict(resp.headers.items())
        self.url = str(resp.url)
        self.reason = resp.reason_phrase
        self.encoding = resp.encoding or 'utf-8'
        self.raw = _RawResponseShim(resp.headers)
        self.cookies = requests.cookies.RequestsCookieJar()
        for k, v in resp.cookies.items():
            self.cookies.set(k, v)

    @property
    def content(self) -> bytes:
        return self._resp.content

    @property
    def text(self) -> str:
        return self._resp.text

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308) and 'location' in self.headers

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self, **kwargs):
        return self._resp.json(**kwargs)

    def raise_for_status(self):
        if 400 <= self.status_code < 600:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Error for url: {self.url}", response=self
            )

    def iter_content(self, chunk_size=8192):
        return self._resp.iter_bytes(chunk_size=chunk_size)

    def close(self):
        self._resp.close()


def _extract_unpatched_session_call(send):
    """If `send` is an unpatched requests.Session get/post/request callable, return (session, method)."""
    if isinstance(send, functools.partial):
        func = send.func
        session = getattr(func, '__self__', None)
        underlying = getattr(func, '__func__', None)
        if (
            isinstance(session, requests.Session)
            and underlying is _ORIG_SESSION_REQUEST
            and send.args
            and isinstance(send.args[0], str)
        ):
            return session, send.args[0].upper()
        return None, None

    session = getattr(send, '__self__', None)
    underlying = getattr(send, '__func__', None)
    if not isinstance(session, requests.Session):
        return None, None
    if underlying is _ORIG_SESSION_GET:
        return session, 'GET'
    if underlying is _ORIG_SESSION_POST:
        return session, 'POST'
    return None, None


# Provider name, URL path, and relative routing weight.
PROVIDERS = (
    ("WORKER", "/", 100),
    ("SUPABASE", "/functions/v1/proxy", 16),
    ("VERCEL", "/api/proxy", 16),
    ("NETLIFY", "/", 4),
    ("VAL_TOWN", "/", 3),
)
SERVICE_HEADER = "X-LMS-Proxy-Key"


class ProxyConfigurationError(RuntimeError):
    pass


def _origin(value):
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.scheme != "https" and not (
        get_config().is_local and parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")
    ):
        return None
    display_host = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parsed.scheme}://{display_host}{suffix}"


def _valid_origin(value):
    origin = _origin(value)
    if not origin:
        return None
    parsed = urlsplit(value)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.hostname.endswith(".invalid"):
        return None
    return origin


def _configured():
    for provider, path, weight in PROVIDERS:
        if get_config().is_local and provider != "WORKER":
            continue
        value = os.environ.get(f"LMS_{provider}_ORIGIN", "").strip()
        origin = _valid_origin(value)
        key = os.environ.get(f"LMS_{provider}_PROXY_KEY", "")
        if not origin or not re.fullmatch(r"[0-9a-fA-F]{64}", key):
            continue
        yield provider, origin, path, weight, key


def _routing_configured():
    configured = list(_configured())
    selected = os.environ.get("LMS_TEST_PROXY_PROVIDER", "").strip() if get_config().is_testing else ""
    if selected:
        configured = [entry for entry in configured if entry[0] == selected]
        if not configured:
            raise ProxyConfigurationError("The selected testing provider is not configured.")
    return configured


def proxy_workers():
    return {f"{origin}{path}?url=": weight for _, origin, path, weight, _ in _routing_configured()}


def file_worker_origin():
    override = os.environ.get("LMS_FILE_WORKER_ORIGIN", "").strip()
    if override:
        return _valid_origin(override) or ""
    return next((origin for provider, origin, _, _, _ in _configured() if provider == "WORKER"), "")


def macro_endpoints(worker_timeout, supabase_timeout):
    names = {"WORKER": ("Cloudflare", worker_timeout), "SUPABASE": ("Supabase", supabase_timeout)}
    configured = _routing_configured()
    # Transparent-only provider tests must keep atomic login on macro-capable providers.
    if get_config().is_testing and os.environ.get("LMS_TEST_PROXY_PROVIDER", "").strip() in {"VERCEL", "NETLIFY", "VAL_TOWN"}:
        configured = list(_configured())
    return [
        (names[provider][0], f"{origin}{path}?macro=true", names[provider][1])
        for provider, origin, path, _, _ in configured if provider in names
    ]


def proxy_request(send, url, **kwargs):
    """Send the key per request so redirects and unrelated requests cannot inherit it.

    When `send` is an unpatched `requests.Session` method and HTTP/2 pooling is enabled,
    routes through a shared HTTP/2 `httpx.Client` to multiplex edge requests over a single
    warm TLS 1.3 connection. Mocks, custom callables, streaming, and file uploads continue
    to invoke `send` directly.
    """
    origin = _origin(url)
    if not origin:
        raise ProxyConfigurationError("No authenticated proxy is configured for this destination.")
    parsed = urlsplit(url)
    for provider, configured_origin, path, _, key in _configured():
        if origin == configured_origin and parsed.path == path:
            headers = CaseInsensitiveDict(kwargs.pop("headers", None) or {})
            headers[SERVICE_HEADER] = key
            if provider == "SUPABASE" and "x-region" not in headers:
                sb_region = os.environ.get("LMS_SUPABASE_REGION", "ap-south-1").strip()
                if sb_region:
                    headers["x-region"] = sb_region
            kwargs["allow_redirects"] = False

            use_h2 = (
                _HTTP2_AVAILABLE
                and os.environ.get("USE_HTTP2_PROXY", "true").lower() != "false"
                and not kwargs.get("stream")
                and not kwargs.get("files")
            )
            if use_h2:
                session, method = _extract_unpatched_session_call(send)
                if session is not None and method in ("GET", "POST", "HEAD"):
                    client = _get_http2_client()
                    if client is not None:
                        merged_headers = CaseInsensitiveDict(session.headers)
                        merged_headers.update(headers)
                        if "Cookie" not in merged_headers and session.cookies:
                            cookie_parts = [
                                f"{c.name}={c.value}" for c in session.cookies if c.name and c.value
                            ]
                            if cookie_parts:
                                merged_headers["Cookie"] = "; ".join(cookie_parts)
                        req_kwargs = {"headers": dict(merged_headers)}
                        if "params" in kwargs and kwargs["params"] is not None:
                            req_kwargs["params"] = kwargs["params"]
                        if "json" in kwargs and kwargs["json"] is not None:
                            req_kwargs["json"] = kwargs["json"]
                        if "data" in kwargs and kwargs["data"] is not None:
                            req_kwargs["data"] = kwargs["data"]
                        if "timeout" in kwargs and kwargs["timeout"] is not None:
                            req_kwargs["timeout"] = kwargs["timeout"]
                        try:
                            h2_resp = client.request(method, url, **req_kwargs)
                            return _HttpxResponseAdapter(h2_resp)
                        except httpx.TimeoutException as exc:
                            raise requests.exceptions.Timeout(str(exc)) from exc
                        except httpx.RequestError as exc:
                            raise requests.exceptions.ConnectionError(str(exc)) from exc

            return send(url, headers=headers, **kwargs)
    raise ProxyConfigurationError("No authenticated proxy is configured for this destination.")
