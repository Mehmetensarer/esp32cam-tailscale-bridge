"""Asyncio ESP32-CAM lifecycle, MJPEG fan-out stream, and 5-minute sleep manager."""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Optional, Set

import aiohttp

logger = logging.getLogger("espcam.camera")


class EspUnavailableError(RuntimeError):
    """Raised when the ESP32-CAM cannot be reached or woken up."""


@dataclass
class CameraState:
    esp_ip: Optional[str] = None
    last_seen_epoch: Optional[float] = None
    sleeping: bool = True
    camera_ready: bool = False
    streaming: bool = False
    rssi: Optional[int] = None
    uptime_s: Optional[int] = None
    framesize: str = "vga"
    quality: int = 20
    brightness: int = 0
    contrast: int = 1
    saturation: int = 0
    ae_level: int = 0
    gainceiling: int = 3
    hmirror: int = 0
    vflip: int = 0
    flash: bool = False
    cpu_mhz: Optional[int] = None
    free_heap: Optional[int] = None
    last_error: Optional[str] = None
    idle_deadline_monotonic: Optional[float] = None
    raw_extra: Dict[str, Any] = field(default_factory=dict)


class CameraManager:
    """Coordinates ESP32-CAM wake/sleep transitions and single-upstream MJPEG fan-out."""

    def __init__(
        self,
        esp_api_key: str,
        default_esp_host: Optional[str] = None,
        control_port: int = 80,
        stream_port: int = 81,
        idle_sleep_seconds: float = 300.0,
    ) -> None:
        if not esp_api_key:
            raise ValueError("ESP_API_KEY must not be empty")
        self._api_key = esp_api_key
        self._control_port = control_port
        self._stream_port = stream_port
        self._idle_sleep_seconds = idle_sleep_seconds

        self.state = CameraState(esp_ip=default_esp_host or None)

        self._session: Optional[aiohttp.ClientSession] = None
        self._lifecycle_lock = asyncio.Lock()
        self._viewers: Set[asyncio.Queue[Optional[bytes]]] = set()
        self._upstream_task: Optional[asyncio.Task[None]] = None
        self._idle_sleep_task: Optional[asyncio.Task[None]] = None
        self._frame_times: Deque[float] = deque()
        self._closed = False

    def verify_esp_api_key(self, candidate: Optional[str]) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate, self._api_key)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=None, connect=5.0, sock_connect=5.0, sock_read=15.0)
            connector = aiohttp.TCPConnector(limit=10, force_close=False)
            self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self._session

    async def close(self) -> None:
        self._closed = True
        self._cancel_idle_timer()
        await self._stop_upstream()
        for q in list(self._viewers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._viewers.clear()
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def register_esp(self, ip: str, payload: Optional[Dict[str, Any]] = None) -> None:
        """Update ESP32-CAM IP and status from LAN registration heartbeat."""
        if ip:
            self.state.esp_ip = ip
        self.state.last_seen_epoch = time.time()
        self.state.last_error = None
        if payload:
            self._apply_status_payload(payload)
        logger.info("Registered ESP32-CAM at %s (sleeping=%s)", self.state.esp_ip, self.state.sleeping)

    def _apply_status_payload(self, data: Dict[str, Any]) -> None:
        if "sleeping" in data:
            self.state.sleeping = bool(data["sleeping"])
        if "camera_ready" in data:
            self.state.camera_ready = bool(data["camera_ready"])
        if "streaming" in data:
            self.state.streaming = bool(data["streaming"])
        if "rssi" in data:
            self.state.rssi = data["rssi"]
        if "uptime_s" in data:
            self.state.uptime_s = data["uptime_s"]
        if "framesize" in data:
            self.state.framesize = str(data["framesize"])
        if "quality" in data:
            self.state.quality = int(data["quality"])
        if "brightness" in data:
            self.state.brightness = int(data["brightness"])
        if "contrast" in data:
            self.state.contrast = int(data["contrast"])
        if "saturation" in data:
            self.state.saturation = int(data["saturation"])
        if "ae_level" in data:
            self.state.ae_level = int(data["ae_level"])
        if "gainceiling" in data:
            self.state.gainceiling = int(data["gainceiling"])
        if "hmirror" in data:
            self.state.hmirror = int(data["hmirror"])
        if "vflip" in data:
            self.state.vflip = int(data["vflip"])
        if "flash" in data:
            self.state.flash = bool(data["flash"])
        if "cpu_mhz" in data:
            self.state.cpu_mhz = data["cpu_mhz"]
        if "free_heap" in data:
            self.state.free_heap = data["free_heap"]

    def _require_esp_ip(self) -> str:
        if not self.state.esp_ip:
            raise EspUnavailableError("ESP32-CAM henüz köprüye kayıt olmadı.")
        return self.state.esp_ip

    async def _control_request(
        self,
        method: str,
        path: str,
        timeout_sec: float = 8.0,
    ) -> Dict[str, Any]:
        ip = self._require_esp_ip()
        url = f"http://{ip}:{self._control_port}{path}"
        session = await self._get_session()
        headers = {"X-API-Key": self._api_key}
        try:
            async with session.request(
                method,
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise EspUnavailableError(f"ESP32 {path} HTTP {resp.status}: {data}")
                if isinstance(data, dict):
                    self.state.last_seen_epoch = time.time()
                    self.state.last_error = None
                    self._apply_status_payload(data)
                    return data
                return {}
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            self.state.last_error = str(exc)
            raise EspUnavailableError(f"ESP32-CAM erişilemiyor ({url}): {exc}") from exc

    async def get_status(self, refresh: bool = False) -> Dict[str, Any]:
        if refresh and self.state.esp_ip:
            try:
                await self._control_request("GET", "/status", timeout_sec=3.0)
            except EspUnavailableError:
                pass

        idle_remaining: Optional[int] = None
        if self.state.idle_deadline_monotonic is not None and not self.state.sleeping:
            idle_remaining = max(0, int(self.state.idle_deadline_monotonic - time.monotonic()))

        return {
            "esp_ip": self.state.esp_ip,
            "connected": self.state.last_seen_epoch is not None and (time.time() - self.state.last_seen_epoch) < 180,
            "last_seen_age_s": (
                int(time.time() - self.state.last_seen_epoch)
                if self.state.last_seen_epoch is not None
                else None
            ),
            "sleeping": self.state.sleeping,
            "camera_ready": self.state.camera_ready,
            "streaming": self._upstream_task is not None and not self._upstream_task.done(),
            "viewers": len(self._viewers),
            "idle_sleep_seconds": int(self._idle_sleep_seconds),
            "idle_countdown_s": idle_remaining,
            "rssi": self.state.rssi,
            "uptime_s": self.state.uptime_s,
            "framesize": self.state.framesize,
            "quality": self.state.quality,
            "brightness": self.state.brightness,
            "contrast": self.state.contrast,
            "saturation": self.state.saturation,
            "ae_level": self.state.ae_level,
            "gainceiling": self.state.gainceiling,
            "hmirror": self.state.hmirror,
            "vflip": self.state.vflip,
            "flash": self.state.flash,
            "cpu_mhz": self.state.cpu_mhz,
            "free_heap": self.state.free_heap,
            "fps": self._current_fps(),
            "last_error": self.state.last_error,
        }

    def _current_fps(self) -> float:
        if self._upstream_task is None or self._upstream_task.done():
            self._frame_times.clear()
            return 0.0
        now = time.monotonic()
        while self._frame_times and (now - self._frame_times[0]) > 2.0:
            self._frame_times.popleft()
        if len(self._frame_times) < 2:
            return float(len(self._frame_times))
        span = now - self._frame_times[0]
        if span <= 0.05:
            return 0.0
        return round(len(self._frame_times) / span, 1)

    async def _verify_state_via_status(
        self,
        expect_sleeping: bool,
        retries: int = 4,
        delay_sec: float = 0.5,
    ) -> Optional[Dict[str, Any]]:
        """Poll GET /status after a wake/sleep POST stalls during ESP32 clock/Wi-Fi transition."""
        for _ in range(retries):
            await asyncio.sleep(delay_sec)
            try:
                data = await self._control_request("GET", "/status", timeout_sec=3.0)
            except EspUnavailableError:
                continue
            if expect_sleeping and data.get("sleeping"):
                return data
            if not expect_sleeping and data.get("camera_ready") and not data.get("sleeping"):
                return data
        return None

    async def wake(self) -> Dict[str, Any]:
        async with self._lifecycle_lock:
            self._cancel_idle_timer()
            return await self._wake_locked()

    async def _wake_locked(self) -> Dict[str, Any]:
        logger.info("Sending /wake to ESP32-CAM (%s)", self.state.esp_ip)
        try:
            return await self._control_request("POST", "/wake", timeout_sec=4.0)
        except EspUnavailableError as exc:
            verified = await self._verify_state_via_status(
                expect_sleeping=False,
                retries=5,
                delay_sec=0.5,
            )
            if verified is not None:
                logger.info("ESP32-CAM wake verified via /status after POST stall")
                return verified
            raise exc

    async def sleep_now(self) -> Dict[str, Any]:
        async with self._lifecycle_lock:
            self._cancel_idle_timer()
            await self._stop_upstream()
            return await self._sleep_locked()

    async def _sleep_locked(self) -> Dict[str, Any]:
        logger.info("Sending /sleep to ESP32-CAM (%s)", self.state.esp_ip)
        try:
            return await self._control_request("POST", "/sleep", timeout_sec=3.5)
        except EspUnavailableError as exc:
            verified = await self._verify_state_via_status(
                expect_sleeping=True,
                retries=4,
                delay_sec=0.5,
            )
            if verified is not None:
                logger.info("ESP32-CAM sleep verified via /status after POST stall")
                return verified
            raise exc

    async def set_led(self, on: bool) -> Dict[str, Any]:
        val = "1" if on else "0"
        return await self._control_request("POST", f"/led?on={val}", timeout_sec=5.0)

    async def set_config(
        self,
        framesize: Optional[str] = None,
        quality: Optional[int] = None,
        brightness: Optional[int] = None,
        contrast: Optional[int] = None,
        saturation: Optional[int] = None,
        ae_level: Optional[int] = None,
        gainceiling: Optional[int] = None,
        hmirror: Optional[int] = None,
        vflip: Optional[int] = None,
    ) -> Dict[str, Any]:
        params = []
        if framesize in ("qvga", "cif", "hvga", "vga", "svga"):
            params.append(f"framesize={framesize}")
        if quality is not None and 10 <= quality <= 40:
            params.append(f"quality={quality}")
        if brightness is not None and -2 <= brightness <= 2:
            params.append(f"brightness={brightness}")
        if contrast is not None and -2 <= contrast <= 2:
            params.append(f"contrast={contrast}")
        if saturation is not None and -2 <= saturation <= 2:
            params.append(f"saturation={saturation}")
        if ae_level is not None and -2 <= ae_level <= 2:
            params.append(f"ae_level={ae_level}")
        if gainceiling is not None and 0 <= gainceiling <= 6:
            params.append(f"gainceiling={gainceiling}")
        if hmirror is not None:
            params.append(f"hmirror={1 if hmirror else 0}")
        if vflip is not None:
            params.append(f"vflip={1 if vflip else 0}")
        if not params:
            return await self.get_status(refresh=False)
        query = "&".join(params)
        return await self._control_request("POST", f"/config?{query}", timeout_sec=5.0)

    def _cancel_idle_timer(self) -> None:
        if self._idle_sleep_task is not None and not self._idle_sleep_task.done():
            self._idle_sleep_task.cancel()
        self._idle_sleep_task = None
        self.state.idle_deadline_monotonic = None

    def _schedule_idle_sleep(self) -> None:
        self._cancel_idle_timer()
        if self._closed or self.state.sleeping:
            return
        self.state.idle_deadline_monotonic = time.monotonic() + self._idle_sleep_seconds
        self._idle_sleep_task = asyncio.create_task(self._idle_sleep_worker())
        logger.info("No viewers left; scheduled ESP32 sleep in %.1fs", self._idle_sleep_seconds)

    async def _idle_sleep_worker(self) -> None:
        try:
            await asyncio.sleep(self._idle_sleep_seconds)
            async with self._lifecycle_lock:
                if self._viewers or self._closed:
                    return
                if not self.state.sleeping and self.state.esp_ip:
                    try:
                        await self._sleep_locked()
                    except EspUnavailableError as exc:
                        logger.warning("Idle sleep command failed: %s", exc)
                self.state.idle_deadline_monotonic = None
        except asyncio.CancelledError:
            return

    async def add_viewer(self) -> asyncio.Queue[Optional[bytes]]:
        """Register a web stream viewer, waking ESP32 and starting upstream relay if needed."""
        async with self._lifecycle_lock:
            self._cancel_idle_timer()
            if self.state.sleeping or not self.state.camera_ready:
                await self._wake_locked()

            queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue(maxsize=1)
            self._viewers.add(queue)

            if self._upstream_task is None or self._upstream_task.done():
                self._upstream_task = asyncio.create_task(self._upstream_reader_loop())

            logger.info("Viewer connected (total=%d)", len(self._viewers))
            return queue

    async def remove_viewer(self, queue: asyncio.Queue[Optional[bytes]]) -> None:
        """Unregister a web viewer; stop upstream immediately and arm 5-min sleep timer if 0 left."""
        async with self._lifecycle_lock:
            self._viewers.discard(queue)
            remaining = len(self._viewers)
            logger.info("Viewer disconnected (remaining=%d)", remaining)
            if remaining == 0:
                await self._stop_upstream()
                self._schedule_idle_sleep()

    async def _stop_upstream(self) -> None:
        if self._upstream_task is not None and not self._upstream_task.done():
            self._upstream_task.cancel()
            try:
                await self._upstream_task
            except asyncio.CancelledError:
                pass
        self._upstream_task = None
        self._frame_times.clear()
        self.state.streaming = False

    def _broadcast_frame(self, frame: bytes) -> None:
        now = time.monotonic()
        self._frame_times.append(now)
        while self._frame_times and (now - self._frame_times[0]) > 2.0:
            self._frame_times.popleft()

        for q in list(self._viewers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                pass

    async def _upstream_reader_loop(self) -> None:
        """Read MJPEG multipart frames from ESP32 port 81 and fan out to all viewers."""
        boundary = b"--espcamframe"
        session = await self._get_session()

        while not self._closed and self._viewers:
            ip = self.state.esp_ip
            if not ip:
                await asyncio.sleep(0.5)
                continue

            url = f"http://{ip}:{self._stream_port}/stream"
            headers = {"X-API-Key": self._api_key}
            buf = bytearray()

            try:
                async with session.get(
                    url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=None, connect=5.0, sock_read=10.0),
                ) as resp:
                    if resp.status == 503:
                        logger.info("ESP32 stream returned 503 (sleeping); waking...")
                        await self._control_request("POST", "/wake", timeout_sec=12.0)
                        await asyncio.sleep(0.2)
                        continue
                    if resp.status != 200:
                        self.state.last_error = f"Stream HTTP {resp.status}"
                        await asyncio.sleep(1.0)
                        continue

                    self.state.streaming = True
                    self.state.last_error = None

                    async for chunk in resp.content.iter_any():
                        if self._closed or not self._viewers:
                            break
                        buf.extend(chunk)
                        self.state.last_seen_epoch = time.time()

                        while True:
                            b_idx = buf.find(boundary)
                            if b_idx == -1:
                                # Keep trailing tail in case boundary spans chunks
                                if len(buf) > 262144:
                                    del buf[:-len(boundary)]
                                break

                            hdr_start = b_idx + len(boundary)
                            hdr_end = buf.find(b"\r\n\r\n", hdr_start)
                            if hdr_end == -1:
                                if b_idx > 0:
                                    del buf[:b_idx]
                                break

                            header_bytes = bytes(buf[hdr_start:hdr_end])
                            body_start = hdr_end + 4

                            content_length: Optional[int] = None
                            for line in header_bytes.split(b"\r\n"):
                                lower = line.lower()
                                if lower.startswith(b"content-length:"):
                                    try:
                                        content_length = int(line.split(b":", 1)[1].strip())
                                    except ValueError:
                                        content_length = None
                                    break

                            if content_length is not None and content_length > 0:
                                body_end = body_start + content_length
                                if len(buf) < body_end:
                                    if b_idx > 0:
                                        del buf[:b_idx]
                                    break
                                frame = bytes(buf[body_start:body_end])
                                del buf[:body_end]
                                if frame:
                                    self._broadcast_frame(frame)
                            else:
                                next_b = buf.find(boundary, body_start)
                                if next_b == -1:
                                    if b_idx > 0:
                                        del buf[:b_idx]
                                    break
                                frame = bytes(buf[body_start:next_b]).rstrip(b"\r\n")
                                del buf[:next_b]
                                if frame:
                                    self._broadcast_frame(frame)

            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.state.last_error = f"Akış koptu: {exc}"
                logger.warning("Upstream stream error: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                self.state.streaming = False
