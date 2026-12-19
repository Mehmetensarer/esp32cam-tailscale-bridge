"""End-to-end integration tests for rpi4_bridge with an in-process mock ESP32-CAM."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

import aiohttp
from aiohttp import web
from yarl import URL

BRIDGE_DIR = Path(__file__).resolve().parents[1]
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from app import BridgeConfig, create_internal_app, create_public_app  # noqa: E402
from auth import LoginRateLimiter, hash_password  # noqa: E402
from camera_manager import CameraManager  # noqa: E402

FAKE_JPEG_1 = b"\xff\xd8\xff\xe0MOCKJPEG1\xff\xd9"
FAKE_JPEG_2 = b"\xff\xd8\xff\xe0MOCKJPEG2\xff\xd9"


class MockEsp32Cam:
    """In-process mock ESP32-CAM with separate control and MJPEG stream servers."""

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.sleeping = True
        self.camera_ready = False
        self.flash = False
        self.framesize = "vga"
        self.quality = 12

        self.wake_calls = 0
        self.sleep_calls = 0
        self.stall_power_posts = False
        self.stream_connections = 0
        self.active_stream_count = 0
        self.max_concurrent_streams = 0

        self._ctrl_runner: web.AppRunner | None = None
        self._stream_runner: web.AppRunner | None = None
        self.control_port = 0
        self.stream_port = 0

    def _auth_ok(self, request: web.Request) -> bool:
        return request.headers.get("X-API-Key") == self.api_key

    def _status_dict(self) -> Dict[str, Any]:
        return {
            "sleeping": self.sleeping,
            "camera_ready": self.camera_ready,
            "streaming": self.active_stream_count > 0,
            "rssi": -54,
            "ip": "127.0.0.1",
            "uptime_s": 42,
            "framesize": self.framesize,
            "quality": self.quality,
            "flash": self.flash,
            "cpu_mhz": 80 if self.sleeping else 240,
            "free_heap": 120000,
        }

    async def start(self) -> None:
        ctrl_app = web.Application()
        ctrl_app.router.add_get("/status", self._handle_status)
        ctrl_app.router.add_post("/wake", self._handle_wake)
        ctrl_app.router.add_post("/sleep", self._handle_sleep)
        ctrl_app.router.add_post("/led", self._handle_led)
        ctrl_app.router.add_post("/config", self._handle_config)

        stream_app = web.Application()
        stream_app.router.add_get("/stream", self._handle_stream)

        self._ctrl_runner = web.AppRunner(ctrl_app, access_log=None)
        self._stream_runner = web.AppRunner(stream_app, access_log=None)
        await self._ctrl_runner.setup()
        await self._stream_runner.setup()

        ctrl_site = web.TCPSite(self._ctrl_runner, "127.0.0.1", 0)
        stream_site = web.TCPSite(self._stream_runner, "127.0.0.1", 0)
        await ctrl_site.start()
        await stream_site.start()

        self.control_port = ctrl_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.stream_port = stream_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    async def stop(self) -> None:
        if self._stream_runner is not None:
            await self._stream_runner.cleanup()
        if self._ctrl_runner is not None:
            await self._ctrl_runner.cleanup()

    async def _handle_status(self, request: web.Request) -> web.Response:
        if not self._auth_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response(self._status_dict())

    async def _handle_wake(self, request: web.Request) -> web.Response:
        if not self._auth_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.wake_calls += 1
        self.sleeping = False
        self.camera_ready = True
        if self.stall_power_posts:
            await asyncio.sleep(5.0)
        return web.json_response(self._status_dict())

    async def _handle_sleep(self, request: web.Request) -> web.Response:
        if not self._auth_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.sleep_calls += 1
        self.sleeping = True
        self.camera_ready = False
        self.flash = False
        if self.stall_power_posts:
            await asyncio.sleep(5.0)
        return web.json_response(self._status_dict())

    async def _handle_led(self, request: web.Request) -> web.Response:
        if not self._auth_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.flash = request.query.get("on", "0") == "1"
        return web.json_response(self._status_dict())

    async def _handle_config(self, request: web.Request) -> web.Response:
        if not self._auth_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if "framesize" in request.query:
            self.framesize = request.query["framesize"]
        if "quality" in request.query:
            self.quality = int(request.query["quality"])
        return web.json_response(self._status_dict())

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        if not self._auth_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if self.sleeping or not self.camera_ready:
            return web.json_response({"error": "camera_sleeping"}, status=503)

        self.stream_connections += 1
        self.active_stream_count += 1
        self.max_concurrent_streams = max(self.max_concurrent_streams, self.active_stream_count)

        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "multipart/x-mixed-replace;boundary=espcamframe"},
        )
        await resp.prepare(request)
        try:
            idx = 0
            while not self.sleeping:
                jpg = FAKE_JPEG_1 if idx % 2 == 0 else FAKE_JPEG_2
                idx += 1
                part = (
                    b"\r\n--espcamframe\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                    + jpg
                )
                await resp.write(part)
                await asyncio.sleep(0.03)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self.active_stream_count -= 1
        return resp


async def _setup_stack(idle_sleep_seconds: float = 0.5):
    api_key = "a" * 64
    esp = MockEsp32Cam(api_key=api_key)
    await esp.start()

    config = BridgeConfig(
        admin_username="admin",
        admin_password_hash=hash_password("SuperGucluSifre!2026"),
        session_secret="b" * 64,
        esp_api_key=api_key,
        esp32_host=None,
        esp32_control_port=esp.control_port,
        esp32_stream_port=esp.stream_port,
        idle_sleep_seconds=idle_sleep_seconds,
        cookie_secure="auto",
    )

    cam_mgr = CameraManager(
        esp_api_key=config.esp_api_key,
        default_esp_host=None,
        control_port=esp.control_port,
        stream_port=esp.stream_port,
        idle_sleep_seconds=idle_sleep_seconds,
    )
    limiter = LoginRateLimiter(max_attempts=5, window_seconds=600, lockout_seconds=900)
    pub_app = create_public_app(config, cam_mgr, rate_limiter=limiter)
    int_app = create_internal_app(cam_mgr)

    pub_runner = web.AppRunner(pub_app, access_log=None)
    int_runner = web.AppRunner(int_app, access_log=None)
    await pub_runner.setup()
    await int_runner.setup()

    pub_site = web.TCPSite(pub_runner, "127.0.0.1", 0)
    int_site = web.TCPSite(int_runner, "127.0.0.1", 0)
    await pub_site.start()
    await int_site.start()

    pub_port = pub_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    int_port = int_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    pub_url = f"http://127.0.0.1:{pub_port}"
    int_url = f"http://127.0.0.1:{int_port}"

    async def teardown() -> None:
        await cam_mgr.close()
        await pub_runner.cleanup()
        await int_runner.cleanup()
        await esp.stop()

    return esp, cam_mgr, pub_url, int_url, teardown


def _extract_csrf(html_text: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert match is not None, "CSRF token not found in login form"
    return match.group(1)


async def _login_client(client: aiohttp.ClientSession, pub_url: str, username: str, password: str):
    async with client.get(f"{pub_url}/login") as r:
        assert r.status == 200
        csrf = _extract_csrf(await r.text())
    return await client.post(
        f"{pub_url}/login",
        data={"username": username, "password": password, "csrf_token": csrf},
        headers={"Origin": pub_url},
        allow_redirects=False,
    )


def test_auth_lockout_csrf_and_isolation() -> None:
    async def run() -> None:
        _esp, _mgr, pub_url, int_url, teardown = await _setup_stack()
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                # 1. Unauthenticated checks
                async with client.get(f"{pub_url}/", allow_redirects=False) as r:
                    assert r.status == 302
                    assert r.headers["Location"] == "/login"
                async with client.get(f"{pub_url}/api/status") as r:
                    assert r.status == 401
                async with client.get(f"{pub_url}/stream") as r:
                    assert r.status == 401

                # 2. Internal endpoint must NOT exist on public listener
                async with client.post(f"{pub_url}/internal/register") as r:
                    assert r.status == 404

                # 3. Internal registration rejects wrong API key
                async with client.post(
                    f"{int_url}/internal/register",
                    headers={"X-API-Key": "wrong"},
                    json={"ip": "127.0.0.1"},
                ) as r:
                    assert r.status == 401

                # 4. Five wrong passwords trigger 429 lockout for that forwarded IP
                for attempt in range(5):
                    async with client.get(f"{pub_url}/login") as r_get:
                        csrf = _extract_csrf(await r_get.text())
                    async with client.post(
                        f"{pub_url}/login",
                        data={"username": "admin", "password": f"bad-{attempt}", "csrf_token": csrf},
                        headers={"Origin": pub_url, "X-Forwarded-For": "203.0.113.55"},
                    ) as r_bad:
                        assert r_bad.status == 401

                async with client.post(
                    f"{pub_url}/login",
                    data={"username": "admin", "password": "SuperGucluSifre!2026", "csrf_token": "x"},
                    headers={"Origin": pub_url, "X-Forwarded-For": "203.0.113.55"},
                ) as r_locked:
                    assert r_locked.status == 429

                # 5. Valid login from a non-locked IP succeeds and sets hardened cookie
                resp = await _login_client(client, pub_url, "admin", "SuperGucluSifre!2026")
                async with resp:
                    assert resp.status == 303
                    set_cookie = resp.headers.get("Set-Cookie", "")
                    assert "HttpOnly" in set_cookie
                    assert "SameSite=Strict" in set_cookie

                # 6. Authenticated index & status work; security headers present
                async with client.get(f"{pub_url}/") as r:
                    assert r.status == 200
                    assert r.headers.get("X-Frame-Options") == "DENY"
                    assert r.headers.get("X-Content-Type-Options") == "nosniff"
                    assert "default-src 'self'" in r.headers.get("Content-Security-Policy", "")

                # 7. Logout revokes session cookie
                saved_cookie = client.cookie_jar.filter_cookies(URL(pub_url))["espcam_session"].value
                async with client.post(
                    f"{pub_url}/logout",
                    headers={"Origin": pub_url},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 303

                # Using old cookie directly after logout must return 401
                async with aiohttp.ClientSession() as raw_client:
                    async with raw_client.get(
                        f"{pub_url}/api/status",
                        headers={"Cookie": f"espcam_session={saved_cookie}"},
                    ) as r:
                        assert r.status == 401
        finally:
            await teardown()

    asyncio.run(run())


def test_wake_fanout_idle_sleep_and_cancel() -> None:
    async def run() -> None:
        esp, _mgr, pub_url, int_url, teardown = await _setup_stack(idle_sleep_seconds=0.5)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                # Register mock ESP32 via internal API
                async with client.post(
                    f"{int_url}/internal/register",
                    headers={"X-API-Key": esp.api_key},
                    json={"ip": "127.0.0.1", "sleeping": True, "camera_ready": False},
                ) as r:
                    assert r.status == 200

                resp = await _login_client(client, pub_url, "admin", "SuperGucluSifre!2026")
                async with resp:
                    assert resp.status == 303

                # Open TWO simultaneous viewers while ESP32 starts sleeping
                assert esp.sleeping is True
                s1 = await client.get(f"{pub_url}/stream")
                s2 = await client.get(f"{pub_url}/stream")
                assert s1.status == 200
                assert s2.status == 200

                chunk1 = await s1.content.read(128)
                chunk2 = await s2.content.read(128)
                assert b"--espcamframe" in chunk1 and b"MOCKJPEG" in chunk1
                assert b"--espcamframe" in chunk2 and b"MOCKJPEG" in chunk2

                # Only ONE wake and ONE upstream connection to ESP32!
                assert esp.wake_calls == 1
                assert esp.max_concurrent_streams == 1
                assert esp.sleeping is False

                # Disconnect both viewers
                s1.close()
                s2.close()
                await asyncio.sleep(0.15)
                # Upstream must have closed immediately, sleep NOT called yet
                assert esp.active_stream_count == 0
                assert esp.sleep_calls == 0

                # Reconnect within 0.5s grace window -> cancels sleep timer!
                s3 = await client.get(f"{pub_url}/stream")
                assert s3.status == 200
                chunk3 = await s3.content.read(128)
                assert b"MOCKJPEG" in chunk3
                await asyncio.sleep(0.55)
                assert esp.sleep_calls == 0
                assert esp.sleeping is False

                # Now disconnect and wait past idle_sleep_seconds (0.5s) -> /sleep triggered!
                s3.close()
                await asyncio.sleep(0.75)
                assert esp.sleep_calls == 1
                assert esp.sleeping is True
        finally:
            await teardown()

    asyncio.run(run())


def test_wake_and_sleep_recover_from_post_timeout() -> None:
    async def run() -> None:
        esp, _mgr, pub_url, int_url, teardown = await _setup_stack(idle_sleep_seconds=0.5)
        esp.stall_power_posts = True
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                async with client.post(
                    f"{int_url}/internal/register",
                    headers={"X-API-Key": esp.api_key},
                    json={"ip": "127.0.0.1", "sleeping": True, "camera_ready": False},
                ) as r:
                    assert r.status == 200

                resp = await _login_client(client, pub_url, "admin", "SuperGucluSifre!2026")
                async with resp:
                    assert resp.status == 303

                # /wake POST stalls past 4s timeout, yet CameraManager verifies via GET /status and streams!
                s1 = await client.get(f"{pub_url}/stream")
                assert s1.status == 200
                chunk = await s1.content.read(128)
                assert b"--espcamframe" in chunk and b"MOCKJPEG" in chunk
                s1.close()

                # /sleep POST also stalls past 3.5s timeout, yet CameraManager verifies via GET /status!
                async with client.post(
                    f"{pub_url}/api/sleep",
                    headers={"Origin": pub_url},
                    json={},
                ) as r_sleep:
                    assert r_sleep.status == 200
                    st = await r_sleep.json()
                    assert st["sleeping"] is True
        finally:
            await teardown()

    asyncio.run(run())


def test_mobile_origin_null_and_forwarded_port_normalization() -> None:
    async def run() -> None:
        _esp, _mgr, pub_url, _int_url, teardown = await _setup_stack()
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                # 1. Origin: null with valid CSRF token succeeds (mobile WebViews / privacy browsers)
                async with client.get(f"{pub_url}/login") as r_get:
                    csrf = _extract_csrf(await r_get.text())
                async with client.post(
                    f"{pub_url}/login",
                    data={"username": "admin", "password": "SuperGucluSifre!2026", "csrf_token": csrf},
                    headers={"Origin": "null"},
                    allow_redirects=False,
                ) as r_null:
                    assert r_null.status == 303

                # 2. Cross-site evil Origin still rejected with 403
                client.cookie_jar.clear()
                async with client.get(f"{pub_url}/login") as r_get:
                    csrf2 = _extract_csrf(await r_get.text())
                async with client.post(
                    f"{pub_url}/login",
                    data={"username": "admin", "password": "SuperGucluSifre!2026", "csrf_token": csrf2},
                    headers={"Origin": "https://evil.example"},
                    allow_redirects=False,
                ) as r_evil:
                    assert r_evil.status == 403

                # 3. X-Forwarded-Host with explicit :443 matches https Origin without :443
                client.cookie_jar.clear()
                async with client.get(f"{pub_url}/login") as r_get:
                    csrf3 = _extract_csrf(await r_get.text())
                async with client.post(
                    f"{pub_url}/login",
                    data={"username": "admin", "password": "SuperGucluSifre!2026", "csrf_token": csrf3},
                    headers={
                        "Origin": "https://rpi4-espcam.example.ts.net",
                        "X-Forwarded-Host": "rpi4-espcam.example.ts.net:443",
                    },
                    allow_redirects=False,
                ) as r_xfh:
                    assert r_xfh.status == 303
        finally:
            await teardown()

    asyncio.run(run())
