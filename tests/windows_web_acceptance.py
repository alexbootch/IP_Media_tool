"""Manually exercise Windows web authorization and the account-local runtime RPC."""

import asyncio
from contextlib import suppress
import os
from pathlib import Path
import secrets
import tempfile
from unittest.mock import patch


BASE_URL = "https://127.0.0.1:8080"
ORIGIN = {"Origin": BASE_URL}


def status(response, expected):
    """Report failed requests without printing cookies, passwords or session data."""
    assert response.status_code == expected, (response.request.method, response.request.url.path, response.status_code)
    return response


async def check_requests(app, bootstrap):
    """Check the real application routes for sessions, roles, CSRF and runtime access."""
    from httpx import ASGITransport, AsyncClient

    options = {"transport": ASGITransport(app=app), "base_url": BASE_URL}
    admin_password, viewer_password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    async with AsyncClient(**options) as admin, AsyncClient(**options) as viewer:
        assert status(await admin.get("/api/setup"), 200).json() == {"admin_ready": False}
        status(await admin.get("/api/nodes"), 401)
        bootstrap("win-admin", "Windows acceptance admin", admin_password)
        assert status(await admin.get("/api/setup"), 200).json() == {"admin_ready": True}

        credentials = {"username": "win-admin", "password": admin_password}
        status(await admin.post("/api/auth/login", json=credentials), 403)
        login = status(await admin.post("/api/auth/login", json=credentials, headers=ORIGIN), 200)
        assert login.json()["user"]["role"] == "admin"
        cookie = login.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("secure", "httponly", "samesite=strict"))
        admin_headers = {**ORIGIN, "X-CSRF-Token": login.json()["csrf"]}
        status(await admin.get("/app"), 200)
        status(await admin.get("/api/node-modules"), 200)
        workers = status(await admin.get("/api/workers"), 200).json()
        assert workers["workers"] == [] and workers["autostart"] is False

        user = {"username": "win-viewer", "display_name": "Windows acceptance viewer",
                "password": viewer_password, "role": "viewer"}
        status(await admin.post("/api/users", json=user, headers=ORIGIN), 403)
        created = status(await admin.post("/api/users", json=user, headers=admin_headers), 201).json()
        assert created["role"] == "viewer"
        login = status(await viewer.post("/api/auth/login", json={"username": "win-viewer", "password": viewer_password},
                                         headers=ORIGIN), 200)
        assert login.json()["user"]["role"] == "viewer"
        status(await viewer.get("/api/nodes"), 200)
        status(await viewer.get("/api/users"), 403)

        status(await admin.post(f"/api/users/{created['id']}/password", json={"password": secrets.token_urlsafe(24)},
                                headers=admin_headers), 200)
        status(await viewer.get("/api/session"), 401)
        status(await admin.post("/api/auth/logout", headers=admin_headers, content=b""), 200)
        status(await admin.get("/api/session"), 401)


async def check_web():
    """Keep all account, audit and runtime state inside a temporary Windows profile."""
    with tempfile.TemporaryDirectory(prefix="ipm-win-web-") as temporary:
        profile = Path(temporary)
        environment = {"LOCALAPPDATA": str(profile), "IP_MEDIA_TOOL_NODE_DIR": str(profile / "nodes"),
                       "IP_MEDIA_TOOL_SECURITY_DIR": str(profile / "security"),
                       "IP_MEDIA_TOOL_LOG_DIR": str(profile / "logs"), "IP_MEDIA_TOOL_COOKIE_SECURE": "true"}
        with patch.dict(os.environ, environment):
            from converter.control.app import app
            from converter.control.paths import identity_store
            from converter.runtime.service import RuntimeServer
            from converter.runtime.windows_service import serve_windows

            server = asyncio.create_task(serve_windows(RuntimeServer))
            try:
                endpoint = profile / "IP Media Tool Runtime" / "endpoint.json"
                async with asyncio.timeout(20):
                    while not endpoint.is_file():
                        if server.done():
                            server.result()
                            raise AssertionError("Runtime did not publish an endpoint.")
                        await asyncio.sleep(0.1)
                async with app.router.lifespan_context(app):
                    console = identity_store("admin.jsonl")
                    console.initialize()
                    await check_requests(app, console.bootstrap)
                audit = profile / "logs" / "audit"
                assert '"action": "admin.bootstrap"' in (audit / "admin.jsonl").read_text(encoding="utf-8")
                assert '"action": "auth.logout"' in (audit / "web.jsonl").read_text(encoding="utf-8")
            finally:
                server.cancel()
                with suppress(asyncio.CancelledError):
                    await server
    print("PASS WEB: roles, CSRF, session revocation, audit and runtime RPC")


if __name__ == "__main__":
    if os.name != "nt":
        raise SystemExit("This manual acceptance script requires Windows.")
    asyncio.run(check_web())
