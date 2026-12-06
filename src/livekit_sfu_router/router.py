"""Route MatrixRTC token requests to independent regional LiveKit SFUs."""

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from ipaddress import ip_address
from math import cos, radians, sin
from pathlib import Path

import aiohttp
import jwt
import maxminddb
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from .config import Config, Region

LOG = logging.getLogger("livekit-sfu-router")
LIST_ROOMS_PATH = "/twirp/livekit.RoomService/ListRooms"
MAX_BODY_BYTES = 64 * 1024
DEFAULT_MAX_LIST_ROOMS_BYTES = 1024 * 1024
DEFAULT_MAX_PINS = 10_000
ERROR_CORS_HEADERS = {"Access-Control-Allow-Origin": "*", "Vary": "Origin"}
REQUEST_HEADERS = ("Content-Type", "Authorization", "Origin", "Accept", "User-Agent")
PREFLIGHT_HEADERS = ("Access-Control-Request-Method", "Access-Control-Request-Headers")
HOP_BY_HOP = frozenset(
    [
        "connection",
        "content-length",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    ]
)


@dataclass
class RegionState:
    config: Region
    livekit_ok: bool = False
    jwt_ok: bool = False
    media_ok: bool = False
    active_rooms: dict[str, int] = field(default_factory=dict)
    participants: int = 0
    consecutive_failures: int = 0
    media_consecutive_failures: int = 0
    last_probe_ok_ts: float | None = None
    last_error: str | None = None

    @property
    def can_serve_rooms(self) -> bool:
        return self.livekit_ok and self.jwt_ok

    @property
    def ready(self) -> bool:
        return self.can_serve_rooms and self.media_ok

    def health(self) -> dict[str, bool]:
        return dict(
            livekit_ok=self.livekit_ok, jwt_ok=self.jwt_ok, media_ok=self.media_ok, ready=self.ready
        )


class ProbeError(Exception):
    pass


def _ensure_error_cors(response: web.Response) -> web.Response:
    if 500 <= response.status < 600 and "Access-Control-Allow-Origin" not in response.headers:
        for name, value in ERROR_CORS_HEADERS.items():
            response.headers.setdefault(name, value)
    return response


async def read_body(request: web.Request) -> bytes:
    size = request.content_length or 0
    if size > MAX_BODY_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_BODY_BYTES, actual_size=size, headers=ERROR_CORS_HEADERS
        )
    body = bytearray()
    async for chunk in request.content.iter_chunked(MAX_BODY_BYTES):
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=MAX_BODY_BYTES, actual_size=len(body), headers=ERROR_CORS_HEADERS
            )
    return bytes(body)


def list_rooms_token(key_file: str | Path) -> str:
    with Path(key_file).open(encoding="utf-8") as keys:
        for raw in keys:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, _, secret = (part.strip() for part in line.partition(":"))
            if key and secret:
                now = int(time.time())
                claims = {"iss": key, "nbf": now - 5, "exp": now + 30, "video": {"roomList": True}}
                return jwt.encode(claims, secret, algorithm="HS256")
            break
    raise ProbeError("Invalid LiveKit key file")


def room_alias(path: str, raw_body: bytes) -> str | None:
    try:
        body = json.loads(raw_body)
        if not isinstance(body, dict):
            return None
        room_id, slot_id = (
            (body.get("room"), "m.call#ROOM")
            if path == "/sfu/get"
            else (body.get("room_id"), body.get("slot_id"))
        )
        if isinstance(room_id, str) and room_id and isinstance(slot_id, str) and slot_id:
            # MSC4195 hash derivation, as used by lk-jwt-service v0.9.0.
            payload = json.dumps(
                [room_id, slot_id], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            digest = hashlib.sha256(payload).digest()
            return base64.b64encode(digest).decode("ascii").rstrip("=")
    except (ValueError, RecursionError):
        pass
    return None


def haversine(lat: float, lon: float, region: Region) -> float:
    # Ranking only: the haversine term is monotonic in great-circle distance.
    return sin(radians(region.lat - lat) / 2) ** 2 + (
        cos(radians(lat)) * cos(radians(region.lat)) * sin(radians(region.lon - lon) / 2) ** 2
    )


class Router:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.regions = {
            r.name: RegionState(r, media_ok=r.media_tcp_host is None) for r in config.regions
        }
        self.default = next(r for r in self.regions.values() if r.config.default)
        self.pins: OrderedDict[str, tuple[RegionState, float]] = OrderedDict()
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self.status_port = config.status_listen_port

    async def lifecycle(self, _app: web.Application) -> AsyncIterator[None]:
        cfg = self.config
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=cfg.upstream_timeout),
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as self.session:
            geoip = (
                maxminddb.open_database(cfg.geoip_db_path) if cfg.geoip_db_path else nullcontext()
            )
            with geoip as self.geoip:
                await self.probe_all()
                probe_task = asyncio.create_task(self.probe_periodically())
                status_app = web.Application()
                status_app.router.add_get("/status", self.status)
                status_runner = web.AppRunner(status_app, access_log=None)
                try:
                    await status_runner.setup()
                    await web.TCPSite(
                        status_runner, cfg.status_listen_host, cfg.status_listen_port
                    ).start()
                    self.status_port = status_runner.addresses[0][1]
                    yield
                finally:
                    probe_task.cancel()
                    try:
                        with suppress(asyncio.CancelledError):
                            await probe_task
                    finally:
                        await status_runner.cleanup()

    async def check_livekit(self, region: Region) -> dict[str, int]:
        token = list_rooms_token(region.key_file)
        async with self.session.post(
            region.livekit_http_url.rstrip("/") + LIST_ROOMS_PATH,
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
            json={},
            allow_redirects=False,
            auto_decompress=False,
            timeout=aiohttp.ClientTimeout(total=None),
        ) as response:
            if response.status != 200:
                raise ProbeError(f"ListRooms HTTP {response.status}")
            limit = DEFAULT_MAX_LIST_ROOMS_BYTES
            raw = bytearray()
            # read(n) can return a short chunk even before EOF.
            while chunk := await response.content.read(limit + 1 - len(raw)):
                raw.extend(chunk)
                if len(raw) > limit:
                    LOG.warning("ListRooms response too large from %s", region.name)
                    raise ProbeError("ListRooms response too large")
        data = json.loads(raw)
        rooms = data.get("rooms", []) if isinstance(data, dict) else None
        if not isinstance(rooms, list):
            raise ProbeError("Invalid ListRooms response")
        active = {}
        for room in rooms:
            if not isinstance(room, dict):
                raise ProbeError("Invalid ListRooms response")
            name = room.get("name")
            count = room.get("num_participants", room.get("numParticipants", 0))
            if not isinstance(name, str) or type(count) is not int or count < 0:
                raise ProbeError("Invalid ListRooms response")
            active[name] = count
        return active

    async def check_jwt(self, region: Region) -> None:
        async with self.session.get(
            region.jwt_url.rstrip("/") + "/healthz",
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=None),
        ) as response:
            if not 200 <= response.status < 300:
                raise ProbeError(f"JWT healthz HTTP {response.status}")

    async def check_media(self, region: Region) -> None:
        if region.media_tcp_host:
            _, writer = await asyncio.open_connection(region.media_tcp_host, region.media_tcp_port)
            writer.close()
            await writer.wait_closed()

    async def run_probe[T](
        self, check: Callable[[Region], Awaitable[T]], region: Region, label: str
    ) -> tuple[T | None, str | None]:
        try:
            async with asyncio.timeout(self.config.probe_timeout):
                return await check(region), None
        except ProbeError as exc:
            return None, str(exc)
        except (
            aiohttp.ClientError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            RecursionError,
        ) as exc:
            # Do not expose upstream URLs, bodies, room names or connection addresses.
            return None, f"{label}: {type(exc).__name__}"

    async def probe(self, state: RegionState) -> None:
        region = state.config
        (active, livekit_error), (_, jwt_error), (_, media_error) = await asyncio.gather(
            self.run_probe(self.check_livekit, region, "ListRooms"),
            self.run_probe(self.check_jwt, region, "JWT healthz"),
            self.run_probe(self.check_media, region, "Media TCP"),
        )
        if active is None:
            state.consecutive_failures += 1
            if state.consecutive_failures >= self.config.fail_threshold:
                state.livekit_ok = False
        else:
            state.active_rooms = active
            state.participants = sum(active.values())
            state.livekit_ok = True
            state.consecutive_failures = 0
            state.last_probe_ok_ts = time.time()

        state.jwt_ok = jwt_error is None
        if media_error is not None:
            state.media_consecutive_failures += 1
            if state.media_consecutive_failures >= self.config.fail_threshold:
                state.media_ok = False
        else:
            state.media_ok = True
            state.media_consecutive_failures = 0
        errors = (livekit_error, jwt_error, media_error)
        state.last_error = "; ".join(error for error in errors if error) or None

    async def probe_all(self) -> None:
        await asyncio.gather(*(self.probe(region) for region in self.regions.values()))
        self.prune_pins()

    async def probe_periodically(self) -> None:
        while True:
            await asyncio.sleep(self.config.probe_interval)
            await self.probe_all()

    def prune_pins(self) -> None:
        now = time.monotonic()
        self.pins = OrderedDict(
            (alias, (region, deadline))
            for alias, (region, deadline) in self.pins.items()
            if deadline > now and region.ready and self.active_owner(alias) is None
        )

    def _pin_room(self, alias: str, region: RegionState) -> None:
        ttl = self.config.room_cache_ttl
        if not ttl:
            return
        now = time.monotonic()
        # All pins have the same TTL and aren't refreshed, so oldest expires first.
        while self.pins and next(iter(self.pins.values()))[1] <= now:
            self.pins.popitem(last=False)
        if len(self.pins) >= DEFAULT_MAX_PINS:
            self.pins.popitem(last=False)
        self.pins[alias] = (region, now + ttl)

    @asynccontextmanager
    async def _room_lock(self, alias: str) -> AsyncIterator[None]:
        entry = self._locks.get(alias)
        lock, users = entry if entry is not None else (asyncio.Lock(), 0)
        self._locks[alias] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self._locks[alias]
            if users == 1:
                del self._locks[alias]
            else:
                self._locks[alias] = (lock, users - 1)

    def coordinates(self, request: web.Request) -> tuple[float, float] | None:
        if self.geoip is None:
            return None
        raw_ip = request.headers.get("X-Real-Ip", request.remote or "").strip()
        try:
            address = ip_address(raw_ip)
            if not address.is_global or address.is_multicast:
                return None
            record = self.geoip.get(str(address)) or {}
        except ValueError:
            return None
        location = record.get("location") if isinstance(record, dict) else None
        if not isinstance(location, dict):
            return None
        lat, lon = location.get("latitude"), location.get("longitude")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            return lat, lon
        return None

    def active_owner(self, alias: str) -> RegionState | None:
        # Signaling shares ListRooms' HTTPS endpoint. Stale inventory must not trap rooms.
        # Remote participant counts must never override a call active on the default SFU.
        if self.default.livekit_ok and self.default.active_rooms.get(alias, 0) > 0:
            return self.default
        # A media outage keeps occupied calls sticky, but not empty rooms.
        owners = (
            r
            for r in self.regions.values()
            if r.livekit_ok
            and alias in r.active_rooms
            and (r.media_ok or r.active_rooms[alias] > 0)
        )
        return max(owners, key=lambda r: (r.active_rooms[alias], r.config.default), default=None)

    def select_new_room(self, request: web.Request) -> RegionState | None:
        ready = [r for r in self.regions.values() if r.ready]
        eligible = [r for r in ready if r.participants < r.config.max_participants]
        if eligible and (coords := self.coordinates(request)) is not None:
            return min(eligible, key=lambda r: (haversine(*coords, r.config), not r.config.default))
        choices = eligible or ready
        return self.default if self.default in choices else next(iter(choices), None)

    def fallback_issuer(self) -> RegionState:
        if self.default.jwt_ok:
            return self.default
        return next((r for r in self.regions.values() if r.jwt_ok), self.default)

    async def forward(self, region: RegionState, request: web.Request, body: bytes) -> web.Response:
        names = REQUEST_HEADERS + (PREFLIGHT_HEADERS if request.method == "OPTIONS" else ())
        headers = {name: request.headers[name] for name in names if name in request.headers}
        url = URL(region.config.jwt_url.rstrip("/") + request.rel_url.raw_path_qs, encoded=True)
        try:
            async with self.session.request(
                request.method,
                url,
                data=body or None,
                headers=headers,
                allow_redirects=False,
                auto_decompress=False,
                skip_auto_headers=("Accept", "Accept-Encoding", "Content-Type", "User-Agent"),
            ) as upstream:
                excluded = HOP_BY_HOP | {
                    field.strip().lower()
                    for value in upstream.headers.getall("Connection", [])
                    for field in value.split(",")
                }
                response_headers = CIMultiDict(
                    (name, value)
                    for name, value in upstream.headers.items()
                    if name.lower() not in excluded
                )
                response = web.Response(
                    status=upstream.status, body=await upstream.read(), headers=response_headers
                )
                return _ensure_error_cors(response)
        except TimeoutError:
            return web.Response(status=504, headers=ERROR_CORS_HEADERS)
        except aiohttp.ClientError:
            return web.Response(status=502, headers=ERROR_CORS_HEADERS)

    async def token(self, request: web.Request) -> web.Response:
        body = await read_body(request)
        alias = room_alias(request.path, body)
        if alias is None:
            return await self.forward(self.fallback_issuer(), request, body)
        if (owner := self.active_owner(alias)) is None:
            async with self._room_lock(alias):
                if (owner := self.active_owner(alias)) is None:
                    return await self.place_room(alias, request, body)
        # Inventory owns the room even when its issuer cannot mint tokens.
        if not owner.jwt_ok:
            raise web.HTTPServiceUnavailable(headers=ERROR_CORS_HEADERS)
        response = await self.forward(owner, request, body)
        if 500 <= response.status < 600:
            response.set_status(503)
        return response

    async def place_room(self, alias: str, request: web.Request, body: bytes) -> web.Response:
        pin = self.pins.get(alias)
        region: RegionState | None
        if pin is not None and pin[1] > time.monotonic() and pin[0].ready:
            region, pinned = pin[0], True
        else:
            self.pins.pop(alias, None)
            region, pinned = self.select_new_room(request), False
            if region is None:
                raise web.HTTPServiceUnavailable(headers=ERROR_CORS_HEADERS)

        response = await self.forward(region, request, body)
        if 500 <= response.status < 600:
            if pinned:
                response.set_status(503)
                return response
            if (
                region is not self.default
                and self.default.ready
                and self.active_owner(alias) is None
            ):
                LOG.warning(
                    "JWT upstream %s failed (%d); retrying default",
                    region.config.name,
                    response.status,
                )
                region = self.default
                response = await self.forward(region, request, body)
        # Bridge initial creation until ListRooms sees it, without renewing the pin on joins.
        if (
            not pinned
            and 200 <= response.status < 300
            and region.ready
            and self.active_owner(alias) is None
        ):
            self._pin_room(alias, region)
        return response

    async def fallback(self, request: web.Request) -> web.Response:
        # /delegate_delayed_leave and /sfu_webhook are intentionally not proxied.
        if request.method != "OPTIONS" or request.path == "/status":
            raise web.HTTPNotFound()
        body = await read_body(request)
        return await self.forward(self.fallback_issuer(), request, body)

    async def status(self, _request: web.Request) -> web.Response:
        self.prune_pins()
        regions = {
            name: {
                **r.health(),
                "default": r.config.default,
                "participants": r.participants,
                "max_participants": r.config.max_participants,
                "active_room_count": len(r.active_rooms),
                "consecutive_failures": r.consecutive_failures,
                "media_consecutive_failures": r.media_consecutive_failures,
                "last_probe_ok_ts": r.last_probe_ok_ts,
                "last_error": r.last_error,
            }
            for name, r in self.regions.items()
        }
        return web.json_response({"regions": regions, "pinned_room_count": len(self.pins)})

    async def healthz(self, _request: web.Request) -> web.Response:
        ready = any(r.ready for r in self.regions.values())
        health = {
            "status": "ok" if ready else "unavailable",
            "regions": {name: r.health() for name, r in self.regions.items()},
        }
        if ready:
            return web.json_response(health)
        return web.json_response(health, status=503, headers=ERROR_CORS_HEADERS)


def create_app(router: Router) -> web.Application:
    app = web.Application()
    app.cleanup_ctx.append(router.lifecycle)
    app.router.add_post("/sfu/get", router.token)
    app.router.add_post("/get_token", router.token)
    app.router.add_get("/healthz", router.healthz)
    app.router.add_route("*", "/{tail:.*}", router.fallback)
    return app


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="JSON config path (default: CONFIG_FILE)")
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)
    path = args.config if args.config is not None else os.environ.get("CONFIG_FILE")
    try:
        logging.basicConfig(level=args.log_level.upper())
        config = Config.from_file(path) if path is not None else Config.from_environment()
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    app = create_app(Router(config))
    web.run_app(app, host=config.listen_host, port=config.listen_port, access_log=None)
