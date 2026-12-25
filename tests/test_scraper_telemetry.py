"""Unit tests for Cloud Logging formatter, ScraperTrace, tail sampling, and proxy telemetry."""

import json
import logging
import os
import sys

from flask import Flask

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.utils.lms_logger import (
    LMSLogFormatter,
    ScraperTrace,
    parse_edge_timing_headers,
    record_trace_count,
    record_trace_edge,
    record_trace_phase,
    scraper_trace,
)
from app.utils.proxy_manager import log_proxy_telemetry


def test_lms_log_formatter_preserves_extra_fields_and_gcp_severity_and_trace(monkeypatch):
    monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'unitrack-testing')
    formatter = LMSLogFormatter()
    app = Flask(__name__)

    record = logging.LogRecord(
        name='lms.performance',
        level=logging.WARNING,
        pathname=__file__,
        lineno=42,
        msg='Slow scrape',
        args=(),
        exc_info=None,
    )
    record.duration_seconds = 3.45
    record.operation = 'scrape_assignments'
    record.custom_metric = {'courses': 5}

    with app.test_request_context('/', headers={'X-Cloud-Trace-Context': 'abc123def456/789;o=1'}):
        rendered = formatter.format(record)

    payload = json.loads(rendered)
    assert payload['severity'] == 'WARNING'
    assert payload['level'] == 'WARNING'
    assert payload['message'] == 'Slow scrape'
    assert payload['duration_seconds'] == 3.45
    assert payload['operation'] == 'scrape_assignments'
    assert payload['custom_metric'] == {'courses': 5}
    assert payload['logging.googleapis.com/trace'] == 'projects/unitrack-testing/traces/abc123def456'


def test_scraper_trace_sampling_testing_vs_production(monkeypatch):
    from app import config as app_config

    # Testing environment: always 100%
    monkeypatch.setenv('APP_ENV', 'testing')
    app_config._config = None
    trace = ScraperTrace('fast_op')
    emit, rate = trace._should_emit(total_ms=10.0)
    assert emit is True and rate == 1.0

    # Production environment: always emit slow, error, or reauth
    monkeypatch.setenv('APP_ENV', 'production')
    monkeypatch.setenv('SCRAPER_TELEMETRY_SLOW_MS', '2000')
    monkeypatch.setenv('SCRAPER_TELEMETRY_SAMPLE_RATE', '0.0')
    app_config._config = None

    slow_trace = ScraperTrace('slow_op')
    assert slow_trace._should_emit(total_ms=2500.0) == (True, 1.0)

    err_trace = ScraperTrace('err_op')
    err_trace.set_fields(success=False)
    assert err_trace._should_emit(total_ms=50.0) == (True, 1.0)

    reauth_trace = ScraperTrace('reauth_op')
    reauth_trace.set_fields(session_source='atomic_lms_fetch')
    assert reauth_trace._should_emit(total_ms=50.0) == (True, 1.0)

    # Fast normal request dropped at 0% sample rate
    fast_trace = ScraperTrace('fast_op')
    assert fast_trace._should_emit(total_ms=50.0) == (False, 0.0)

    # Fast normal request emitted at 100% sample rate
    monkeypatch.setenv('SCRAPER_TELEMETRY_SAMPLE_RATE', '1.0')
    assert fast_trace._should_emit(total_ms=50.0) == (True, 1.0)

    # Restore local config cache
    monkeypatch.setenv('APP_ENV', 'local')
    app_config._config = None


def test_scraper_trace_aggregates_phases_counts_and_edge_headers(monkeypatch, capsys):
    from app import config as app_config

    monkeypatch.setenv('APP_ENV', 'testing')
    app_config._config = None
    with scraper_trace('lms_assignments_fetch', account_id='acct-1', route='/lms/api/assignments/fetch') as trace:
        record_trace_phase('firestore_ms', 18.5)
        record_trace_phase('worker_ms', 412.25)
        record_trace_phase('html_parse_ms', 4.2)
        record_trace_count('firestore_reads', 1)
        record_trace_count('http_calls', 2)
        record_trace_edge(
            provider='Cloudflare',
            colo='KHI',
            timing={'login_ms': 180, 'target_ms': 220, 'hops': 3},
            duration_ms=410.0,
        )
        trace.set_fields(session_source='atomic_lms_fetch', reauth_triggered=True)

    monkeypatch.setenv('APP_ENV', 'local')
    app_config._config = None

    captured = capsys.readouterr().out.strip().splitlines()
    assert captured
    event = json.loads(captured[-1])
    assert event['event_type'] == 'SCRAPER_TIMING'
    assert event['operation'] == 'lms_assignments_fetch'
    assert event['account_id'] == 'acct-1'
    assert event['route'] == '/lms/api/assignments/fetch'
    assert event['session_source'] == 'atomic_lms_fetch'
    assert event['meta']['reauth_triggered'] is True
    assert event['phases_ms']['firestore_ms'] == 18.5
    assert event['phases_ms']['worker_ms'] == 412.25
    assert event['phases_ms']['html_parse_ms'] == 4.2
    assert event['counts']['firestore_reads'] == 1
    assert event['counts']['http_calls'] == 2
    assert event['counts']['upstream_hops'] == 3
    assert event['edge_provider'] == 'Cloudflare'
    assert event['edge_colo'] == 'KHI'
    assert event['edge_timing']['login_ms'] == 180


def test_parse_edge_timing_headers_handles_valid_and_invalid():
    colo, timing = parse_edge_timing_headers({
        'X-Edge-Timing': '{"total_ms":420,"hops":2}',
        'X-Edge-Colo': 'SIN',
    })
    assert colo == 'SIN'
    assert timing == {'total_ms': 420, 'hops': 2}

    bad_colo, bad_timing = parse_edge_timing_headers({'X-Edge-Timing': 'not-json'})
    assert bad_colo is None
    assert bad_timing is None


def test_log_proxy_telemetry_unwraps_target_url(monkeypatch, capsys):
    from app import config as app_config

    monkeypatch.setenv('APP_ENV', 'testing')
    app_config._config = None
    worker_url = 'https://worker.example.test/?url='
    proxied = 'https://worker.example.test/?url=https%3A%2F%2Flms.bahria.edu.pk%2FStudent%2FAssignments.php&native_redirects=true'

    log_proxy_telemetry(worker_url, proxied, 315.4, 200, edge_colo='DXB')

    monkeypatch.setenv('APP_ENV', 'local')
    app_config._config = None

    out = capsys.readouterr().out.strip().splitlines()
    assert out
    event = json.loads(out[-1])
    assert event['event_type'] == 'PROXY_TELEMETRY'
    assert event['target_host'] == 'lms.bahria.edu.pk'
    assert event['edge_colo'] == 'DXB'
    assert event['status_code'] == 200
