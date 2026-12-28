# app/utils/lms_logger.py
import logging
import logging.handlers
import os
import json
import re
import sys
import time
import random
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Dict, Any, Optional
from pathlib import Path

_account_enrollment_cache: Dict[str, str] = {}

def register_account_enrollment(account_id: str, enrollment: str):
    """Store mapping from account UUID to student enrollment number"""
    if account_id and enrollment:
        acc_str = str(account_id).strip()
        enr_str = str(enrollment).strip()
        if acc_str and enr_str:
            _account_enrollment_cache[acc_str] = enr_str

def resolve_enrollment(account_id: Optional[str]) -> Optional[str]:
    """Resolve account UUID to student enrollment number (e.g., 02-000000-001)"""
    if not account_id:
        return account_id
    account_str = str(account_id).strip()
    if not account_str:
        return account_id

    global _account_enrollment_cache
    if len(_account_enrollment_cache) > 5000:
        _account_enrollment_cache.clear()

    if account_str in _account_enrollment_cache:
        return _account_enrollment_cache[account_str]

    # If it already looks like an enrollment number (e.g. 02-000000-001), cache and return
    if account_str.count('-') == 2 and len(account_str) < 20:
        _account_enrollment_cache[account_str] = account_str
        return account_str

    # Fast path: use Flask request context (0 Firestore queries) before falling back to DB
    try:
        from flask import has_request_context, g
        if has_request_context():
            from flask_login import current_user
            if getattr(current_user, 'is_authenticated', False):
                cms_acc = getattr(current_user, 'cms_account', None)
                if cms_acc and getattr(cms_acc, 'account_id', None) == account_str and getattr(cms_acc, 'cms_username', None):
                    enrollment = str(cms_acc.cms_username).strip()
                    _account_enrollment_cache[account_str] = enrollment
                    return enrollment
            g_cms = getattr(g, 'cms_id', None)
            if g_cms and getattr(current_user, 'account_id', None) == account_str:
                enrollment = str(g_cms).strip()
                _account_enrollment_cache[account_str] = enrollment
                return enrollment
    except Exception:
        pass

    try:
        from app.models.account import User
        user = User.get_by_account_id(account_str)
        if user and user.cms_account and user.cms_account.cms_username:
            enrollment = user.cms_account.cms_username
            _account_enrollment_cache[account_str] = enrollment
            return enrollment
        elif user and user.username:
            _account_enrollment_cache[account_str] = user.username
            return user.username
        else:
            # Cache negative result to prevent repeated database queries on every log line
            _account_enrollment_cache[account_str] = account_str
    except Exception:
        _account_enrollment_cache[account_str] = account_str
    return account_str

EMOJI_PATTERN = re.compile(r'[\U00010000-\U0010ffff\u2600-\u26FF\u2700-\u27BF\uFE00-\uFE0F\u200D]')

def strip_emojis(text: str) -> str:
    if not text:
        return text
    cleaned = EMOJI_PATTERN.sub('', str(text))
    return re.sub(r'  +', ' ', cleaned).strip()

_STANDARD_LOG_RECORD_ATTRS = frozenset({
    'name', 'msg', 'args', 'levelname', 'levelno', 'pathname', 'filename',
    'module', 'exc_info', 'exc_text', 'stack_info', 'lineno', 'funcName',
    'created', 'msecs', 'relativeCreated', 'thread', 'threadName',
    'processName', 'process', 'message', 'asctime', 'taskName',
})


def _get_gcp_trace_field() -> Optional[str]:
    """Return Cloud Logging trace correlation field from Flask request headers if available."""
    try:
        from flask import has_request_context, request
        if not has_request_context():
            return None
        header = request.headers.get('X-Cloud-Trace-Context')
        if not header:
            return None
        trace_id = header.split('/', 1)[0].strip()
        if not trace_id:
            return None
        project_id = (
            os.environ.get('FIREBASE_PROJECT_ID')
            or os.environ.get('GOOGLE_CLOUD_PROJECT')
            or ''
        ).strip()
        if project_id:
            return f"projects/{project_id}/traces/{trace_id}"
        return trace_id
    except Exception:
        return None


class LMSLogFormatter(logging.Formatter):
    """Custom formatter for LMS logs with GCP Cloud Logging structured JSON output."""

    def __init__(self):
        super().__init__()

    def format(self, record):
        # Use GCP Cloud Logging's native `severity` field alongside `level`.
        severity = getattr(record, 'severity', None) or record.levelname
        log_entry = {
            'timestamp': datetime.fromtimestamp(record.created).isoformat(),
            'severity': severity,
            'level': record.levelname,
            'logger': record.name,
            'message': strip_emojis(record.getMessage()),
            'module': record.module,
            'function': record.funcName,
            'line': record.lineno,
        }

        trace_val = _get_gcp_trace_field()
        if trace_val:
            log_entry['logging.googleapis.com/trace'] = trace_val

        cms_id = None
        if hasattr(record, 'account_id') and record.account_id:
            cms_id = resolve_enrollment(record.account_id)

        try:
            from flask import has_request_context, g
            if not cms_id and has_request_context() and getattr(g, 'cms_id', None):
                cms_id = g.cms_id
        except ImportError:
            pass

        if cms_id:
            log_entry['account_id'] = cms_id

        # Preserve all structured extra fields (duration_seconds, phases_ms, counts, etc.)
        for key, value in record.__dict__.items():
            if key in _STANDARD_LOG_RECORD_ATTRS or key.startswith('_'):
                continue
            if key in ('account_id', 'severity') or value is None:
                continue
            log_entry[key] = value

        # Add exception info if present
        if record.exc_info:
            log_entry['exception'] = self.formatException(record.exc_info)

        return json.dumps(log_entry, ensure_ascii=False, default=str)

class LMSLogger:
    """
    Centralized logging configuration for LMS operations.
    Provides structured logging with different handlers for different purposes.
    """
    
    def __init__(self, log_dir: str = "logs"):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(exist_ok=True)
        
        # Configure loggers
        self._setup_loggers()
    
    def _setup_loggers(self):
        """Setup different loggers for different purposes"""
        
        # Main LMS logger
        self.lms_logger = logging.getLogger('lms')
        self.lms_logger.setLevel(logging.DEBUG)
        
        # Error logger for critical issues
        self.error_logger = logging.getLogger('lms.errors')
        self.error_logger.setLevel(logging.ERROR)
        
        # Performance logger for monitoring
        self.performance_logger = logging.getLogger('lms.performance')
        self.performance_logger.setLevel(logging.INFO)
        
        # Security logger for authentication and access
        self.security_logger = logging.getLogger('lms.security')
        self.security_logger.setLevel(logging.INFO)
        
        # User activity logger
        self.activity_logger = logging.getLogger('lms.activity')
        self.activity_logger.setLevel(logging.INFO)
        
        # Setup handlers
        self._setup_handlers()
    
    def _setup_handlers(self):
        """Setup log handlers for stdout JSON"""
        
        # Console handler for everything (Cloud Run/Functions captures this)
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)  # Keep INFO, drop DEBUG for prod/free tier
        console_handler.setFormatter(LMSLogFormatter())
        
        # Add handler to loggers
        self.lms_logger.addHandler(console_handler)
        self.error_logger.addHandler(console_handler)
        self.performance_logger.addHandler(console_handler)
        self.security_logger.addHandler(console_handler)
        self.activity_logger.addHandler(console_handler)
        
        # Prevent duplicate logs
        self.lms_logger.propagate = False
        self.error_logger.propagate = False
        self.performance_logger.propagate = False
        self.security_logger.propagate = False
        self.activity_logger.propagate = False
    
    def _prepare_log_target(self, message: str, account_id: Optional[str]):
        resolved = resolve_enrollment(account_id)
        
        try:
            from flask import has_request_context, g
            if not resolved and has_request_context() and getattr(g, 'cms_id', None):
                resolved = g.cms_id
        except ImportError:
            pass

        if resolved and account_id and resolved != account_id:
            message = message.replace(str(account_id), resolved)
            return message, resolved
        return message, resolved or account_id

    def log_error(self, message: str, error_code: Optional[str] = None, 
                  account_id: Optional[str] = None, operation: Optional[str] = None,
                  category: Optional[str] = None, severity: Optional[str] = None,
                  exc_info: bool = False, **kwargs):
        """Log error with structured data"""
        message, account_id = self._prepare_log_target(message, account_id)
        extra = {
            'error_code': error_code,
            'account_id': account_id,
            'operation': operation,
            'category': category,
            'severity': severity,
            **kwargs
        }
        # Remove None values
        extra = {k: v for k, v in extra.items() if v is not None}
        
        self.error_logger.error(message, extra=extra, exc_info=exc_info)
    
    def log_warning(self, message: str, account_id: Optional[str] = None, 
                   operation: Optional[str] = None, **kwargs):
        """Log warning with structured data"""
        message, account_id = self._prepare_log_target(message, account_id)
        extra = {
            'account_id': account_id,
            'operation': operation,
            **kwargs
        }
        # Remove None values and extract exc_info if present
        exc_info = extra.pop('exc_info', False)
        extra = {k: v for k, v in extra.items() if v is not None}
        
        self.lms_logger.warning(message, extra=extra, exc_info=exc_info)
    
    def log_info(self, message: str, account_id: Optional[str] = None, 
                operation: Optional[str] = None, **kwargs):
        """Log info with structured data"""
        message, account_id = self._prepare_log_target(message, account_id)
        extra = {
            'account_id': account_id,
            'operation': operation,
            **kwargs
        }
        # Remove None values
        extra = {k: v for k, v in extra.items() if v is not None}
        
        self.lms_logger.info(message, extra=extra)
    
    def log_debug(self, message: str, account_id: Optional[str] = None, 
                 operation: Optional[str] = None, **kwargs):
        """Log debug with structured data"""
        message, account_id = self._prepare_log_target(message, account_id)
        extra = {
            'account_id': account_id,
            'operation': operation,
            **kwargs
        }
        # Remove None values
        extra = {k: v for k, v in extra.items() if v is not None}
        
        self.lms_logger.debug(message, extra=extra)
    
    def log_performance(self, operation: str, duration: float, account_id: Optional[str] = None,
                       success: bool = True, **kwargs):
        """Log performance metrics"""
        extra = {
            'operation': operation,
            'duration_seconds': duration,
            'account_id': account_id,
            'success': success,
            **kwargs
        }
        # Remove None values
        extra = {k: v for k, v in extra.items() if v is not None}
        
        message = f"Operation '{operation}' completed in {duration:.3f}s (success: {success})"
        self.performance_logger.info(message, extra=extra)
    
    def log_security_event(self, event_type: str, account_id: Optional[str] = None,
                          ip_address: Optional[str] = None, user_agent: Optional[str] = None,
                          success: bool = True, **kwargs):
        """Log security events"""
        extra = {
            'event_type': event_type,
            'account_id': account_id,
            'ip_address': ip_address,
            'user_agent': user_agent,
            'success': success,
            **kwargs
        }
        # Remove None values
        extra = {k: v for k, v in extra.items() if v is not None}
        
        message = f"Security event: {event_type} (success: {success})"
        self.security_logger.info(message, extra=extra)
    
    def log_user_activity(self, activity: str, account_id: Optional[str] = None,
                         resource: Optional[str] = None, **kwargs):
        """Log user activity"""
        extra = {
            'activity': activity,
            'account_id': account_id,
            'resource': resource,
            **kwargs
        }
        # Remove None values
        extra = {k: v for k, v in extra.items() if v is not None}
        
        message = f"User activity: {activity}"
        if resource:
            message += f" on {resource}"
        
        self.activity_logger.info(message, extra=extra)
    
    def get_log_stats(self) -> Dict[str, Any]:
        """Get logging statistics"""
        stats = {
            'log_directory': str(self.log_dir),
            'log_files': {},
            'generated_at': datetime.now().isoformat()
        }
        
        # Get file sizes and modification times
        for log_file in self.log_dir.glob('*.log'):
            try:
                file_stat = log_file.stat()
                stats['log_files'][log_file.name] = {
                    'size_bytes': file_stat.st_size,
                    'size_mb': round(file_stat.st_size / (1024 * 1024), 2),
                    'modified': datetime.fromtimestamp(file_stat.st_mtime).isoformat()
                }
            except Exception as e:
                stats['log_files'][log_file.name] = {'error': str(e)}
        
        return stats

# Global logger instance
lms_logger = LMSLogger()

# Convenience functions for easy access
def log_error(message: str, **kwargs):
    """Convenience function to log errors"""
    lms_logger.log_error(message, **kwargs)

def log_warning(message: str, **kwargs):
    """Convenience function to log warnings"""
    lms_logger.log_warning(message, **kwargs)

def log_info(message: str, **kwargs):
    """Convenience function to log info"""
    lms_logger.log_info(message, **kwargs)

def log_debug(message: str, **kwargs):
    """Convenience function to log debug"""
    lms_logger.log_debug(message, **kwargs)

def log_performance(operation: str, duration: float, **kwargs):
    """Convenience function to log performance"""
    lms_logger.log_performance(operation, duration, **kwargs)

def log_security_event(event_type: str, **kwargs):
    """Convenience function to log security events"""
    lms_logger.log_security_event(event_type, **kwargs)

def log_user_activity(activity: str, **kwargs):
    """Convenience function to log user activity"""
    lms_logger.log_user_activity(activity, **kwargs)


# ---------------------------------------------------------------------------
# Structured Per-Operation Scraper Telemetry (SCRAPER_TIMING for Cloud Logging)
# ---------------------------------------------------------------------------

_active_scraper_trace: ContextVar[Optional['ScraperTrace']] = ContextVar(
    'active_scraper_trace', default=None
)


class ScraperTrace:
    """Collects per-phase latency, Firestore counts, and Edge Worker timings for one operation."""

    def __init__(self, operation: str, account_id: Optional[str] = None, route: Optional[str] = None):
        self.operation = operation
        self.account_id = account_id
        self.route = route
        self._start = time.perf_counter()
        self._lock = threading.Lock()
        self.phases_ms: Dict[str, float] = {}
        self.counts: Dict[str, int] = {
            'firestore_reads': 0,
            'firestore_writes': 0,
            'firestore_cache_hits': 0,
            'edge_requests': 0,
            'upstream_hops': 0,
        }
        self.session_source: Optional[str] = None
        self.cache_status: Optional[str] = None
        self.edge_provider: Optional[str] = None
        self.edge_colo: Optional[str] = None
        self.edge_timing: Dict[str, Any] = {}
        self.extra: Dict[str, Any] = {}
        self.success: bool = True
        self.error_type: Optional[str] = None
        self._emitted: bool = False

    def add_phase(self, phase: str, duration_ms: float):
        if duration_ms < 0:
            return
        with self._lock:
            self.phases_ms[phase] = round(self.phases_ms.get(phase, 0.0) + duration_ms, 2)

    def inc(self, counter: str, delta: int = 1):
        with self._lock:
            self.counts[counter] = self.counts.get(counter, 0) + delta

    def record_edge(
        self,
        *,
        provider: Optional[str] = None,
        colo: Optional[str] = None,
        timing: Optional[Dict[str, Any]] = None,
        duration_ms: Optional[float] = None,
    ):
        with self._lock:
            self.counts['edge_requests'] = self.counts.get('edge_requests', 0) + 1
            if duration_ms is not None:
                self.phases_ms['edge_http_ms'] = round(
                    self.phases_ms.get('edge_http_ms', 0.0) + duration_ms, 2
                )
            if provider:
                self.edge_provider = provider
            if colo:
                self.edge_colo = colo
            if isinstance(timing, dict):
                hops = timing.get('hops')
                if isinstance(hops, (int, float)):
                    self.counts['upstream_hops'] = self.counts.get('upstream_hops', 0) + int(hops)
                for k, v in timing.items():
                    if k == 'colo' and v and not self.edge_colo:
                        self.edge_colo = str(v)
                    elif k.endswith('_ms') and isinstance(v, (int, float)):
                        self.edge_timing[k] = round(self.edge_timing.get(k, 0.0) + float(v), 2)
                    elif k != 'hops':
                        self.edge_timing[k] = v

    def set_fields(self, **kwargs):
        with self._lock:
            for key, value in kwargs.items():
                if value is None:
                    continue
                if key == 'session_source':
                    self.session_source = str(value)
                elif key == 'cache_status':
                    self.cache_status = str(value)
                elif key == 'edge_provider':
                    self.edge_provider = str(value)
                elif key == 'edge_colo':
                    self.edge_colo = str(value)
                elif key == 'account_id':
                    self.account_id = str(value)
                elif key == 'success':
                    self.success = bool(value)
                elif key == 'error_type':
                    self.error_type = str(value)
                else:
                    self.extra[key] = value

    def _should_emit(self, total_ms: float) -> tuple[bool, float]:
        from app.config import get_config

        cfg = get_config()
        try:
            slow_ms = float(os.environ.get('SCRAPER_TELEMETRY_SLOW_MS', '2000'))
        except ValueError:
            slow_ms = 2000.0

        is_reauth = (
            self.session_source in (
                'atomic_reauth',
                'atomic_lms_fetch',
                'atomic_lms_gateway',
                'atomic_lms_all_assignments',
                'legacy_fallback',
            )
            or bool(self.extra.get('reauth_triggered'))
        )

        # Testing & local always capture 100%; production always captures errors, slow ops, and re-auths.
        if cfg.is_testing or cfg.is_local or not self.success or total_ms >= slow_ms or is_reauth:
            return True, 1.0

        default_rate = 0.10 if cfg.is_production else 1.0
        try:
            sample_rate = float(os.environ.get('SCRAPER_TELEMETRY_SAMPLE_RATE', str(default_rate)))
        except ValueError:
            sample_rate = default_rate

        if sample_rate >= 1.0:
            return True, 1.0
        if sample_rate <= 0.0:
            return False, 0.0
        return (random.random() <= sample_rate), sample_rate

    def finish(self) -> Optional[Dict[str, Any]]:
        if self._emitted:
            return None
        self._emitted = True

        total_ms = round((time.perf_counter() - self._start) * 1000.0, 2)
        should_emit, sample_rate = self._should_emit(total_ms)
        if not should_emit:
            return None

        route = self.route
        account_id = self.account_id
        try:
            from flask import has_request_context, request, g
            if has_request_context():
                if not route:
                    route = request.path
                if not account_id and getattr(g, 'cms_id', None):
                    account_id = g.cms_id
        except Exception:
            pass

        resolved_account = resolve_enrollment(account_id) if account_id else None

        payload: Dict[str, Any] = {
            'severity': 'INFO' if self.success else 'WARNING',
            'event_type': 'SCRAPER_TIMING',
            'operation': self.operation,
            'total_ms': total_ms,
            'phases_ms': self.phases_ms,
            'counts': self.counts,
            'success': self.success,
            'sample_rate': sample_rate,
        }
        if resolved_account:
            payload['account_id'] = resolved_account
        if route:
            payload['route'] = route
        if self.session_source:
            payload['session_source'] = self.session_source
        if self.cache_status:
            payload['cache_status'] = self.cache_status
        if self.edge_provider:
            payload['edge_provider'] = self.edge_provider
        if self.edge_colo:
            payload['edge_colo'] = self.edge_colo
        if self.edge_timing:
            payload['edge_timing'] = self.edge_timing
        if self.error_type:
            payload['error_type'] = self.error_type
        if self.extra:
            payload['meta'] = self.extra

        trace_val = _get_gcp_trace_field()
        if trace_val:
            payload['logging.googleapis.com/trace'] = trace_val

        print(json.dumps(payload, ensure_ascii=False, default=str), flush=True, file=sys.stdout)
        return payload


def get_current_trace() -> Optional[ScraperTrace]:
    return _active_scraper_trace.get()


def record_trace_phase(phase: str, duration_ms: float):
    trace = _active_scraper_trace.get()
    if trace is not None:
        trace.add_phase(phase, duration_ms)


def record_trace_count(counter: str, delta: int = 1):
    trace = _active_scraper_trace.get()
    if trace is not None:
        trace.inc(counter, delta)


def record_trace_edge(
    *,
    provider: Optional[str] = None,
    colo: Optional[str] = None,
    timing: Optional[Dict[str, Any]] = None,
    duration_ms: Optional[float] = None,
):
    trace = _active_scraper_trace.get()
    if trace is not None:
        trace.record_edge(provider=provider, colo=colo, timing=timing, duration_ms=duration_ms)


def set_trace_fields(**kwargs):
    trace = _active_scraper_trace.get()
    if trace is not None:
        trace.set_fields(**kwargs)


def parse_edge_timing_headers(headers) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Extract edge colo and timing JSON dict from Cloudflare/Supabase proxy response headers."""
    if not headers:
        return None, None
    colo = (
        headers.get('X-Edge-Colo')
        or headers.get('x-sb-edge-region')
        or headers.get('X-Sb-Edge-Region')
    )
    if not colo:
        cf_ray = headers.get('CF-Ray') or headers.get('cf-ray') or ''
        if '-' in cf_ray:
            colo = cf_ray.rsplit('-', 1)[-1].strip() or None
    timing_dict = None
    raw_timing = headers.get('X-Edge-Timing')
    if raw_timing:
        try:
            parsed = json.loads(raw_timing)
            if isinstance(parsed, dict):
                timing_dict = parsed
                if not colo and parsed.get('colo'):
                    colo = str(parsed['colo'])
        except Exception:
            pass
    return colo, timing_dict


@contextmanager
def scraper_trace(operation: str, account_id: Optional[str] = None, route: Optional[str] = None):
    """Context manager for emitting one structured SCRAPER_TIMING span per user operation.

    Nested calls reuse the active outer trace without emitting duplicate log lines.
    """
    existing = _active_scraper_trace.get()
    if existing is not None:
        if account_id and not existing.account_id:
            existing.account_id = account_id
        yield existing
        return

    trace = ScraperTrace(operation=operation, account_id=account_id, route=route)
    token = _active_scraper_trace.set(trace)
    try:
        yield trace
    except Exception as exc:
        trace.set_fields(success=False, error_type=type(exc).__name__)
        raise
    finally:
        trace.finish()
        _active_scraper_trace.reset(token)
