import gzip
import socket

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from livekit_sfu_router.local_issuer import create_app
from livekit_sfu_router.router import MAX_BODY_BYTES

LOCAL = "example.org"
OPENID = b'"openid_token": {"matrix_server_name": "example.org"}'
BODY = b"{" + OPENID + b"}"
ORIGIN = "https://chat.example.org"


@pytest_asyncio.fixture
async def issuer():
    calls = []
    replies = {"/healthz": 200, "/sfu/get": 200, "/get_token": 200}

    async def record(request):
        calls.append((request.method, request.raw_path, request.headers, await request.read()))
        status = replies[request.path]
        headers = {"Access-Control-Allow-Origin": ORIGIN}
        if status == 307:
            headers["Location"] = "/not-allowed"
        return web.Response(status=status, text="issuer reply", headers=headers)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", record)
    async with (
        TestServer(app) as server,
        TestClient(TestServer(create_app(LOCAL, issuer_port=server.port))) as client,
    ):
        yield client, calls, replies


@pytest.mark.parametrize(
    ("path", "fields", "status"),
    [
        ("/sfu/get", b'"room": "!room:example.org"', 200),
        (
            "/get_token",
            b'"room_id": "!room:example.org", "slot_id": "m.call#room", "delay_id": ""',
            403,
        ),
    ],
)
async def test_local_requests_leave_token_verification_to_issuer(issuer, path, fields, status):
    client, calls, replies = issuer
    replies[path] = status
    body = b" { " + OPENID.replace(b"example", rb"ex\u0061mple") + b", " + fields + b" }\n"
    url = URL(path + "?x=a%2Fb&x=c", encoded=True)
    response = await client.post(
        url,
        data=body,
        headers={"Origin": ORIGIN, "Content-Type": "application/json", "X-Real-Ip": "192.0.2.1"},
    )
    assert response.status == status
    assert await response.text() == "issuer reply"
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    [(method, target, headers, forwarded)] = calls
    assert (method, target, forwarded) == ("POST", str(url), body)
    assert headers["Origin"] == ORIGIN and headers["Content-Type"] == "application/json"
    assert "X-Real-Ip" not in headers


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"openid_token":{"matrix_server_name":"Example.org"}}', 403),
        (b'{"openid_token":{"matrix_server_name":"example.net"}}', 403),
        (b'{"openid_token":{"matrix_server_name":42}}', 400),
        (b'{"matrix_server_name":"example.org"}', 400),
        (b"{" + OPENID + b',"delay_id":"later"}', 400),
        (b"{" + OPENID + b',"delay_id":null}', 400),
        (b"{" + OPENID + b"," + OPENID + b"}", 400),
        (
            b'{"openid_token":{"matrix_server_name":"example.org",'
            rb'"matrix_server_n\u0061me":"example.net"}}',
            400,
        ),
        (b"{" + OPENID + b',"extra":"\xff"}', 400),
        (b"{" + OPENID + rb',"extra":"\ud800"}', 400),
        (b"{" + OPENID + b',"extra":NaN}', 400),
        (b"{" + OPENID + b',"extra":1e400}', 400),
        (b"{" + OPENID + b',"extra":' + b"[" * 128 + b"]" * 128 + b"}", 400),
        (BODY.decode().encode("utf-16"), 400),
        (BODY[:-1], 400),
    ],
)
async def test_rejects_remote_or_ambiguous_bodies(issuer, body, status):
    client, calls, _ = issuer
    response = await client.post("/get_token", data=body, headers={"Origin": ORIGIN})
    assert response.status == status
    assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert not calls


async def test_body_limit_and_encoding(issuer):
    client, calls, _ = issuer
    padded = BODY.ljust(MAX_BODY_BYTES)
    response = await client.post("/sfu/get", data=padded)
    assert response.status == 200 and calls[0][3] == padded

    async def chunks():
        yield padded
        yield b" "

    for oversized in (padded + b" ", chunks()):
        response = await client.post("/sfu/get", data=oversized)
        assert response.status == 413
        assert response.headers["Access-Control-Allow-Origin"] == "*"
    response = await client.post(
        "/sfu/get", data=gzip.compress(BODY), headers={"Content-Encoding": "gzip"}
    )
    assert response.status == 400
    assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert len(calls) == 1


async def test_preflight_and_closed_paths(issuer):
    client, calls, _ = issuer
    for path in ("/sfu/get", "/get_token"):
        response = await client.options(
            path,
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status == 204
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert response.headers["Access-Control-Allow-Methods"] == "POST"
        assert "content-type" in response.headers["Access-Control-Allow-Headers"].lower()
    for method, path in [
        ("OPTIONS", "/status"),
        ("POST", "/delegate_delayed_leave"),
        ("POST", "/sfu_webhook"),
        ("POST", URL("/sfu/%67et", encoded=True)),
        ("GET", "/get_token"),
    ]:
        response = await client.request(method, path, data=BODY)
        assert response.status in {404, 405}
    assert not calls


async def test_health_reflects_issuer_and_never_redirects(issuer):
    client, calls, replies = issuer
    for upstream, expected in ((204, 200), (500, 503), (307, 503), (200, 200)):
        replies["/healthz"] = upstream
        assert (await client.get("/healthz", allow_redirects=False)).status == expected

    replies["/get_token"] = 307
    response = await client.post("/get_token", data=BODY, allow_redirects=False)
    assert response.status == 502
    assert "Location" not in response.headers
    assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert [call[:2] for call in calls] == [("GET", "/healthz")] * 4 + [("POST", "/get_token")]


async def test_issuer_connection_failure_fails_closed():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))  # Reserve an unavailable upstream port.
        app = create_app(LOCAL, issuer_port=reservation.getsockname()[1])
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/healthz")).status == 503
            response = await client.post("/get_token", data=BODY)
            assert response.status == 502
            assert response.headers["Access-Control-Allow-Origin"] == "*"


def test_server_name_must_not_be_blank():
    with pytest.raises(ValueError, match="server name must not be blank"):
        create_app(" \t")
