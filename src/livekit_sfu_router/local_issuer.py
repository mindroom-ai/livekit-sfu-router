"""Admit only local Matrix OpenID token requests to a loopback issuer."""

import argparse
import json
from collections.abc import AsyncIterator, Sequence
from math import isfinite

import aiohttp
from aiohttp import web
from aiohttp.web_protocol import RequestPayloadError

from .router import (
    ERROR_CORS_HEADERS,
    REQUEST_HEADERS,
    forward_request,
    read_body,
    upstream_session,
)

TOKEN_PATHS = ("/sfu/get", "/get_token")
PREFLIGHT_CORS_HEADERS = {
    **ERROR_CORS_HEADERS,
    "Access-Control-Allow-Methods": "POST",
    "Access-Control-Allow-Headers": ", ".join(REQUEST_HEADERS),
}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        key.encode("utf-8")  # Reject escaped lone surrogates, as in string values.
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _finite_number(raw: str) -> float:
    number = float(raw)  # No numeric fields are used for admission.
    if not isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _check_strings_and_depth(value: object, depth: int = 0) -> None:
    if isinstance(value, str):
        value.encode("utf-8")  # json.loads accepts escaped lone surrogates; serde_json does not.
    elif isinstance(value, (list, dict)):
        if depth >= 127:  # Stay within serde_json's default nesting limit.
            raise ValueError("JSON nesting too deep")
        for child in value.values() if isinstance(value, dict) else value:
            _check_strings_and_depth(child, depth + 1)


def create_app(server_name: str, *, issuer_port: int = 8081) -> web.Application:
    if not server_name.strip():
        raise ValueError("server name must not be blank")
    if not 1 <= issuer_port <= 65535:
        raise ValueError("issuer port must be between 1 and 65535")
    issuer_url = f"http://127.0.0.1:{issuer_port}"
    session: aiohttp.ClientSession

    async def lifecycle(_app: web.Application) -> AsyncIterator[None]:
        nonlocal session
        async with upstream_session(10.0) as session:
            yield

    async def exchange(request: web.Request) -> web.Response:
        if request.rel_url.raw_path not in TOKEN_PATHS:
            raise web.HTTPNotFound(headers=ERROR_CORS_HEADERS)
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=PREFLIGHT_CORS_HEADERS)
        if "Content-Encoding" in request.headers:
            raise web.HTTPBadRequest(headers=ERROR_CORS_HEADERS)
        try:
            raw = await read_body(request)
            body: object = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_int=_finite_number,
                parse_float=_finite_number,
                parse_constant=_finite_number,
            )
            _check_strings_and_depth(body)
        except (ValueError, RecursionError, RequestPayloadError, ConnectionError):
            raise web.HTTPBadRequest(headers=ERROR_CORS_HEADERS) from None
        if (
            not isinstance(body, dict)
            or not isinstance(openid := body.get("openid_token"), dict)
            or not isinstance(name := openid.get("matrix_server_name"), str)
            or body.get("delay_id", "") != ""
        ):
            raise web.HTTPBadRequest(headers=ERROR_CORS_HEADERS)
        if name != server_name:
            raise web.HTTPForbidden(headers=ERROR_CORS_HEADERS)
        return await forward_request(session, issuer_url, request, raw, reject_redirects=True)

    async def healthz(_request: web.Request) -> web.Response:
        ready = False
        try:
            async with session.get(
                issuer_url + "/healthz",
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                ready = 200 <= response.status < 300
        except (aiohttp.ClientError, TimeoutError):
            pass
        if not ready:
            raise web.HTTPServiceUnavailable(headers=ERROR_CORS_HEADERS)
        return web.Response(text="ok\n")

    app = web.Application(handler_args={"auto_decompress": False})
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/healthz", healthz)
    for path in TOKEN_PATHS:
        app.router.add_post(path, exchange)
        app.router.add_route("OPTIONS", path, exchange)
    return app


def _port(raw: str) -> int:
    port = int(raw)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-name", required=True, help="Exact local Matrix server name")
    parser.add_argument("--port", type=_port, default=8080, help="Listen port (default: 8080)")
    parser.add_argument(
        "--issuer-port", type=_port, default=8081, help="Loopback issuer port (default: 8081)"
    )
    args = parser.parse_args(argv)
    if args.port == args.issuer_port:
        parser.error("listen and issuer ports must differ")
    try:
        app = create_app(args.server_name, issuer_port=args.issuer_port)
    except ValueError as exc:
        parser.error(str(exc))
    web.run_app(app, host="0.0.0.0", port=args.port, access_log=None)
