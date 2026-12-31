"""Configuration and validation for the regional LiveKit router."""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import ip_address
from math import isfinite
from pathlib import Path
from typing import Any, Self


@dataclass(frozen=True)
class Region:
    name: str
    jwt_url: str
    livekit_http_url: str
    key_file: str
    lat: float
    lon: float
    max_participants: int
    default: bool
    media_tcp_host: str | None = None
    media_tcp_port: int | None = None

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, str)
            for value in (self.name, self.jwt_url, self.livekit_http_url, self.key_file)
        ):
            raise ValueError("name, jwt_url, livekit_http_url, and key_file must be strings")
        if not self.name.strip():
            raise ValueError("Region name must not be empty")
        if not isinstance(self.default, bool):
            raise ValueError("default must be a boolean")
        if not _is_number(self.lat) or not -90 <= self.lat <= 90:
            raise ValueError("lat must be in [-90, 90]")
        if not _is_number(self.lon) or not -180 <= self.lon <= 180:
            raise ValueError("lon must be in [-180, 180]")
        if type(self.max_participants) is not int or self.max_participants < 0:
            raise ValueError("max_participants must be a nonnegative integer")
        if (self.media_tcp_host is not None or self.media_tcp_port is not None) and (
            not isinstance(self.media_tcp_host, str)
            or not self.media_tcp_host.strip()
            or not _is_port(self.media_tcp_port, minimum=1)
        ):
            raise ValueError("media_tcp_host and media_tcp_port (1-65535) must be set together")


def _is_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _is_port(value: object, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= 65535


def _is_loopback(value: object) -> bool:
    try:
        return isinstance(value, str) and ip_address(value).is_loopback
    except ValueError:
        return False


def _validate_room_alias_format(value: object) -> None:
    if not isinstance(value, str) or value not in ("legacy", "element-v0.11"):
        raise ValueError("room_alias_format must be 'legacy' or 'element-v0.11'")


@dataclass(frozen=True)
class Config:
    regions: tuple[Region, ...]
    listen_host: str = "127.0.0.1"
    listen_port: int = 8090
    status_listen_host: str = "127.0.0.1"
    status_listen_port: int = 8093
    geoip_db_path: str = ""
    probe_interval: float = 5.0
    probe_timeout: float = 3.0
    upstream_timeout: float = 10.0
    room_cache_ttl: float = 30.0
    fail_threshold: int = 2
    room_alias_format: str = "legacy"

    def __post_init__(self) -> None:
        if not isinstance(self.regions, tuple) or not all(
            isinstance(r, Region) for r in self.regions
        ):
            raise ValueError("regions must be a tuple of Region objects")
        if len({r.name for r in self.regions}) != len(self.regions):
            raise ValueError("Region names must be unique")
        if sum(r.default for r in self.regions) != 1:
            raise ValueError("Exactly one default region is required")
        if not _is_loopback(self.status_listen_host):
            raise ValueError("status_listen_host must be a loopback IP address")
        if not isinstance(self.listen_host, str) or not isinstance(self.geoip_db_path, str):
            raise ValueError("listen_host and geoip_db_path must be strings")
        for name, port in (
            ("listen_port", self.listen_port),
            ("status_listen_port", self.status_listen_port),
        ):
            if not _is_port(port):
                raise ValueError(f"{name} must be an integer in [0, 65535]")
        if type(self.fail_threshold) is not int or self.fail_threshold < 1:
            raise ValueError("fail_threshold must be an integer of at least 1")
        _validate_room_alias_format(self.room_alias_format)
        for name, timeout in (
            ("probe_interval", self.probe_interval),
            ("probe_timeout", self.probe_timeout),
        ):
            if not _is_number(timeout) or timeout <= 0:
                raise ValueError(f"{name} must be a finite positive number")
        # aiohttp uses a zero total timeout to disable that deadline.
        for name, seconds in (
            ("upstream_timeout", self.upstream_timeout),
            ("room_cache_ttl", self.room_cache_ttl),
        ):
            if not _is_number(seconds) or seconds < 0:
                raise ValueError(f"{name} must be a finite nonnegative number")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        if not isinstance(data, Mapping) or not isinstance(entries := data.get("regions"), list):
            raise ValueError("Config must be an object with a regions list")
        try:
            regions = tuple(Region(**entry) for entry in entries)
            return cls(**{**data, "regions": regions})
        except TypeError as exc:
            raise ValueError(f"Invalid config fields: {exc}") from exc

    @classmethod
    def from_file(cls, path: str | Path) -> Self:
        with Path(path).open(encoding="utf-8") as config:
            return cls.from_dict(json.load(config))

    @classmethod
    def from_environment(cls) -> Self:
        get = os.environ.get
        if (regions := get("REGIONS_JSON")) is None:
            raise ValueError("REGIONS_JSON is required when no config file is supplied")
        data = dict(
            regions=json.loads(regions),
            listen_host=get("LISTEN_HOST", cls.listen_host),
            listen_port=int(get("LISTEN_PORT", str(cls.listen_port))),
            status_listen_host=get("STATUS_LISTEN_HOST", cls.status_listen_host),
            status_listen_port=int(get("STATUS_LISTEN_PORT", str(cls.status_listen_port))),
            geoip_db_path=get("GEOIP_DB_PATH", cls.geoip_db_path),
            probe_interval=float(get("PROBE_INTERVAL_SECONDS", str(cls.probe_interval))),
            probe_timeout=float(get("PROBE_TIMEOUT_SECONDS", str(cls.probe_timeout))),
            upstream_timeout=float(get("UPSTREAM_TIMEOUT_SECONDS", str(cls.upstream_timeout))),
            room_cache_ttl=float(get("ROOM_CACHE_TTL_SECONDS", str(cls.room_cache_ttl))),
            fail_threshold=int(get("FAIL_THRESHOLD", str(cls.fail_threshold))),
            room_alias_format=get("ROOM_ALIAS_FORMAT", cls.room_alias_format),
        )
        return cls.from_dict(data)
