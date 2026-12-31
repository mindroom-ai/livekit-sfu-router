"""In-process regional issuers and SFUs for router integration tests."""

import secrets
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import replace

import jwt
import maxminddb
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from livekit_sfu_router import Config, Region, Router, create_app
from livekit_sfu_router.router import LIST_ROOMS_PATH

US_IP = "8.8.8.8"
EU_IP = "1.1.1.1"
LIVE_ROOM = "!live:example.org"
LIVE_ALIAS = "NPdzG9eeGDe+o9v96CLLh2Uz0cw6+Hlud0qij9HRb2g"
# Derived independently from ["!live:example.org","m.call#room"].
ELEMENT_ALIAS = "S1JUEh/Jtg7/zu1C6xeW5QMaPjzXGBHoblPIxyjfCUc"
PREFLIGHT_HEADERS = {
    "Origin": "https://example.org",
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type",
}


class Peer:
    def __init__(self, name, tmp_path):
        self.name = name
        self.rooms = []
        self.calls = []
        self.jwt_status = 200
        self.jwt_health_status = 200
        self.probe_status = 200
        self.probe_hook = None
        self.jwt_hook = None
        self.secret = secrets.token_hex(32)
        self.key_file = tmp_path / f"{name}.keys"
        self.key_file.write_text(f"\n # comment\n  {name}: {self.secret}\nunused: ignored\n")
        app = web.Application()
        app.router.add_post(LIST_ROOMS_PATH, self.list_rooms)
        app.router.add_get("/healthz", self.healthz)
        app.router.add_route("*", "/{tail:.*}", self.token)
        self.server = TestServer(app)

    async def healthz(self, _request):
        return web.Response(status=self.jwt_health_status)

    async def list_rooms(self, request):
        assert await request.json() == {}
        scheme, _, token = request.headers["Authorization"].partition(" ")
        assert scheme == "Bearer"
        claims = jwt.decode(token, self.secret, algorithms=["HS256"], issuer=self.name)
        assert claims["video"] == {"roomList": True}
        assert claims["nbf"] <= time.time() < claims["exp"]
        assert claims["exp"] - claims["nbf"] == 35
        if self.probe_hook and (response := await self.probe_hook(request)) is not None:
            return response
        return web.json_response({"rooms": self.rooms}, status=self.probe_status)

    async def token(self, request):
        self.calls.append((request.method, request.raw_path, request.headers, await request.read()))
        if self.jwt_hook:
            await self.jwt_hook()
        if request.method == "OPTIONS":
            return web.Response(
                status=204,
                headers={
                    "Access-Control-Allow-Origin": request.headers["Origin"],
                    "Access-Control-Allow-Methods": request.headers[
                        "Access-Control-Request-Method"
                    ],
                    "Access-Control-Allow-Headers": request.headers[
                        "Access-Control-Request-Headers"
                    ],
                },
            )
        if self.jwt_status is None:
            request.transport.abort()
            return web.Response()
        headers = [
            ("Connection", "X-Upstream-Only, close"),
            ("X-Upstream-Only", "not end-to-end"),
            ("Set-Cookie", "one=1"),
            ("Set-Cookie", "two=2"),
        ]
        if self.jwt_status < 500:
            headers.append(("Access-Control-Allow-Origin", "*"))
        return web.Response(status=self.jwt_status, body=self.name.encode(), headers=headers)

    def region(self, lat, lon, capacity, default=False):
        url = str(self.server.make_url("/"))
        return Region(self.name, url, url, str(self.key_file), lat, lon, capacity, default)


class Lab:
    def __init__(self, eu, us):
        self.eu = eu
        self.us = us
        self.regions = (eu.region(49.4521, 11.0767, 200, True), us.region(47.6740, -122.1215, 30))

    @asynccontextmanager
    async def router(self, *, media_port=None, **options):
        regions = (
            self.regions
            if media_port is None
            else (
                self.regions[0],
                replace(self.regions[1], media_tcp_host="127.0.0.1", media_tcp_port=media_port),
            )
        )
        config = replace(
            Config(regions, geoip_db_path="fixture.mmdb", status_listen_port=0), **options
        )
        router = Router(config)
        async with TestClient(TestServer(create_app(router))) as client:
            yield client, router


@pytest_asyncio.fixture
async def lab(tmp_path, monkeypatch):
    geoip = {
        US_IP: {"location": {"latitude": 47.6, "longitude": -122.3}},
        EU_IP: {"location": {"latitude": 48.9, "longitude": 2.3}},
    }
    monkeypatch.setattr(maxminddb, "open_database", lambda _: nullcontext(geoip))
    peers = [Peer(name, tmp_path) for name in ("eu", "us")]
    async with AsyncExitStack() as stack:
        for peer in peers:
            await stack.enter_async_context(peer.server)
        yield Lab(*peers)


async def join(client, room=LIVE_ROOM, ip=US_IP, *, path="/sfu/get", slot="m.call#ROOM"):
    payload = {"room": room} if path == "/sfu/get" else {"room_id": room, "slot_id": slot}
    return await client.post(path, json=payload, headers={"X-Real-Ip": ip})


async def status(client, router):
    async with client.session.get(f"http://127.0.0.1:{router.status_port}/status") as response:
        assert response.status == 200
        return await response.json()
