"""Nuverse CDN stream resolution: the appVersion URL component is discovered, not pinned."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from updater.model import SekaiServerRegion
from updater.net import metadata
from updater.net import plan as net_plan
from updater.net.app_version import (
    CDN_APP_VERSION_KEY,
    ensure_stream_not_older,
    get_cdn_app_version,
    stream_candidates,
)
from updater.state import atomic_write_json, validate_game_version

ASSET_VER_URL = "https://cdn.test/{appVersion}/version"
BUNDLE_INFO_URL = "https://cdn.test/{appVersion}/ios{assetVer}/info"
BUNDLE_URL = "https://cdn.test/{appVersion}/{downloadPath}/{bundleName}"


class _Response:
    def __init__(self, status=200, body=b"", json_value=None):
        self.status = status
        self.body = body
        self.json_value = json_value

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def read(self):
        return self.body

    async def json(self, **_kwargs):
        return self.json_value


class _Session:
    """Answers GETs from a ``{url: response}`` table and records every URL."""

    table: dict[str, _Response] = {}
    requested: list[str] = []

    def __init__(self, **_options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def get(self, url, **_kwargs):
        _Session.requested.append(url)
        return _Session.table.get(url, _Response(status=404))


def _config(**overrides):
    values = {
        "GAME_VERSION_JSON_URL": "https://meta.test/versions.json",
        "GAME_VERSION_URL": None,
        "GAME_COOKIE_URL": None,
        "ASSET_VER_URL": ASSET_VER_URL,
        "ASSET_BUNDLE_INFO_URL": BUNDLE_INFO_URL,
        "ASSET_BUNDLE_URL": BUNDLE_URL,
        "REGION": SekaiServerRegion.CN,
        "APP_VERSION_OVERRIDE": None,
        "PROXY_URL": None,
        "REQUEST_TIMEOUT": 1,
        "AES_KEY": b"key",
        "AES_IV": b"iv",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def cdn(monkeypatch):
    _Session.table = {}
    _Session.requested = []
    monkeypatch.setattr(metadata.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(
        metadata,
        "unpack",
        lambda *_args: {"version": "v", "bundles": {"a": {"bundleName": "a", "hash": "h"}}},
    )
    return _Session


def _publish(cdn, app_version, assetver):
    cdn.table[f"https://cdn.test/{app_version}/version"] = _Response(body=str(assetver).encode())
    cdn.table[f"https://cdn.test/{app_version}/ios{assetver}/info"] = _Response(body=b"info")


def _live(cdn, app_version):
    cdn.table["https://meta.test/versions.json"] = _Response(
        json_value={"appVersion": app_version, "dataVersion": "d", "assetVersion": "a"}
    )


def _fetch(config):
    return asyncio.run(metadata.fetch_asset_bundle_info(config, headers={}, cookie=None))


@pytest.mark.parametrize(
    ("app_version", "expected"),
    [
        ("6.4.1", ["6.4.0", "6.3.0", "6.2.0", "6.1.0", "6.0.0"]),
        ("6.0.0", ["6.0.0"]),
        ("6.4.0", ["6.4.0", "6.3.0", "6.2.0", "6.1.0", "6.0.0"]),
        (" 6.1.2 ", ["6.1.0", "6.0.0"]),
        ("6.4", ["6.4"]),
        ("6.4.x", ["6.4.x"]),
    ],
)
def test_stream_candidates_ignore_the_patch_level_and_descend_by_minor(app_version, expected):
    assert stream_candidates(app_version) == expected


def test_get_cdn_app_version_prefers_pin_then_stream_then_live():
    version = {"appVersion": "6.4.1", CDN_APP_VERSION_KEY: "6.4.0"}
    assert get_cdn_app_version(SimpleNamespace(APP_VERSION_OVERRIDE="6.0.0"), version) == "6.0.0"
    assert get_cdn_app_version(SimpleNamespace(APP_VERSION_OVERRIDE=None), version) == "6.4.0"
    assert get_cdn_app_version(SimpleNamespace(), {"appVersion": "6.4.1"}) == "6.4.1"


def test_patch_release_uses_the_minor_boundary_stream_without_probing_the_patch(cdn):
    _live(cdn, "6.4.1")
    _publish(cdn, "6.4.0", 26)

    result = _fetch(_config())

    assert result.asset_ver == "26"
    assert result.game_version_json["appVersion"] == "6.4.1"
    assert result.game_version_json[CDN_APP_VERSION_KEY] == "6.4.0"
    assert cdn.requested == [
        "https://meta.test/versions.json",
        "https://cdn.test/6.4.0/version",
        "https://cdn.test/6.4.0/ios26/info",
    ]


def test_unpublished_minor_resolves_to_the_previous_minor_stream(cdn):
    _live(cdn, "6.5.0")
    _publish(cdn, "6.4.0", 26)

    result = _fetch(_config())

    assert result.asset_ver == "26"
    assert result.game_version_json[CDN_APP_VERSION_KEY] == "6.4.0"
    assert cdn.requested[1:3] == [
        "https://cdn.test/6.5.0/version",
        "https://cdn.test/6.4.0/version",
    ]


def test_published_live_version_needs_no_extra_probe(cdn):
    _live(cdn, "6.5.0")
    _publish(cdn, "6.5.0", 3)
    _publish(cdn, "6.4.0", 26)

    result = _fetch(_config())

    assert result.asset_ver == "3"
    assert result.game_version_json[CDN_APP_VERSION_KEY] == "6.5.0"
    assert "https://cdn.test/6.4.0/version" not in cdn.requested


def test_pin_is_used_verbatim_without_probing(cdn):
    _live(cdn, "6.4.1")
    _publish(cdn, "6.0.0", 36)

    result = _fetch(_config(APP_VERSION_OVERRIDE="6.0.0"))

    assert result.asset_ver == "36"
    assert result.game_version_json[CDN_APP_VERSION_KEY] == "6.0.0"
    assert "https://cdn.test/6.4.0/version" not in cdn.requested


def test_non_404_status_is_an_error_not_a_reason_to_try_older_streams(cdn):
    _live(cdn, "6.5.0")
    cdn.table["https://cdn.test/6.5.0/version"] = _Response(status=503)
    _publish(cdn, "6.4.0", 26)
    config = _config()

    with pytest.raises(RuntimeError, match=r"Failed to fetch asset version"):
        _fetch(config)

    assert "https://cdn.test/6.4.0/version" not in cdn.requested


def test_no_published_stream_lists_what_was_tried(cdn):
    _live(cdn, "6.1.1")
    config = _config()

    with pytest.raises(RuntimeError, match=r"no CDN stream among: 6\.1\.0, 6\.0\.0"):
        _fetch(config)


def test_non_nuverse_region_resolves_no_stream(cdn):
    config = _config(REGION=SekaiServerRegion.JP, ASSET_VER_URL=None)

    resolved = asyncio.run(metadata._fetch_asset_version(config, {}, {"appVersion": "6.4.1"}))

    assert resolved == (None, None)
    assert cdn.requested == []


def test_missing_app_version_without_pin_is_a_clear_error(cdn):
    request = metadata._fetch_asset_version(_config(), {}, {"appVersion": ""})

    with pytest.raises(ValueError, match=r"appVersion must be set"):
        asyncio.run(request)

    assert cdn.requested == []


def test_ensure_stream_not_older_blocks_downgrade_only():
    ensure_stream_not_older(None, "6.0.0")
    ensure_stream_not_older("6.4.0", "6.4.0")
    ensure_stream_not_older("6.4.0", "6.5.0")
    with pytest.raises(RuntimeError, match=r"older than the previously processed stream 6\.4\.0"):
        ensure_stream_not_older("6.4.0", "6.0.0")


def test_cached_stream_blocks_downgrade_but_pin_overrides(cdn, tmp_path: Path):
    cache = tmp_path / "version.json"
    atomic_write_json(
        cache,
        {"appVersion": "6.4.1", CDN_APP_VERSION_KEY: "6.4.0", "assetver": "26"},
        validate_game_version,
    )
    _live(cdn, "6.4.1")
    _publish(cdn, "6.0.0", 36)  # 6.4.0 vanished: only the frozen stream answers

    config = _config(GAME_VERSION_JSON_CACHE_PATH=cache)

    with pytest.raises(RuntimeError, match=r"refusing to downgrade"):
        _fetch(config)

    result = _fetch(_config(GAME_VERSION_JSON_CACHE_PATH=cache, APP_VERSION_OVERRIDE="6.0.0"))
    assert result.game_version_json[CDN_APP_VERSION_KEY] == "6.0.0"


def test_cache_without_stream_record_does_not_block_first_resolution(cdn, tmp_path: Path):
    cache = tmp_path / "version.json"
    atomic_write_json(cache, {"appVersion": "6.4.1", "assetver": "19"}, validate_game_version)
    _live(cdn, "6.4.1")
    _publish(cdn, "6.4.0", 26)

    result = _fetch(_config(GAME_VERSION_JSON_CACHE_PATH=cache))

    assert result.game_version_json[CDN_APP_VERSION_KEY] == "6.4.0"


def test_download_urls_use_the_resolved_stream_not_the_live_version():
    config = _config()
    version = {"appVersion": "6.4.1", CDN_APP_VERSION_KEY: "6.4.0"}
    bundle = {"bundleName": "a", "downloadPath": "dp", "hash": "h"}

    full = net_plan._build_full_download_list(
        config, {"a": bundle}, version, {}, None, {"appVersion", "downloadPath", "bundleName"}
    )
    incremental = net_plan._build_incremental_download_list(
        config, [bundle], version, {}, "26", None, {"appVersion", "downloadPath", "bundleName"}
    )

    assert [url for url, _ in full] == ["https://cdn.test/6.4.0/dp/a"]
    assert [url for url, _ in incremental] == ["https://cdn.test/6.4.0/dp/a"]
