"""Mount the private experiment without changing Flask routes or authentication."""

import asyncio
from contextlib import asynccontextmanager, AsyncExitStack

from a2wsgi import WSGIMiddleware
from starlette.applications import Starlette
from starlette.routing import Mount


_MCP_EXACT_PATHS = frozenset({'/mcp', '/authorize', '/token', '/register', '/revoke'})


def _is_mcp_path(path: str) -> bool:
    return path in _MCP_EXACT_PATHS or path.startswith('/.well-known/oauth-')


def _is_probe_path(path: str) -> bool:
    return path == '/mcp-probe' or path.startswith('/mcp-probe/')


def create_asgi_app(flask_app, settings=None, runtime=None, *, lazy=False):
    # Lazy ASGI dispatcher avoids importing `mcp`, `mcp_types`, and `pydantic` (~590 modules)
    # on normal student web cold starts; MCP/OAuth/probe apps initialize on first matching request.
    if lazy or callable(runtime):
        wsgi_app = WSGIMiddleware(flask_app, workers=8)
        init_lock = asyncio.Lock()
        state = {
            'lifespan_active': False,
            'shutting_down': False,
            'student_app': None,
            'probe_app': None,
            'lifespan_tasks': [],
        }

        async def _start_subapp_lifespan(subapp):
            """Enter and exit sub-app lifespan inside one dedicated asyncio.Task.

            MCP StreamableHTTPSessionManager creates an anyio task group / cancel
            scope on entry; exiting it from a different task raises RuntimeError.
            """
            if not state['lifespan_active'] or state['shutting_down']:
                return
            ready = asyncio.Event()
            stop = asyncio.Event()
            startup_error = []

            async def _runner():
                try:
                    async with subapp.router.lifespan_context(subapp):
                        ready.set()
                        await stop.wait()
                except BaseException as exc:
                    if not ready.is_set():
                        startup_error.append(exc)
                        ready.set()

            task = asyncio.create_task(_runner())
            await ready.wait()
            if startup_error:
                await task
                raise startup_error[0]
            state['lifespan_tasks'].append((stop, task))

        async def ensure_student_app():
            if state['student_app'] is not None:
                return state['student_app']
            async with init_lock:
                if state['student_app'] is not None:
                    return state['student_app']
                resolved = runtime() if callable(runtime) else runtime
                if not resolved:
                    return None
                from lms_mcp.http_security import ConnectorHTTPGuard
                from lms_mcp.server import build_student_server

                student = build_student_server(resolved)
                student.router.routes.append(Mount('/', app=wsgi_app))
                await _start_subapp_lifespan(student)
                state['student_app'] = ConnectorHTTPGuard(student, resolved.settings.origin)
                return state['student_app']

        async def ensure_probe_app():
            if state['probe_app'] is not None:
                return state['probe_app']
            async with init_lock:
                if state['probe_app'] is not None:
                    return state['probe_app']
                if not settings:
                    return None
                from lms_mcp.probe import build_probe

                probe, _ = build_probe(settings)
                await _start_subapp_lifespan(probe)
                state['probe_app'] = Starlette(routes=[Mount('/mcp-probe', app=probe)])
                return state['probe_app']

        async def lazy_dispatcher(scope, receive, send):
            scope_type = scope['type']
            if scope_type == 'lifespan':
                state['lifespan_active'] = True
                try:
                    while True:
                        message = await receive()
                        if message['type'] == 'lifespan.startup':
                            await send({'type': 'lifespan.startup.complete'})
                        elif message['type'] == 'lifespan.shutdown':
                            break
                finally:
                    async with init_lock:
                        state['shutting_down'] = True
                        state['lifespan_active'] = False
                        tasks = list(state['lifespan_tasks'])
                        state['lifespan_tasks'].clear()
                    for stop, task in reversed(tasks):
                        stop.set()
                        try:
                            await task
                        except Exception:
                            pass
                await send({'type': 'lifespan.shutdown.complete'})
                return

            if scope_type == 'http':
                path = scope.get('path') or ''
                if settings and _is_probe_path(path):
                    probe_app = await ensure_probe_app()
                    if probe_app is not None:
                        await probe_app(scope, receive, send)
                        return
                if runtime is not None and _is_mcp_path(path):
                    student_app = await ensure_student_app()
                    if student_app is not None:
                        await student_app(scope, receive, send)
                        return

            await wsgi_app(scope, receive, send)

        return lazy_dispatcher

    routes = []
    probe = None
    if settings:
        from lms_mcp.probe import build_probe
        probe, _ = build_probe(settings)
        routes.append(Mount("/mcp-probe", app=probe))

    student = None
    if runtime:
        from lms_mcp.server import build_student_server
        student = build_student_server(runtime)
        # SDK routes must remain inside its auth/context middleware. Put the
        # existing Flask fallback last, inside that same app, then mount it.
        student.router.routes.append(Mount('/', app=WSGIMiddleware(flask_app, workers=8)))

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            if probe:
                await stack.enter_async_context(probe.router.lifespan_context(probe))
            if student:
                await stack.enter_async_context(student.router.lifespan_context(student))
            yield

    routes.append(Mount("/", app=student or WSGIMiddleware(flask_app, workers=8)))
    application = Starlette(routes=routes, lifespan=lifespan)
    if runtime:
        from lms_mcp.http_security import ConnectorHTTPGuard
        return ConnectorHTTPGuard(application, runtime.settings.origin)
    return application
