"""Opt-in testing/production entry point: MCP connector and existing Flask in one process."""

import os

from app import create_app
from lms_mcp.asgi import create_asgi_app

flask_app = create_app()
probe_settings = None
if os.getenv('LMS_MCP_PROBE_ENABLED', 'false').lower() == 'true':
    from lms_mcp.probe import ProbeSettings
    probe_settings = ProbeSettings.from_environment()

mcp_runtime = flask_app.extensions.get('lms_mcp') or flask_app.extensions.get('lms_mcp_loader')
app = create_asgi_app(flask_app, probe_settings, mcp_runtime, lazy=True)
