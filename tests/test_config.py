import json
from dataclasses import replace

import pytest
from aiohttp import web

from livekit_sfu_router import Config, Region, main


@pytest.fixture
def config_data():
    return {
        "regions": [
            {
                "name": "eu",
                "jwt_url": "http://127.0.0.1:8091",
                "livekit_http_url": "https://eu.example.org",
                "key_file": "/run/keys/eu",
                "lat": 49.4,
                "lon": 11,
                "max_participants": 0,
                "default": True,
            }
        ]
    }


def test_config_from_environment(config_data, monkeypatch):
    variables = {
        "REGIONS_JSON": json.dumps(config_data["regions"]),
        "LISTEN_HOST": "0.0.0.0",
        "LISTEN_PORT": "65535",
        "STATUS_LISTEN_HOST": "::1",
        "STATUS_LISTEN_PORT": "0",
        "GEOIP_DB_PATH": "/example.mmdb",
        "PROBE_INTERVAL_SECONDS": "1.25",
        "PROBE_TIMEOUT_SECONDS": "0.5",
        "UPSTREAM_TIMEOUT_SECONDS": "0",
        "ROOM_CACHE_TTL_SECONDS": "0",
        "FAIL_THRESHOLD": "1",
        "ROOM_ALIAS_FORMAT": "element-v0.11",
    }
    for key, value in variables.items():
        monkeypatch.setenv(key, value)
    assert Config.from_environment() == Config(
        (Region(**config_data["regions"][0]),),
        listen_host="0.0.0.0",
        listen_port=65535,
        status_listen_host="::1",
        status_listen_port=0,
        geoip_db_path="/example.mmdb",
        probe_interval=1.25,
        probe_timeout=0.5,
        upstream_timeout=0,
        room_cache_ttl=0,
        fail_threshold=1,
        room_alias_format="element-v0.11",
    )
    for key in variables.keys() - {"REGIONS_JSON"}:
        monkeypatch.delenv(key)
    default = Config.from_environment()
    assert default == Config((Region(**config_data["regions"][0]),))
    assert default.room_alias_format == "legacy"
    monkeypatch.setenv("UPSTREAM_TIMEOUT_SECONDS", "-1")
    with pytest.raises(ValueError, match="upstream_timeout"):
        Config.from_environment()
    monkeypatch.delenv("REGIONS_JSON")
    with pytest.raises(ValueError, match="REGIONS_JSON"):
        Config.from_environment()


def test_config_from_dict_and_file(config_data, tmp_path):
    data = {
        **config_data,
        "status_listen_port": 0,
        "upstream_timeout": 0,
        "room_alias_format": "element-v0.11",
    }
    region = Region(**config_data["regions"][0])
    expected = Config(
        (region,), status_listen_port=0, upstream_timeout=0, room_alias_format="element-v0.11"
    )
    assert Config.from_dict(data) == expected
    path = tmp_path / "router.json"
    path.write_text(json.dumps(data))
    assert Config.from_file(path) == Config.from_file(str(path)) == expected
    path.write_text("not JSON")
    with pytest.raises(ValueError, match="Expecting value"):
        Config.from_file(path)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"regions": []}, "default"),
        ({"regions": {}}, "regions list"),
        ({"unknown": None}, "unknown"),
        ({"listen_host": False}, "listen_host"),
        ({"geoip_db_path": None}, "geoip_db_path"),
        ({"status_listen_host": 2130706433}, "loopback"),
        ({"status_listen_host": "0.0.0.0"}, "loopback"),
        ({"listen_port": -1}, "listen_port"),
        ({"listen_port": True}, "listen_port"),
        ({"status_listen_port": 65536}, "status_listen_port"),
        ({"fail_threshold": 0}, "fail_threshold"),
        ({"fail_threshold": False}, "fail_threshold"),
        ({"probe_interval": 0}, "probe_interval"),
        ({"probe_interval": True}, "probe_interval"),
        ({"probe_timeout": "0.5"}, "probe_timeout"),
        ({"probe_timeout": float("inf")}, "probe_timeout"),
        ({"upstream_timeout": -1}, "upstream_timeout"),
        ({"upstream_timeout": False}, "upstream_timeout"),
        ({"room_cache_ttl": -1}, "room_cache_ttl"),
        ({"room_alias_format": "element-v0.11.0"}, "room_alias_format"),
        ({"room_alias_format": None}, "room_alias_format"),
    ],
)
def test_invalid_config(config_data, overrides, error):
    with pytest.raises(ValueError, match=error):
        Config.from_dict({**config_data, **overrides})


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"name": ""}, "name"),
        ({"name": 1}, "name"),
        ({"unknown": 1}, "unknown"),
        ({"default": 0}, "boolean"),
        ({"lat": True}, "lat"),
        ({"lat": -91}, "lat"),
        ({"lon": float("nan")}, "lon"),
        ({"lon": 181}, "lon"),
        ({"max_participants": -1}, "max_participants"),
        ({"max_participants": True}, "max_participants"),
        ({"media_tcp_host": "eu.example.org"}, "must be set together"),
        ({"media_tcp_port": 7881}, "must be set together"),
        ({"media_tcp_host": "eu.example.org", "media_tcp_port": True}, "must be set together"),
        ({"media_tcp_host": "eu.example.org", "media_tcp_port": 0}, "must be set together"),
    ],
)
def test_invalid_region(config_data, overrides, error):
    with pytest.raises(ValueError, match=error):
        Config.from_dict({"regions": [{**config_data["regions"][0], **overrides}]})


def test_region_names_and_default_are_validated(config_data):
    eu = Config.from_dict(config_data).regions[0]
    with pytest.raises(ValueError, match="unique"):
        Config((eu, replace(eu, default=False)))
    with pytest.raises(ValueError, match="default"):
        Config((eu, replace(eu, name="us")))
    with pytest.raises(ValueError, match="default"):
        Config((replace(eu, default=False),))


def test_cli_config_precedence(config_data, tmp_path, monkeypatch):
    env_config = tmp_path / "env.json"
    env_config.write_text(json.dumps({**config_data, "listen_port": 8094}))
    cli_config = tmp_path / "cli.json"
    cli_config.write_text(json.dumps({**config_data, "listen_port": 8095}))
    monkeypatch.setenv("REGIONS_JSON", json.dumps(config_data["regions"]))
    monkeypatch.setenv("LISTEN_PORT", "8096")
    monkeypatch.setenv("CONFIG_FILE", str(env_config))
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    binds, levels = [], []
    monkeypatch.setattr(web, "run_app", lambda _app, *, port, **_: binds.append(port))
    monkeypatch.setattr("logging.basicConfig", lambda *, level: levels.append(level))
    main(["--config", str(cli_config), "--log-level", "debug"])
    main([])
    monkeypatch.delenv("CONFIG_FILE")
    main([])
    assert binds == [8095, 8094, 8096]
    assert levels == ["DEBUG", "WARNING", "WARNING"]
