"""Dual-listener aiohttp server for secure ESP32-CAM Tailscale bridging."""

from __future__ import annotations

import asyncio
import html
import hmac
import ipaddress
import logging
import os
import signal
import socket
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from aiohttp import web

from auth import (
    LoginRateLimiter,
    SessionManager,
    get_client_ip,
    is_https_request,
    verify_password,
)
from camera_manager import CameraManager, EspUnavailableError

logger = logging.getLogger("espcam.app")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
SESSION_COOKIE_NAME = "espcam_session"


@dataclass
class BridgeConfig:
    admin_username: str
    admin_password_hash: str
    session_secret: str
    esp_api_key: str
    esp32_host: Optional[str] = "esp32cam-bridge.local"
    esp32_control_port: int = 80
    esp32_stream_port: int = 81
    public_host: str = "127.0.0.1"
    public_port: int = 8080
    internal_host: str = "0.0.0.0"
    internal_port: int = 8081
    tls_host: str = "0.0.0.0"
    tls_port: int = 8443
    tls_cert_file: Optional[str] = None
    tls_key_file: Optional[str] = None
    idle_sleep_seconds: float = 300.0
    session_ttl_seconds: int = 43200
    cookie_secure: str = "auto"

    @classmethod
    def from_env(cls, env_file: Optional[Path] = None) -> "BridgeConfig":
        file_vars: Dict[str, str] = {}
        target = env_file or (BASE_DIR / ".env")
        if target.exists():
            for raw_line in target.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                file_vars[k.strip()] = v.strip().strip('"').strip("'")

        def get(key: str, default: str = "") -> str:
            return os.environ.get(key, file_vars.get(key, default))

        required = ["ADMIN_USERNAME", "ADMIN_PASSWORD_HASH", "SESSION_SECRET", "ESP_API_KEY"]
        missing = [k for k in required if not get(k)]
        if missing:
            raise RuntimeError(f"Missing required configuration keys: {', '.join(missing)}")

        return cls(
            admin_username=get("ADMIN_USERNAME"),
            admin_password_hash=get("ADMIN_PASSWORD_HASH"),
            session_secret=get("SESSION_SECRET"),
            esp_api_key=get("ESP_API_KEY"),
            esp32_host=get("ESP32_HOST", "esp32cam-bridge.local") or None,
            esp32_control_port=int(get("ESP32_CONTROL_PORT", "80")),
            esp32_stream_port=int(get("ESP32_STREAM_PORT", "81")),
            public_host=get("PUBLIC_HOST", "127.0.0.1"),
            public_port=int(get("PUBLIC_PORT", "8080")),
            internal_host=get("INTERNAL_HOST", "0.0.0.0"),
            internal_port=int(get("INTERNAL_PORT", "8081")),
            tls_host=get("TLS_HOST", "0.0.0.0"),
            tls_port=int(get("TLS_PORT", "8443")),
            tls_cert_file=get("TLS_CERT_FILE", "") or None,
            tls_key_file=get("TLS_KEY_FILE", "") or None,
            idle_sleep_seconds=float(get("IDLE_SLEEP_SECONDS", "300")),
            session_ttl_seconds=int(get("SESSION_TTL_SECONDS", "43200")),
            cookie_secure=get("COOKIE_SECURE", "auto"),
        )


CONFIG_KEY = web.AppKey("config", BridgeConfig)
CAMERA_MGR_KEY = web.AppKey("camera_mgr", CameraManager)
SESSIONS_KEY = web.AppKey("sessions", SessionManager)
RATE_LIMITER_KEY = web.AppKey("rate_limiter", LoginRateLimiter)


def _render_template(name: str, **context: str) -> str:
    raw = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
    for k, v in context.items():
        raw = raw.replace(f"{{{{{k}}}}}", v)
    return raw


def _normalize_host(value: str) -> str:
    host = value.strip().lower()
    if host.endswith(":443"):
        return host[:-4]
    if host.endswith(":80"):
        return host[:-3]
    return host


def _check_same_origin(request: web.Request, allow_null_origin: bool = False) -> bool:
    """Defense-in-depth CSRF check for POST requests behind Tailscale reverse proxy."""
    expected_hosts = set()
    if request.headers.get("X-Forwarded-Host"):
        expected_hosts.add(_normalize_host(request.headers["X-Forwarded-Host"].split(",")[0]))
    if request.headers.get("Host"):
        expected_hosts.add(_normalize_host(request.headers["Host"]))
    if request.host:
        expected_hosts.add(_normalize_host(request.host))

    origin = request.headers.get("Origin")
    if origin:
        if origin.strip().lower() == "null" and allow_null_origin:
            pass
        else:
            parsed = urlparse(origin)
            if _normalize_host(parsed.netloc) not in expected_hosts:
                logger.warning(
                    "Same-origin check failed on Origin: origin=%r host=%r xfh=%r",
                    origin,
                    request.headers.get("Host"),
                    request.headers.get("X-Forwarded-Host"),
                )
                return False

    referer = request.headers.get("Referer")
    if referer:
        parsed = urlparse(referer)
        if parsed.netloc and _normalize_host(parsed.netloc) not in expected_hosts:
            logger.warning(
                "Same-origin check failed on Referer: referer=%r host=%r xfh=%r",
                referer,
                request.headers.get("Host"),
                request.headers.get("X-Forwarded-Host"),
            )
            return False

    return True


def _get_session(request: web.Request) -> Optional[Dict[str, Any]]:
    sessions: SessionManager = request.app[SESSIONS_KEY]
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return sessions.verify_session(token)


@web.middleware
async def security_headers_middleware(
    request: web.Request,
    handler: web.Handler,
) -> web.StreamResponse:
    response = await handler(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' blob: data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if not request.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


async def handle_login_get(request: web.Request) -> web.Response:
    if _get_session(request):
        raise web.HTTPFound("/")
    sessions: SessionManager = request.app[SESSIONS_KEY]
    csrf_token = sessions.create_csrf_token()
    body = _render_template(
        "login.html",
        ERROR_BLOCK="",
        CSRF_TOKEN=html.escape(csrf_token, quote=True),
    )
    return web.Response(text=body, content_type="text/html")


async def handle_login_post(request: web.Request) -> web.Response:
    config: BridgeConfig = request.app[CONFIG_KEY]
    sessions: SessionManager = request.app[SESSIONS_KEY]
    limiter: LoginRateLimiter = request.app[RATE_LIMITER_KEY]
    client_ip = get_client_ip(request)

    blocked, retry_after = limiter.is_blocked(client_ip)
    if blocked:
        csrf_token = sessions.create_csrf_token()
        body = _render_template(
            "login.html",
            ERROR_BLOCK=(
                f'<div class="alert">Çok fazla hatalı giriş denemesi. '
                f"{retry_after} saniye sonra tekrar deneyin.</div>"
            ),
            CSRF_TOKEN=html.escape(csrf_token, quote=True),
        )
        return web.Response(
            text=body,
            status=429,
            content_type="text/html",
            headers={"Retry-After": str(retry_after)},
        )

    if not _check_same_origin(request, allow_null_origin=True):
        return web.Response(text="Origin doğrulaması başarısız.", status=403)

    form = await request.post()
    csrf_token = str(form.get("csrf_token", ""))
    if not sessions.verify_csrf_token(csrf_token):
        new_csrf = sessions.create_csrf_token()
        body = _render_template(
            "login.html",
            ERROR_BLOCK='<div class="alert">Oturum formu süresi doldu, lütfen tekrar deneyin.</div>',
            CSRF_TOKEN=html.escape(new_csrf, quote=True),
        )
        return web.Response(text=body, status=403, content_type="text/html")

    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))

    user_ok = hmac.compare_digest(
        username.encode("utf-8"),
        config.admin_username.encode("utf-8"),
    )
    pass_ok = verify_password(password, config.admin_password_hash)

    if not (user_ok and pass_ok):
        limiter.record_failure(client_ip)
        await asyncio.sleep(0.5)
        new_csrf = sessions.create_csrf_token()
        body = _render_template(
            "login.html",
            ERROR_BLOCK='<div class="alert">Kullanıcı adı veya şifre hatalı.</div>',
            CSRF_TOKEN=html.escape(new_csrf, quote=True),
        )
        return web.Response(text=body, status=401, content_type="text/html")

    limiter.record_success(client_ip)
    token = sessions.create_session(username)
    resp = web.HTTPSeeOther("/")
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=config.session_ttl_seconds,
        httponly=True,
        samesite="Strict",
        secure=is_https_request(request, config.cookie_secure),
        path="/",
    )
    raise resp


async def handle_logout(request: web.Request) -> web.Response:
    if not _check_same_origin(request, allow_null_origin=True):
        return web.Response(text="Origin doğrulaması başarısız.", status=403)
    sessions: SessionManager = request.app[SESSIONS_KEY]
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        sessions.revoke_session(token)
    resp = web.HTTPSeeOther("/login")
    resp.del_cookie(SESSION_COOKIE_NAME, path="/")
    raise resp


async def handle_index(request: web.Request) -> web.Response:
    session = _get_session(request)
    if not session:
        raise web.HTTPFound("/login")
    body = _render_template(
        "index.html",
        USERNAME=html.escape(str(session.get("sub", "admin"))),
    )
    return web.Response(text=body, content_type="text/html")


async def handle_stream(request: web.Request) -> web.StreamResponse:
    if not _get_session(request):
        return web.json_response({"error": "unauthorized"}, status=401)

    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    try:
        queue = await camera_mgr.add_viewer()
    except EspUnavailableError as exc:
        return web.json_response({"error": str(exc)}, status=503)

    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "multipart/x-mixed-replace;boundary=espcamframe",
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    await response.prepare(request)
    if request.transport is not None:
        sock = request.transport.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    try:
        while True:
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=20.0)
            except asyncio.TimeoutError:
                # Keep checking connection liveness if camera temporarily stalls
                if request.transport is None or request.transport.is_closing():
                    break
                continue

            if frame is None:
                break

            part_hdr = (
                b"--espcamframe\r\n"
                b"Content-Type: image/jpeg\r\n"
                + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
            )
            await asyncio.wait_for(
                response.write(part_hdr + frame + b"\r\n"),
                timeout=5.0,
            )
    except (asyncio.CancelledError, asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        await camera_mgr.remove_viewer(queue)

    return response


async def handle_api_status(request: web.Request) -> web.Response:
    if not _get_session(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    refresh = request.query.get("refresh", "0") == "1"
    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    status = await camera_mgr.get_status(refresh=refresh)
    return web.json_response(status)


async def handle_api_wake(request: web.Request) -> web.Response:
    if not _get_session(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not _check_same_origin(request):
        return web.json_response({"error": "forbidden"}, status=403)
    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    try:
        await camera_mgr.wake()
        return web.json_response(await camera_mgr.get_status(refresh=False))
    except EspUnavailableError as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def handle_api_sleep(request: web.Request) -> web.Response:
    if not _get_session(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not _check_same_origin(request):
        return web.json_response({"error": "forbidden"}, status=403)
    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    try:
        await camera_mgr.sleep_now()
        return web.json_response(await camera_mgr.get_status(refresh=False))
    except EspUnavailableError as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def handle_api_led(request: web.Request) -> web.Response:
    if not _get_session(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not _check_same_origin(request):
        return web.json_response({"error": "forbidden"}, status=403)

    on_val = False
    try:
        data = await request.json()
        on_val = bool(data.get("on", False))
    except Exception:
        on_val = request.query.get("on", "0") in ("1", "true")

    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    try:
        await camera_mgr.set_led(on_val)
        return web.json_response(await camera_mgr.get_status(refresh=False))
    except EspUnavailableError as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def handle_api_config(request: web.Request) -> web.Response:
    if not _get_session(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not _check_same_origin(request):
        return web.json_response({"error": "forbidden"}, status=403)

    try:
        data = await request.json()
        if not isinstance(data, dict):
            return web.json_response({"error": "invalid_json"}, status=400)
        kwargs: Dict[str, Any] = {}
        if "framesize" in data:
            kwargs["framesize"] = str(data["framesize"]).lower()
        for int_key in ("quality", "brightness", "contrast", "saturation", "ae_level", "gainceiling", "hmirror", "vflip"):
            if int_key in data:
                kwargs[int_key] = int(data[int_key])
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400)

    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    try:
        await camera_mgr.set_config(**kwargs)
        return web.json_response(await camera_mgr.get_status(refresh=False))
    except EspUnavailableError as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def handle_healthz(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def handle_internal_register(request: web.Request) -> web.Response:
    camera_mgr: CameraManager = request.app[CAMERA_MGR_KEY]
    api_key = request.headers.get("X-API-Key")
    if not camera_mgr.verify_esp_api_key(api_key):
        return web.json_response({"error": "unauthorized"}, status=401)

    payload: Dict[str, Any] = {}
    try:
        raw = await request.json()
        if isinstance(raw, dict):
            payload = raw
    except Exception:
        payload = {}

    peer_ip = request.remote or ""
    body_ip = str(payload.get("ip", "")).strip()

    chosen_ip = ""
    if peer_ip and peer_ip not in ("127.0.0.1", "::1"):
        chosen_ip = peer_ip
    elif body_ip:
        try:
            ipaddress.ip_address(body_ip)
            chosen_ip = body_ip
        except ValueError:
            chosen_ip = peer_ip
    else:
        chosen_ip = peer_ip

    camera_mgr.register_esp(chosen_ip, payload)
    return web.json_response({"registered": True, "ip": chosen_ip})


def create_public_app(
    config: BridgeConfig,
    camera_mgr: CameraManager,
    sessions: Optional[SessionManager] = None,
    rate_limiter: Optional[LoginRateLimiter] = None,
) -> web.Application:
    app = web.Application(middlewares=[security_headers_middleware])
    app[CONFIG_KEY] = config
    app[CAMERA_MGR_KEY] = camera_mgr
    app[SESSIONS_KEY] = sessions or SessionManager(
        config.session_secret,
        ttl_seconds=config.session_ttl_seconds,
    )
    app[RATE_LIMITER_KEY] = rate_limiter or LoginRateLimiter()

    app.router.add_get("/login", handle_login_get)
    app.router.add_post("/login", handle_login_post)
    app.router.add_post("/logout", handle_logout)
    app.router.add_get("/", handle_index)
    app.router.add_get("/stream", handle_stream)
    app.router.add_get("/api/status", handle_api_status)
    app.router.add_post("/api/wake", handle_api_wake)
    app.router.add_post("/api/sleep", handle_api_sleep)
    app.router.add_post("/api/led", handle_api_led)
    app.router.add_post("/api/config", handle_api_config)
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_static("/static", STATIC_DIR)
    return app


def create_internal_app(camera_mgr: CameraManager) -> web.Application:
    app = web.Application()
    app[CAMERA_MGR_KEY] = camera_mgr
    app.router.add_post("/internal/register", handle_internal_register)
    app.router.add_get("/internal/healthz", handle_healthz)
    return app


async def run_servers(config: BridgeConfig) -> None:
    camera_mgr = CameraManager(
        esp_api_key=config.esp_api_key,
        default_esp_host=config.esp32_host,
        control_port=config.esp32_control_port,
        stream_port=config.esp32_stream_port,
        idle_sleep_seconds=config.idle_sleep_seconds,
    )
    public_app = create_public_app(config, camera_mgr)
    internal_app = create_internal_app(camera_mgr)

    public_runner = web.AppRunner(public_app, access_log=None)
    internal_runner = web.AppRunner(internal_app, access_log=None)

    await public_runner.setup()
    await internal_runner.setup()

    public_site = web.TCPSite(public_runner, config.public_host, config.public_port)
    internal_site = web.TCPSite(internal_runner, config.internal_host, config.internal_port)

    await public_site.start()
    await internal_site.start()

    logger.info("Public Web UI listening on http://%s:%d", config.public_host, config.public_port)
    logger.info("Internal ESP32 register listening on http://%s:%d", config.internal_host, config.internal_port)

    if (
        config.tls_cert_file
        and config.tls_key_file
        and Path(config.tls_cert_file).exists()
        and Path(config.tls_key_file).exists()
    ):
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_ctx.load_cert_chain(config.tls_cert_file, config.tls_key_file)
        tls_site = web.TCPSite(public_runner, config.tls_host, config.tls_port, ssl_context=ssl_ctx)
        await tls_site.start()
        logger.info("Direct TLS Web UI listening on https://%s:%d", config.tls_host, config.tls_port)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        logger.info("Shutting down servers...")
        await camera_mgr.close()
        await public_runner.cleanup()
        await internal_runner.cleanup()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    config = BridgeConfig.from_env()
    try:
        asyncio.run(run_servers(config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
