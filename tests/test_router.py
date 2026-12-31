import asyncio
import gzip
import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import web
from yarl import URL

from livekit_sfu_router import Config, Router, room_alias
from livekit_sfu_router.router import MAX_BODY_BYTES

from .router_lab import (
    ELEMENT_ALIAS,
    EU_IP,
    LIVE_ALIAS,
    LIVE_ROOM,
    PREFLIGHT_HEADERS,
    US_IP,
    join,
    status,
)
from .router_lab import lab as lab

ROOM_ALIAS_VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "room_aliases.json").read_text(encoding="utf-8")
)
UNCOMMON = ROOM_ALIAS_VECTORS["uncommon"]
UNCOMMON_BODY = json.dumps(UNCOMMON["request"], ensure_ascii=False, indent=2).encode()


async def join_uncommon(client, ip=EU_IP):
    return await client.post(
        "/get_token",
        data=UNCOMMON_BODY,
        headers={"Content-Type": "application/json", "X-Real-Ip": ip},
    )


@pytest.mark.parametrize(
    ("path", "payload", "alias"),
    [
        (
            "/sfu/get",
            {
                "room": ROOM_ALIAS_VECTORS["legacy"]["request"]["room_id"],
                "room_id": "ignored",
                "slot_id": "ignored",
            },
            ROOM_ALIAS_VECTORS["legacy"]["alias"],
        ),
        # MSC4195 upstream test vector.
        (
            "/get_token",
            ROOM_ALIAS_VECTORS["ordinary"]["request"],
            ROOM_ALIAS_VECTORS["ordinary"]["alias"],
        ),
        ("/get_token", UNCOMMON["request"], UNCOMMON["alias"]),
        ("/get_token", {"room": LIVE_ROOM, "slot_id": "m.call#ROOM"}, None),
        ("/get_token", {"room_id": LIVE_ROOM}, None),
    ],
)
def test_room_alias_matches_upstream(path, payload, alias):
    assert room_alias(path, json.dumps(payload).encode()) == alias


def test_room_alias_element_v011():
    legacy = json.dumps({"room": LIVE_ROOM, "slot_id": "ignored"}).encode()
    mixed = json.dumps({"room_id": LIVE_ROOM, "slot_id": "m.call#Room"}).encode()
    assert room_alias("/sfu/get", legacy, room_alias_format="element-v0.11") == ELEMENT_ALIAS
    assert room_alias("/get_token", mixed, room_alias_format="element-v0.11") == room_alias(
        "/get_token", mixed
    )
    with pytest.raises(ValueError, match="room_alias_format"):
        room_alias("/sfu/get", b"{}", room_alias_format="element-v0.11.0")


async def test_geoip_uses_trusted_ip_and_defaults_for_unknown(lab):
    async with lab.router() as (client, _):
        for index, (address, forged, expected) in enumerate(
            [
                (f" {US_IP} ", EU_IP, "us"),
                (EU_IP, US_IP, "eu"),
                ("192.168.1.20", US_IP, "eu"),
                ("9.9.9.9", US_IP, "eu"),
                ("not-an-ip", US_IP, "eu"),
                (None, US_IP, "eu"),
            ]
        ):
            headers = {"X-Forwarded-For": forged}
            if address is not None:
                headers["X-Real-Ip"] = address
            response = await client.post(
                "/sfu/get", json={"room": f"!room{index}:example.org"}, headers=headers
            )
            assert await response.text() == expected


async def test_active_rooms_survive_restart_and_resolve_duplicates(lab):
    async with lab.router() as (client, router):
        assert await (await join(client)).text() == "us"
        assert (await status(client, router))["pinned_room_count"] == 1
    lab.us.rooms = [
        {"name": LIVE_ALIAS, "num_participants": 1},
        {"name": "other", "numParticipants": 3},
    ]
    async with lab.router() as (client, router):
        snapshot = await status(client, router)
        assert snapshot["pinned_room_count"] == 0
        assert snapshot["regions"]["us"]["active_room_count"] == 2
        assert snapshot["regions"]["us"]["participants"] == 4
        assert await (await join(client, ip=EU_IP, path="/get_token")).text() == "us"
        assert (await status(client, router))["pinned_room_count"] == 0
        lab.eu.rooms = [{"name": LIVE_ALIAS, "numParticipants": 1}]
        lab.us.rooms[0]["num_participants"] = 9999
        await router.probe_all()
        assert await (await join(client)).text() == "eu"
        lab.eu.rooms[0]["numParticipants"] = 0
        await router.probe_all()
        assert await (await join(client, ip=EU_IP)).text() == "us"
        lower = await join(client, ip=EU_IP, path="/get_token", slot="m.call#room")
        assert await lower.text() == "eu"


async def test_element_v011_inventory_survives_pin_release_and_restart(lab):
    async with lab.router(room_alias_format="element-v0.11", probe_interval=60) as (client, router):
        assert await (await join(client)).text() == "us"
        assert len(router.pins) == 1
        lab.us.rooms = [{"name": ELEMENT_ALIAS, "numParticipants": 1}]
        # An occupied default would win if the two spellings were alternate aliases.
        lab.eu.rooms = [{"name": LIVE_ALIAS, "numParticipants": 1}]
        await router.probe_all()
        assert not router.pins
        assert await (await join(client, ip=EU_IP)).text() == "us"

    async with lab.router(room_alias_format="element-v0.11") as (client, router):
        assert await (await join(client, ip=EU_IP)).text() == "us"
        lower = await join(client, ip=EU_IP, path="/get_token", slot="m.call#room")
        assert await lower.text() == "us"
        raw = b'{ "slot_id": "m.call#ROOM", "room_id": "!live:example.org" }\n'
        response = await client.post(
            "/get_token", data=raw, headers={"Content-Type": "application/json", "X-Real-Ip": EU_IP}
        )
        assert await response.text() == "us"
        assert lab.us.calls[-1][3] == raw
        assert not router.pins


@pytest.mark.parametrize(("occupied", "empty"), [("alias", "go_alias"), ("go_alias", "alias")])
async def test_uncommon_slot_routes_to_occupied_owner(lab, occupied, empty):
    # Use the Rust v0.9.0 and Go 36396965d199 vectors, not room_alias().
    lab.eu.rooms = [{"name": UNCOMMON[empty], "numParticipants": 0}]
    lab.us.rooms = [*lab.eu.rooms, {"name": UNCOMMON[occupied], "numParticipants": 2}]
    async with lab.router() as (client, router):
        response = await join_uncommon(client)
        assert response.status == 200
        assert await response.text() == "us"
        assert [call[3] for call in lab.us.calls] == [UNCOMMON_BODY]

        lab.us.jwt_health_status = 503
        await router.probe_all()
        assert (await join_uncommon(client)).status == 503
        assert not lab.eu.calls
        assert len(lab.us.calls) == 1


async def test_element_v011_uses_only_native_inventory_alias(lab):
    lab.eu.rooms = [{"name": UNCOMMON["alias"], "numParticipants": 0}]
    lab.us.rooms = [{"name": UNCOMMON["go_alias"], "numParticipants": 2}]
    async with lab.router(room_alias_format="element-v0.11") as (client, router):
        assert await (await join_uncommon(client, US_IP)).text() == "eu"
        assert not router.pins


async def test_uncommon_slot_go_inventory_retires_pin(lab):
    async with lab.router(probe_interval=60) as (client, router):
        assert await (await join_uncommon(client, US_IP)).text() == "us"
        assert await (await join_uncommon(client)).text() == "us"
        assert len(router.pins) == 1

        lab.us.rooms = [{"name": UNCOMMON["go_alias"], "numParticipants": 0}]
        await router.probe_all()
        assert not router.pins
        assert await (await join_uncommon(client)).text() == "us"
        lab.us.rooms.clear()
        await router.probe_all()
        assert await (await join_uncommon(client)).text() == "eu"


@pytest.mark.parametrize("upstream_status", [200, 500])
async def test_uncommon_slot_rechecks_inventory_after_forward(lab, upstream_status):
    async with lab.router(probe_interval=60) as (client, router):

        async def observe():
            lab.us.rooms = [{"name": UNCOMMON["go_alias"], "numParticipants": 2}]
            await router.probe_all()

        lab.us.jwt_hook = observe
        lab.us.jwt_status = upstream_status
        assert (await join_uncommon(client, US_IP)).status == upstream_status
        assert not lab.eu.calls
        assert not router.pins


def test_active_owner_ranks_multiple_non_default_regions(lab):
    eu, us = lab.regions
    router = Router(Config((eu, us, replace(us, name="ca"))))
    for state, count in zip(router.regions.values(), (0, 3, 5), strict=True):
        state.livekit_ok = True
        state.active_rooms[LIVE_ALIAS] = count
    assert router.active_owner(LIVE_ALIAS) is router.regions["ca"]
    router.regions["ca"].active_rooms[LIVE_ALIAS] = 3
    assert router.active_owner(LIVE_ALIAS) is router.regions["us"]
    router.default.active_rooms[LIVE_ALIAS] = 1
    router.default.livekit_ok = False
    assert router.active_owner(LIVE_ALIAS) is router.regions["us"]


@pytest.mark.parametrize(
    ("options", "slot", "alias"),
    [
        ({}, "m.call#ROOM", LIVE_ALIAS),
        ({"room_alias_format": "element-v0.11"}, "m.call#room", ELEMENT_ALIAS),
    ],
)
async def test_concurrent_cross_endpoint_joins_share_first_placement(lab, options, slot, alias):
    first_arrived, second_reached_eu, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_first():
        first_arrived.set()
        await release.wait()

    lab.us.jwt_hook = hold_first

    async def mark_eu():
        second_reached_eu.set()

    lab.eu.jwt_hook = mark_eu
    async with lab.router(**options) as (client, router):
        first = asyncio.create_task(join(client))
        second = None
        try:
            await asyncio.wait_for(first_arrived.wait(), 2)
            second = asyncio.create_task(join(client, ip=EU_IP, path="/get_token", slot=slot))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(second_reached_eu.wait(), 0.1)
        finally:
            release.set()
            responses = await asyncio.gather(first, *([second] if second else []))
        assert [await response.text() for response in responses] == ["us", "us"]
        assert not lab.eu.calls
        assert list(router.pins) == [alias]
        assert len(router._locks) == 0


async def test_observed_room_joins_overlap_upstream(lab):
    lab.us.rooms = [{"name": LIVE_ALIAS, "numParticipants": 2}]
    both_arrived, release = asyncio.Event(), asyncio.Event()

    async def hold_joins():
        if len(lab.us.calls) == 2:
            both_arrived.set()
        await release.wait()

    lab.us.jwt_hook = hold_joins
    async with lab.router() as (client, _):
        requests = [
            asyncio.create_task(join(client, ip=EU_IP, path=path))
            for path in ("/sfu/get", "/get_token")
        ]
        try:
            await asyncio.wait_for(both_arrived.wait(), 2)
        finally:
            release.set()
            responses = await asyncio.gather(*requests)
        assert [await response.text() for response in responses] == ["us", "us"]


async def test_capacity_limits_new_rooms_but_not_live_or_cached_rooms(lab):
    async with lab.router() as (client, router):
        assert await (await join(client, "!cached:example.org")).text() == "us"
        lab.us.rooms = [{"name": LIVE_ALIAS, "num_participants": 30}]
        await router.probe_all()
        assert await (await join(client, "!new:example.org")).text() == "eu"
        assert await (await join(client, ip=EU_IP)).text() == "us"
        assert await (await join(client, "!cached:example.org", ip=EU_IP)).text() == "us"


async def test_expired_pin_allows_new_placement(lab):
    async with lab.router(room_cache_ttl=0.02) as (client, router):
        assert await (await join(client)).text() == "us"
        await asyncio.sleep(0.03)
        assert (await status(client, router))["pinned_room_count"] == 0
        assert await (await join(client, ip=EU_IP)).text() == "eu"


async def test_pin_cache_prunes_expired_and_evicts_oldest_at_capacity(lab, monkeypatch):
    monkeypatch.setattr("livekit_sfu_router.router.MAX_PINS", 2)
    async with lab.router(probe_interval=60) as (client, router):
        assert await (await join(client)).text() == "us"
        router.pins[LIVE_ALIAS] = (router.pins[LIVE_ALIAS][0], 0)
        aliases = []
        for index in range(3):
            room = f"!new{index}:example.org"
            assert await (await join(client, room)).text() == "us"
            aliases.append(room_alias("/sfu/get", json.dumps({"room": room}).encode()))
            assert list(router.pins) == aliases[-2:]


async def test_observation_retires_pin_even_before_participants_join(lab):
    async with lab.router() as (client, router):
        assert await (await join(client)).text() == "us"
        assert (await status(client, router))["pinned_room_count"] == 1
        lab.us.rooms = [{"name": LIVE_ALIAS, "numParticipants": 0}]
        await router.probe_all()
        assert await (await join(client, ip=EU_IP)).text() == "us"
        assert (await status(client, router))["pinned_room_count"] == 0
        lab.us.rooms.clear()
        await router.probe_all()
        assert await (await join(client, ip=EU_IP)).text() == "eu"


async def test_media_tcp_gate_and_background_recovery(lab):
    media_closed_by_router = asyncio.Event()

    async def media_peer(reader, writer):
        try:
            if await reader.read() == b"":
                media_closed_by_router.set()
        finally:
            writer.close()
            await writer.wait_closed()

    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))  # Reserved, but not listening.
        async with lab.router(media_port=port.getsockname()[1], probe_interval=0.03) as (
            client,
            router,
        ):
            us = (await status(client, router))["regions"]["us"]
            assert us["livekit_ok"] and us["jwt_ok"] and not us["media_ok"] and not us["ready"]
            assert us["last_error"].startswith("Media TCP:")
            assert await (await join(client, "!before:example.org")).text() == "eu"
            server = await asyncio.start_server(media_peer, sock=port)
            async with server, asyncio.timeout(2):
                await media_closed_by_router.wait()
                # Poll the real status endpoint rather than instrumenting probe state.
                while not (await status(client, router))["regions"]["us"]["ready"]:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
                us = (await status(client, router))["regions"]["us"]
                assert us["media_ok"] and us["media_consecutive_failures"] == 0
                assert us["last_error"] is None
                assert await (await join(client, "!after:example.org")).text() == "us"


@pytest.mark.parametrize(("participants", "expected"), [(0, "eu"), (2, "us")])
async def test_only_occupied_rooms_stay_on_region_after_media_failure(lab, participants, expected):
    async with (
        await asyncio.start_server(lambda _, writer: writer.close(), "127.0.0.1", 0) as media,
        lab.router(media_port=media.sockets[0].getsockname()[1], probe_interval=60) as (
            client,
            router,
        ),
    ):
        assert await (await join(client, "!before:example.org")).text() == "us"
        media.close()
        await media.wait_closed()
        await router.probe_all()
        assert await (await join(client, "!first-miss:example.org")).text() == "us"

        # Discover the room while TCP is down, not from a previous inventory.
        lab.us.rooms = [{"name": LIVE_ALIAS, "numParticipants": participants}]
        await router.probe_all()
        assert await (await join(client, ip=EU_IP)).text() == expected
        assert await (await join(client, "!before:example.org")).text() == "eu"
        us = (await status(client, router))["regions"]["us"]
        assert us["livekit_ok"] and us["jwt_ok"] and not us["media_ok"] and not us["ready"]
        assert us["participants"] == participants

        lab.eu.jwt_health_status = 503
        await router.probe_all()
        assert (await client.get("/healthz")).status == 503
        assert (await join(client)).status == (200 if participants else 503)


async def test_initial_probes_run_in_parallel_and_time_out(lab):
    eu_arrived, us_arrived, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_probe(arrived):
        arrived.set()
        await release.wait()

    lab.eu.probe_hook = lambda _: hold_probe(eu_arrived)
    lab.us.probe_hook = lambda _: hold_probe(us_arrived)

    async def boot_and_check():
        async with lab.router(probe_timeout=0.3, geoip_db_path="") as (client, router):
            snapshot = (await status(client, router))["regions"]
            assert not any(r["livekit_ok"] for r in snapshot.values())
            assert all(
                r["jwt_ok"] and r["media_ok"] and r["last_error"] == "ListRooms: TimeoutError"
                for r in snapshot.values()
            )
        assert router.session.closed
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", router.status_port)

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        startup = tasks.create_task(boot_and_check())
        try:
            await asyncio.wait_for(asyncio.gather(eu_arrived.wait(), us_arrived.wait()), 0.25)
            await startup
        finally:
            release.set()


async def test_probe_failure_threshold_ignores_unhealthy_pins(lab):
    lab.eu.probe_status = lab.us.probe_status = 503
    async with lab.router() as (client, router):
        response = await client.get("/healthz")
        assert response.status == 503 and (await response.json())["status"] == "unavailable"
        lab.us.probe_status = 200
        await router.probe_all()
        assert (await client.get("/healthz")).status == 200
        assert await (await join(client)).text() == "us"
        lab.eu.probe_status = 200
        lab.us.probe_status = 503
        await router.probe_all()
        assert (await status(client, router))["regions"]["us"]["livekit_ok"]
        await router.probe_all()
        us = (await status(client, router))["regions"]["us"]
        assert not us["livekit_ok"] and us["consecutive_failures"] == 2
        assert us["last_error"] == "ListRooms HTTP 503"
        assert await (await join(client)).text() == "eu"


@pytest.mark.parametrize("content_type", ["application/json", "application/vnd.livekit+json"])
async def test_non_json_list_rooms_probe_preserves_inventory(lab, content_type):
    async def live_inventory(_):
        return web.json_response(
            {"rooms": [{"name": LIVE_ALIAS, "numParticipants": 1}]}, content_type=content_type
        )

    async def wrong_type(_):
        return web.Response(text="{}")

    lab.us.probe_hook = live_inventory
    async with lab.router(probe_interval=60) as (client, router):
        us = router.regions["us"]
        assert us.active_rooms == {LIVE_ALIAS: 1}
        lab.us.probe_hook = wrong_type
        await router.probe_all()
        assert us.livekit_ok and us.consecutive_failures == 1
        assert us.last_error == "Invalid ListRooms content type"
        assert us.active_rooms == {LIVE_ALIAS: 1}
        assert await (await join(client, ip=EU_IP)).text() == "us"


@pytest.mark.parametrize("mode", ["at-limit", "oversized", "gzip"])
async def test_list_rooms_requires_bounded_uncompressed_body(lab, monkeypatch, caplog, mode):
    body = json.dumps({"rooms": [{"name": LIVE_ALIAS, "numParticipants": 1}]}).encode().ljust(128)
    monkeypatch.setattr("livekit_sfu_router.router.MAX_LIST_ROOMS_BYTES", len(body))
    encodings = []

    async def probe(request):
        encodings.append(request.headers.get("Accept-Encoding"))
        if mode == "gzip":
            return web.Response(
                body=gzip.compress(body),
                headers={"Content-Encoding": "gzip"},
                content_type="application/json",
            )
        response = web.StreamResponse(headers={"Content-Type": "application/json"})
        await response.prepare(request)
        await response.write(body)
        if mode == "oversized":
            await asyncio.sleep(0)
            await response.write(b" ")
        return response

    lab.us.probe_hook = probe
    async with lab.router() as (client, router):
        accepted = mode == "at-limit"
        assert await (await join(client)).text() == ("us" if accepted else "eu")
        us = router.regions["us"]
        assert us.livekit_ok == accepted
        assert us.active_rooms == ({LIVE_ALIAS: 1} if accepted else {})
        if mode == "oversized":
            assert us.last_error == "ListRooms response too large"
            assert "ListRooms response too large from us" in caplog.text
        assert encodings == ["identity"]


@pytest.mark.parametrize("failure", [500, None, "timeout"])
async def test_new_room_falls_back_and_pins_to_eu(lab, failure):
    released = asyncio.Event()
    async with lab.router(upstream_timeout=0.15) as (client, router):
        if failure == "timeout":
            lab.us.jwt_hook = released.wait
        else:
            lab.us.jwt_status = failure
        try:
            assert await (await join(client)).text() == "eu"
            assert await (await join(client)).text() == "eu"
        finally:
            released.set()
        assert len(lab.us.calls) == 1
        assert len(lab.eu.calls) == 2
        assert (await status(client, router))["pinned_room_count"] == 1


@pytest.mark.parametrize("failure", [500, None, "timeout"])
async def test_pinned_room_does_not_fail_over_on_token_failure(lab, failure):
    released = asyncio.Event()
    async with lab.router(upstream_timeout=0.15, probe_interval=60) as (client, router):
        assert await (await join(client)).text() == "us"
        pin = router.pins[LIVE_ALIAS]
        if failure == "timeout":
            lab.us.jwt_hook = released.wait
        else:
            lab.us.jwt_status = failure
        try:
            response = await join(client, ip=EU_IP, path="/get_token")
            assert response.status == 503
            assert response.headers["Access-Control-Allow-Origin"] == "*"
            assert response.headers["Vary"] == "Origin"
            assert router.pins[LIVE_ALIAS] == pin
            assert len(lab.us.calls) == 2 and not lab.eu.calls
        finally:
            released.set()
        lab.us.jwt_status = 200
        lab.us.jwt_hook = None
        assert await (await join(client, ip=EU_IP)).text() == "us"
        assert router.pins[LIVE_ALIAS] == pin
        assert len(lab.us.calls) == 3 and not lab.eu.calls


@pytest.mark.parametrize("expected_status", [502, 504])
async def test_gateway_errors_have_cors(lab, expected_status):
    released = asyncio.Event()
    async with lab.router(upstream_timeout=0.15) as (client, _):
        if expected_status == 502:
            lab.eu.jwt_status = None
        else:
            lab.eu.jwt_hook = released.wait
        try:
            response = await client.post(
                "/get_token", json={}, headers={"Origin": "https://example.org"}
            )
            assert response.status == expected_status
            assert response.headers.get("Access-Control-Allow-Origin") == "*"
            assert response.headers.get("Vary") == "Origin"
        finally:
            released.set()


async def test_failed_retry_has_cors(lab):
    lab.us.jwt_status = lab.eu.jwt_status = 500
    async with lab.router() as (client, _):
        response = await join(client)
        assert response.status == 500
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert response.headers["Vary"] == "Origin"
        assert len(lab.us.calls) == len(lab.eu.calls) == 1


async def test_observed_room_does_not_fail_over_on_token_failure(lab):
    lab.us.rooms = [{"name": LIVE_ALIAS, "numParticipants": 3}]
    lab.us.jwt_health_status = 503
    async with lab.router() as (client, router):
        regions = (await (await client.get("/healthz")).json())["regions"]
        assert regions["us"] == {
            "livekit_ok": True,
            "jwt_ok": False,
            "media_ok": True,
            "ready": False,
        }
        response = await join(client, ip=EU_IP)
        assert response.status == 503
        assert response.headers.get("Access-Control-Allow-Origin") == "*"
        assert not lab.us.calls and not lab.eu.calls
        assert await (await join(client, "!new:example.org")).text() == "eu"

        lab.us.jwt_health_status = 200
        await router.probe_all()
        for failure in (500, None):
            lab.us.jwt_status = failure
            response = await join(client, ip=EU_IP)
            assert response.status == 503
            assert response.headers["Access-Control-Allow-Origin"] == "*"
            assert response.headers["Vary"] == "Origin"
        assert len(lab.us.calls) == 2 and len(lab.eu.calls) == 1


@pytest.mark.parametrize("upstream_status", [401, 403])
async def test_client_errors_do_not_fail_over(lab, upstream_status):
    lab.us.jwt_status = upstream_status
    async with lab.router() as (client, router):
        response = await join(client)
        assert response.status == upstream_status
        assert await response.text() == "us"
        assert not lab.eu.calls
        assert (await status(client, router))["pinned_room_count"] == 0


async def test_forwarding_preserves_request_and_end_to_end_response(lab):
    async with lab.router() as (client, _):
        raw = b' { "room" : "!live:example.org" }\n'
        path = URL("/sfu/get?name=a%2Fb&x=1&x=2", encoded=True)
        safe_headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer fixture-value",
            "Accept": "application/json",
            "Origin": "https://example.org",
            "User-Agent": "TestRTC/1",
        }
        response = await client.post(
            path,
            data=raw,
            headers={**safe_headers, "X-Real-Ip": US_IP, "Cookie": "private=1", "X-Test": "omit"},
        )
        assert response.status == 200 and await response.text() == "us"
        method, path_qs, headers, body = lab.us.calls[0]
        assert (method, path_qs, body) == ("POST", str(path), raw)
        assert {name: headers[name] for name in safe_headers} == safe_headers
        assert not {"X-Real-Ip", "Cookie", "X-Test"}.intersection(headers)
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert response.headers.getall("Set-Cookie") == ["one=1", "two=2"]
        assert "X-Upstream-Only" not in response.headers


async def test_invalid_json_and_missing_room_go_default_and_body_is_bounded(lab):
    async def oversized_chunks():
        yield b"x" * MAX_BODY_BYTES
        yield b"x"

    async with lab.router() as (client, router):
        for raw in [b"not JSON", b"{}", b"[]", b'{"room": 42}', b" " * MAX_BODY_BYTES]:
            response = await client.post("/sfu/get", data=raw, headers={"X-Real-Ip": US_IP})
            assert await response.text() == "eu"
            assert lab.eu.calls[-1][3] == raw
        response = await client.post("/sfu/get", data=b"x" * (MAX_BODY_BYTES + 1))
        assert response.status == 413
        assert response.headers.get("Access-Control-Allow-Origin") == "*"
        response = await client.post("/get_token", data=oversized_chunks())
        assert response.status == 413
        assert response.headers.get("Access-Control-Allow-Origin") == "*"
        assert len(lab.eu.calls) == 5 and not lab.us.calls
        assert (await status(client, router))["pinned_room_count"] == 0


async def test_health_preflight_and_private_status(lab):
    lab.us.rooms = [{"name": LIVE_ALIAS, "numParticipants": 3}]
    async with lab.router() as (client, router):
        response = await client.get("/healthz")
        assert response.status == 200 and (await response.json())["status"] == "ok"
        assert (await client.get("/status")).status == 404
        assert (await client.options("/status")).status == 404
        assert (await client.post("/delegate_delayed_leave")).status == 404
        assert (await client.post("/sfu_webhook")).status == 404
        response = await client.options(
            "/get_token?pref=1", headers={**PREFLIGHT_HEADERS, "X-Real-Ip": US_IP}
        )
        assert response.status == 204
        assert response.headers["Access-Control-Allow-Origin"] == "https://example.org"
        assert response.headers["Access-Control-Allow-Methods"] == "POST"
        assert response.headers["Access-Control-Allow-Headers"] == "content-type"
        assert lab.eu.calls[0][:2] == ("OPTIONS", "/get_token?pref=1") and not lab.us.calls
        await join(client)
        telemetry = await status(client, router)
        assert telemetry["pinned_room_count"] == 0
        us = telemetry["regions"]["us"]
        assert isinstance(us.pop("last_probe_ok_ts"), float)
        assert us == {
            "livekit_ok": True,
            "jwt_ok": True,
            "media_ok": True,
            "ready": True,
            "default": False,
            "participants": 3,
            "max_participants": 30,
            "active_room_count": 1,
            "consecutive_failures": 0,
            "media_consecutive_failures": 0,
            "last_error": None,
        }
        assert telemetry["regions"]["eu"]["default"] is True
        assert all(
            value not in json.dumps(telemetry) for value in (LIVE_ROOM, LIVE_ALIAS, US_IP, EU_IP)
        )


async def test_jwt_outage_falls_back_to_healthy_issuer(lab):
    lab.eu.jwt_health_status = 503
    async with lab.router() as (client, router):
        assert (await client.options("/sfu/get", headers=PREFLIGHT_HEADERS)).status == 204
        assert lab.us.calls[0][:2] == ("OPTIONS", "/sfu/get")
        assert await (await client.post("/get_token", json={})).text() == "us"
        assert await (await join(client, ip=EU_IP)).text() == "us"
        assert not lab.eu.calls

        lab.us.jwt_health_status = 503
        await router.probe_all()
        response = await client.get("/healthz")
        assert response.status == 503 and (await response.json())["status"] == "unavailable"
        assert response.headers.get("Access-Control-Allow-Origin") == "*"
        response = await join(client, "!neither:example.org")
        assert response.status == 503
        assert response.headers.get("Access-Control-Allow-Origin") == "*"
        assert (await client.options("/sfu/get", headers=PREFLIGHT_HEADERS)).status == 204
        assert lab.eu.calls[0][:2] == ("OPTIONS", "/sfu/get")

        lab.eu.jwt_health_status = 204
        await router.probe_all()
        assert await (await join(client, "!recovered:example.org")).text() == "eu"
