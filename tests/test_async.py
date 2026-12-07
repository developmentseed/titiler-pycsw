"""Tests for the experimental async search path (`TITILER_PYCSW_SEARCH_MODE=async`).

No pytest-asyncio: coroutines are driven with `asyncio.run` so the dev
dependencies stay as they are.
"""

import asyncio
import importlib
import json
import time
from unittest.mock import patch

import httpx
import pytest
import respx
from cachetools import TTLCache

from titiler.pycsw.backend import PyCSWBackend
from titiler.pycsw.client import (
    AsyncPyCSWSTACClient,
    PyCSWInvalidFilterError,
    PyCSWSTACClient,
    PyCSWSTACServerError,
)
from titiler.pycsw.reader import PyCSWSTACReader
from titiler.pycsw.utils import async_cached, async_retry

STAC_URL = "http://pycsw.test/stac"
COG = {"assets": "cog"}

ITEM = {
    "type": "Feature",
    "id": "scene-1",
    "bbox": [0, 0, 10, 10],
    "properties": {"datetime": "2021-01-01T00:00:00Z"},
    "assets": {"cog": {"href": "s3://bucket/scene-1.tif"}},
}

PROJECTED_ITEM = {
    "type": "Feature",
    "id": "proj-1",
    "bbox": [368221.6, 4184874.9, 385110.7, 4195264.4],
    "properties": {"proj:code": "EPSG:2100"},
    "assets": {"sme": {"href": "https://host/sme.tif"}},
}


def _fc(*features, links=None):
    body = {"type": "FeatureCollection", "features": list(features)}
    if links:
        body["links"] = links
    return body


@pytest.fixture(autouse=True)
def _clear_caches():
    """Module-level TTL caches would leak results between tests."""
    caches = [
        PyCSWSTACClient.queryables.cache,
        AsyncPyCSWSTACClient.queryables.cache,
        PyCSWBackend.get_assets.cache,
        PyCSWBackend.aget_assets.cache,
    ]
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


# --- client parity -----------------------------------------------------------


@respx.mock
def test_async_search_sends_the_same_get_request_as_sync():
    route = respx.get(f"{STAC_URL}/search").mock(
        return_value=httpx.Response(200, json=_fc(ITEM))
    )
    kwargs = {
        "bbox": (0, 0, 10, 10),
        "collections": ["c"],
        "sortby": "-datetime",
        "limit": 50,
    }

    PyCSWSTACClient(STAC_URL, client=httpx.Client()).search(**kwargs)

    async def run():
        client = AsyncPyCSWSTACClient(STAC_URL, client=httpx.AsyncClient())
        return await client.search(**kwargs)

    features = asyncio.run(run())

    assert [f["id"] for f in features] == ["scene-1"]
    sync_url, async_url = (str(c.request.url) for c in route.calls)
    assert sync_url == async_url


@respx.mock
def test_async_search_posts_filter_and_validates_it():
    respx.get(f"{STAC_URL}/queryables").mock(
        return_value=httpx.Response(200, json={"properties": {"cloudcover": {}}})
    )
    route = respx.post(f"{STAC_URL}/search").mock(
        return_value=httpx.Response(200, json=_fc(ITEM))
    )
    cql2 = {"op": "<", "args": [{"property": "cloudcover"}, 20]}

    async def run():
        client = AsyncPyCSWSTACClient(STAC_URL, client=httpx.AsyncClient())
        await client.search(bbox=(0, 0, 1, 1), filter=cql2)
        with pytest.raises(PyCSWInvalidFilterError, match="cloudcover"):
            await client.search(
                filter={"op": "<", "args": [{"property": "eo:cloud_cover"}, 20]}
            )

    asyncio.run(run())

    assert json.loads(route.calls.last.request.content)["filter"] == cql2


@respx.mock
def test_async_search_follows_next_and_honours_max_pages():
    page = {"n": 0}

    def handler(request):
        page["n"] += 1
        n = page["n"]
        return httpx.Response(
            200,
            json=_fc(
                {**ITEM, "id": f"item-{n}"},
                links=[{"rel": "next", "href": f"{STAC_URL}/search?offset={n}"}],
            ),
        )

    route = respx.get(f"{STAC_URL}/search").mock(side_effect=handler)

    async def run():
        client = AsyncPyCSWSTACClient(STAC_URL, client=httpx.AsyncClient(), max_pages=3)
        return await client.search(limit=100)

    features = asyncio.run(run())

    assert [f["id"] for f in features] == ["item-1", "item-2", "item-3"]
    assert route.call_count == 3


@respx.mock
def test_async_search_raises_server_error_on_5xx():
    respx.get(f"{STAC_URL}/search").mock(return_value=httpx.Response(503))

    async def run():
        client = AsyncPyCSWSTACClient(STAC_URL, client=httpx.AsyncClient())
        await client.search(limit=1)

    with pytest.raises(PyCSWSTACServerError):
        asyncio.run(run())


# --- async helpers -----------------------------------------------------------


def test_async_cached_shares_one_inflight_call():
    """Concurrent identical searches cost one round trip, not one each."""
    calls = []

    @async_cached(TTLCache(maxsize=8, ttl=60), key=lambda x: x)
    async def slow(x):
        calls.append(x)
        await asyncio.sleep(0.01)
        return x * 2

    async def run():
        return await asyncio.gather(*(slow(1) for _ in range(5)), slow(2))

    assert asyncio.run(run()) == [2, 2, 2, 2, 2, 4]
    assert calls == [1, 2]


def test_async_cached_does_not_cache_failures_and_tolerates_zero_size():
    attempts = []

    @async_cached(TTLCache(maxsize=0, ttl=60), key=lambda: "k")
    async def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("boom")
        return "ok"

    with pytest.raises(ValueError):
        asyncio.run(flaky())
    assert asyncio.run(flaky()) == "ok"
    # a zero-size cache keeps nothing, so a third call runs again
    assert asyncio.run(flaky()) == "ok"
    assert len(attempts) == 3


def test_async_retry_retries_then_gives_up():
    attempts = []

    @async_retry(tries=2, exceptions=(KeyError,))
    async def always_fails():
        attempts.append(1)
        raise KeyError("x")

    with pytest.raises(KeyError):
        asyncio.run(always_fails())
    assert len(attempts) == 3


# --- backend -----------------------------------------------------------------


def test_backend_runs_the_alt_crs_search_concurrently():
    """The two searches overlap, so alt_crs costs ~one round trip, not two."""
    delay = 0.2
    seen = []

    async def handler(request):
        bbox = [float(v) for v in request.url.params["bbox"].split(",")]
        seen.append(bbox)
        await asyncio.sleep(delay)
        projected = abs(bbox[0]) > 1000
        return httpx.Response(
            200,
            json=_fc(PROJECTED_ITEM if projected else {**ITEM, "id": "wgs-1"}),
        )

    async def run():
        aclient = AsyncPyCSWSTACClient(
            STAC_URL, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        backend = PyCSWBackend(
            client=PyCSWSTACClient(STAC_URL),
            async_client=aclient,
            alt_search_crs="EPSG:2100",
        )
        start = time.perf_counter()
        found = await backend.aget_assets(23.70, 37.90, 23.75, 37.95, limit=10)
        return found, time.perf_counter() - start

    found, elapsed = asyncio.run(run())

    assert [i["id"] for i in found] == ["wgs-1", "proj-1"]
    assert len(seen) == 2
    assert elapsed < 1.5 * delay, elapsed


def test_backend_tile_uses_prefetched_assets_without_searching():
    """`mosaic_assets` lets the read run without a second, blocking search."""

    def explode(*args, **kwargs):
        raise AssertionError("tile() searched although assets were given")

    backend = PyCSWBackend(client=PyCSWSTACClient(STAC_URL))
    with (
        patch.object(PyCSWBackend, "get_assets", explode),
        patch.object(PyCSWSTACReader, "tile", lambda self, *a, **k: _fake_image()),
    ):
        image, used = backend.tile(
            2318, 1580, 12, mosaic_assets=[ITEM], assets=["cog"], threads=0
        )

    assert [i["id"] for i in used] == ["scene-1"]


# --- app ---------------------------------------------------------------------


def _fake_image():
    import numpy
    from rio_tiler.constants import WGS84_CRS
    from rio_tiler.models import ImageData

    return ImageData(
        numpy.ma.MaskedArray(numpy.zeros((1, 256, 256), dtype="uint8")),
        crs=WGS84_CRS,
        bounds=(0, 0, 10, 10),
    )


@pytest.fixture
def async_app(monkeypatch):
    monkeypatch.setenv("TITILER_PYCSW_STAC_API_URL", STAC_URL)
    monkeypatch.setenv("TITILER_PYCSW_SEARCH_MODE", "async")

    import titiler.pycsw.main as main_mod

    importlib.reload(main_mod)
    yield main_mod.app

    monkeypatch.delenv("TITILER_PYCSW_SEARCH_MODE")
    importlib.reload(main_mod)


@respx.mock
def test_async_app_tile_searches_once_on_the_event_loop(async_app):
    from starlette.testclient import TestClient

    route = respx.get(f"{STAC_URL}/search").mock(
        return_value=httpx.Response(200, json=_fc(ITEM))
    )

    with (
        TestClient(async_app) as client,
        patch.object(PyCSWSTACReader, "tile", lambda self, *a, **k: _fake_image()),
        patch.object(
            PyCSWBackend, "get_assets", side_effect=AssertionError("blocking search")
        ),
    ):
        assert isinstance(async_app.state.pycsw_async_client, AsyncPyCSWSTACClient)
        r = client.get(
            "/mosaic/tiles/WebMercatorQuad/12/2048/2047.png",
            params={"assets": "cog"},
        )

    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert route.call_count == 1


@respx.mock
def test_async_app_empty_and_error_responses_match_sync(async_app):
    from starlette.testclient import TestClient

    with TestClient(async_app, raise_server_exceptions=False) as client:
        respx.get(f"{STAC_URL}/search").mock(
            return_value=httpx.Response(200, json=_fc())
        )
        assert client.get("/mosaic/bbox/0,0,1,1.png", params=COG).status_code == 204
        r = client.post(
            "/mosaic/feature.png",
            params=COG,
            json={
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
                },
            },
        )
        assert r.status_code == 204, r.text
        assert client.get("/mosaic/point/0.5,0.5", params=COG).status_code == 204

        respx.get(f"{STAC_URL}/search").mock(return_value=httpx.Response(400))
        assert client.get("/mosaic/bbox/11,11,12,12.png", params=COG).status_code == 400

        respx.get(f"{STAC_URL}/search").mock(return_value=httpx.Response(500))
        assert client.get("/mosaic/bbox/13,13,14,14.png", params=COG).status_code == 502


@respx.mock
def test_sync_app_has_no_async_client(monkeypatch):
    """The default stays the synchronous path."""
    from starlette.testclient import TestClient

    monkeypatch.setenv("TITILER_PYCSW_STAC_API_URL", STAC_URL)
    monkeypatch.delenv("TITILER_PYCSW_SEARCH_MODE", raising=False)

    import titiler.pycsw.main as main_mod

    importlib.reload(main_mod)
    with TestClient(main_mod.app):
        assert getattr(main_mod.app.state, "pycsw_async_client", None) is None
