# LiveKit SFU Router

Route MatrixRTC token requests to independent regional LiveKit SFUs. The router
sits behind your HTTPS reverse proxy and forwards requests to a regional
[`lk-jwt-service`](https://github.com/element-hq/lk-jwt-service). That service
validates Matrix OpenID credentials and returns a LiveKit URL and token. Clients
connect directly to the selected SFU; the router never carries call media.
Advertise the public router URL as the LiveKit focus in the Matrix client
well-known configuration.

## How requests are routed

- The router polls each SFU's authenticated `ListRooms` API, the token issuer's
  `/healthz`, and an optional media TCP endpoint. Issuer health takes effect
  immediately; inventory and media probes use the configured failure threshold.
- A room in reachable inventory stays on its owner, even when that owner's issuer
  cannot mint a token. An occupied room on the default SFU cannot be overridden by
  a higher count from another SFU. Otherwise the highest count wins, with ties
  going to the default, then to the first region in configuration order. During a
  media TCP outage, only occupied rooms stay on that SFU. Unreachable LiveKit
  inventory does not hold rooms there. `ListRooms` responses are read without
  decompression and capped at 1 MiB.
- For a new room, pick the nearest ready region below its participant limit using
  the optional GeoIP database. With no location, prefer the default, then the
  first eligible region. If all ready regions are full, use the default if ready,
  otherwise the first ready region. With no ready region, return `503`.
- On an initial token request, a `5xx` from a non-default issuer can be retried
  once at the ready default, provided no inventory owner has appeared. A `2xx`
  pins the room until inventory takes over, the pin expires, or its region stops
  being ready. At the 10,000-pin limit, new pins evict the oldest after expired
  pins are removed. A `5xx` on a still-valid pin returns `503` without issuing a
  token elsewhere. Client errors are never retried.

Only trust `X-Real-Ip` from your own reverse proxy: bind the router to a private
interface and have the proxy replace that header, never pass it through from a
public client. `X-Forwarded-For` is ignored. With no `X-Real-Ip` the router uses
the socket peer address.

## Endpoints and compatibility

| Endpoint | Behavior |
| --- | --- |
| `POST /sfu/get` | Legacy MatrixRTC token exchange; derives the alias from `room` and the implicit `m.call#ROOM` slot before applying the configured format. |
| `POST /get_token` | MSC4195 token exchange; derives the alias from `room_id` and `slot_id` using the configured format. |
| `GET /healthz` | `200` if any region is ready; otherwise `503`. Returns per-region health flags. |
| `GET /status` | Separate loopback listener. Includes inventory counts, probe errors and pin counts, but no room identifiers. |

| `room_alias_format` | Compatible issuers and behavior |
| --- | --- |
| `legacy` (default) | Element `lk-jwt-service` v0.9.0 (Rust), with additional inventory lookup for the Go fork at `36396965d199`, whose JSON encoding escapes `&`, `<`, `>`, U+2028, and U+2029; slot spellings stay distinct. |
| `element-v0.11` | Unmodified Element `lk-jwt-service` v0.11.0; maps only `m.call#ROOM` to `m.call#room` on both token endpoints and recognizes only the compact UTF-8 JSON alias, with no Go fallback. |

Alias formats affect routing only and never change the forwarded request body.
The Python `room_alias()` helper returns the compact UTF-8 JSON alias for the selected `room_alias_format` keyword, which defaults to `legacy`.
After an initial pin is released or the router restarts, the room's alias in reachable `ListRooms` inventory keeps callers on its owner.

For `element-v0.11`, pin every regional Element issuer to the exact `v0.11.0` release rather than a moving tag.
Before switching or rolling back formats, drain calls and let pending delayed leaves complete.
Switch the router and every regional issuer together; do not mix issuer formats.

Requests that lack a recognizable alias and CORS `OPTIONS` requests go to the default healthy issuer, or another healthy issuer if the default is unhealthy.
If all issuers are unhealthy, these requests go to the default.
Forwarding caps request bodies at 64 KiB, permits only selected request headers, and strips hop-by-hop response headers.
`/delegate_delayed_leave` and `/sfu_webhook` are not proxied.

## Configuration

Use Python 3.12+. Install from a checkout with `pip install .`, then run
`livekit-sfu-router --config router.json --log-level INFO` (or use
`python -m livekit_sfu_router` with the same flags). When `--config` is omitted,
the CLI uses `CONFIG_FILE`, then falls back to the environment variables below.
A file replaces, rather than merges with, environment-based configuration.
`--log-level` defaults to `LOG_LEVEL`, or `INFO` when unset.

Minimal `router.json` (add one entry per region):

```json
{
  "regions": [
    {
      "name": "eu",
      "jwt_url": "http://127.0.0.1:8091",
      "livekit_http_url": "https://eu.example.org",
      "key_file": "/run/keys/livekit-eu",
      "lat": 49.45,
      "lon": 11.08,
      "max_participants": 200,
      "default": true
    }
  ]
}
```

Region names must be unique and non-empty, and exactly one region must be the
default. Each `key_file` is a LiveKit `key: secret` file used only to sign the
`ListRooms` probe. Never put the key contents in JSON or version control. Set
both `media_tcp_host` and `media_tcp_port` to enable a TCP connectivity check;
omit both (or set both to `null`) otherwise. It does not check UDP media quality.

| JSON field | Environment variable | Default |
| --- | --- | --- |
| `regions` | `REGIONS_JSON` | Required; JSON array when set via environment |
| `listen_host` | `LISTEN_HOST` | `127.0.0.1` |
| `listen_port` | `LISTEN_PORT` | `8090` |
| `status_listen_host` | `STATUS_LISTEN_HOST` | `127.0.0.1` (loopback IP only) |
| `status_listen_port` | `STATUS_LISTEN_PORT` | `8093` |
| `geoip_db_path` | `GEOIP_DB_PATH` | Empty string (GeoIP off) |
| `probe_interval` | `PROBE_INTERVAL_SECONDS` | `5.0` |
| `probe_timeout` | `PROBE_TIMEOUT_SECONDS` | `3.0` |
| `upstream_timeout` | `UPSTREAM_TIMEOUT_SECONDS` | `10.0` (zero disables the total timeout) |
| `room_cache_ttl` | `ROOM_CACHE_TTL_SECONDS` | `30.0` |
| `fail_threshold` | `FAIL_THRESHOLD` | `2` |
| `room_alias_format` | `ROOM_ALIAS_FORMAT` | `legacy` |

For Python embedding, use the configured `aiohttp` application. Running its
startup and cleanup hooks also starts and stops the probe task and status listener.

```python
from livekit_sfu_router import Config, Router, create_app

config = Config.from_file("router.json")  # or Config.from_dict(...) / from_environment()
app = create_app(Router(config))
```

## Local-only issuer gate (opt-in)

Use `livekit-local-issuer` in front of one unmodified Element `lk-jwt-service` v0.11.0 when only users of one Matrix homeserver should receive tokens through the public focus URL.
The gate needs no issuer credentials, regional configuration, inventory, GeoIP, or status listener.
Element still verifies the OpenID token subject and room membership; the server name in the request is not proof of identity.

Before setting `LIVEKIT_JWT_BIND`, remove `LIVEKIT_JWT_PORT` from the Element issuer's configuration if it is set.
Set the following alongside the issuer's normal configuration:

```sh
LIVEKIT_HS_SERVER_NAME=example.org
LIVEKIT_JWT_BIND=127.0.0.1:8081
```

Run the gate in the same network namespace as Element:

```sh
livekit-local-issuer --server-name example.org --port 8080 --issuer-port 8081
```

When running the gate and Element in separate containers, use a stable shared network namespace, such as a Kubernetes Pod.
If one container owns the namespace, recreate both containers together whenever that owner is restarted or replaced so the gate can still reach the issuer over loopback.

`--server-name` is required and must exactly match the Matrix homeserver's configured `server_name`, including any port.
The gate listens on `0.0.0.0` (port `8080` by default) and connects only to `http://127.0.0.1` (issuer port `8081` by default).
The repository Dockerfile packages the gate as its entrypoint and accepts the same arguments; it runs as a non-root user and needs no writable filesystem.
For direct MatrixRTC token exchange, advertise the gate's public HTTPS URL (for example, `https://rtc.example.org`) as `livekit_service_url` in the LiveKit focus entry of `/.well-known/matrix/client`.
Route that URL to the gate, not to the issuer, and do not publish the issuer port.

The gate does not support the Matrix application-service proxy or the stable homeserver-mediated token flow.
If your deployment requires that flow, plan separate protected access that enforces the same local-only policy, or do not use this gate.

Only `POST /sfu/get` and `POST /get_token` are forwarded.
Bodies must be uncompressed UTF-8 JSON (at most 64 KiB) without duplicate fields, with an exact local `openid_token.matrix_server_name` and no nonempty `delay_id`.
The gate answers CORS `OPTIONS` on both token paths without contacting the issuer and returns `503` from `/healthz` unless the issuer's `/healthz` returns `2xx`.
There are no alternate issuers or redirects.
Delayed-leave delegation and SFU webhooks are not available through the gate.

## NixOS

Add `inputs.livekit-sfu-router.url = "github:mindroom-ai/livekit-sfu-router"` to
your flake and include `inputs.livekit-sfu-router.nixosModules.default` in the
host's modules. For example:

```nix
services.livekit-sfu-router = {
  enable = true;
  after = [ "lk-jwt-service.service" ];
  regions = [
    {
      name = "eu";
      jwtUrl = "http://127.0.0.1:8091";
      livekitHttpUrl = "https://eu.example.org";
      keyFile = "/run/agenix/livekit-eu";
      lat = 49.45;
      lon = 11.08;
      maxParticipants = 200;
      default = true;
    }
  ];
};
```

The NixOS option `services.livekit-sfu-router.roomAliasFormat` defaults to `"legacy"`; set it to `"element-v0.11"` only when all regional issuers use that format.

Use a quoted runtime path for `keyFile`, not a Nix path to plaintext. Systemd
loads each key via `LoadCredential`; generated JSON contains runtime credential
paths only. Add encrypted secret sources to `extraRestartTriggers` if rotations
should restart the router. The service's `memoryMax` defaults to `"256M"`.
The module enables DB-IP Lite GeoIP by default; set `geoipDbPath = null` to
disable it. The flake also exposes `packages.<system>.default` and
`devShells.<system>.default` for x86_64 Linux, ARM Linux, and Apple Silicon.

## License

Code is [MIT licensed](LICENSE). The optional [DB-IP Lite](https://db-ip.com/db/lite.php)
database is provided by [DB-IP](https://db-ip.com/) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
