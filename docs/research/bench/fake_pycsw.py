"""A stand-in pycsw STAC API and object store with injected latency.

    FAKE_DATA_DIR=... FAKE_SCENARIO=few|many FAKE_SEARCH_MS=100 FAKE_DATA_MS=30 \\
    FAKE_PAGE_SIZE=100 uvicorn fake_pycsw:app --port 8765 --workers 4

- `GET /stac/search` sleeps FAKE_SEARCH_MS per page and pages FAKE_PAGE_SIZE
  items at a time with `rel=next` offset links, like pycsw does.
- `GET /data/{name}` serves the COGs with HTTP range support and sleeps
  FAKE_DATA_MS per request (a stand-in for object-store first-byte latency).

The sleeps are `asyncio.sleep`, so this server is not the bottleneck it
simulates.
"""

import asyncio
import json
import os
from functools import lru_cache
from pathlib import Path

from pyproj import Transformer
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

DATA_DIR = Path(os.environ["FAKE_DATA_DIR"])
SCENARIO = os.environ.get("FAKE_SCENARIO", "few")
SEARCH_S = float(os.environ.get("FAKE_SEARCH_MS", "100")) / 1000
DATA_S = float(os.environ.get("FAKE_DATA_MS", "30")) / 1000
PAGE_SIZE = int(os.environ.get("FAKE_PAGE_SIZE", "100"))

LAYOUT = json.loads((DATA_DIR / "layout.json").read_text())
TO_WGS84 = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)


def _items(base: str):
    items = []
    for entry in LAYOUT[SCENARIO]:
        xmin, ymin, xmax, ymax = entry["bounds_3857"]
        w, s = TO_WGS84.transform(xmin, ymin)
        e, n = TO_WGS84.transform(xmax, ymax)
        items.append(
            {
                "type": "Feature",
                "stac_version": "1.0.0",
                "id": entry["name"],
                "bbox": [w, s, e, n],
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]],
                },
                "properties": {"datetime": "2024-01-01T00:00:00Z"},
                "assets": {
                    "data": {
                        "href": f"{base}/data/{entry['name']}",
                        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                    }
                },
            }
        )
    return items


async def landing(request: Request):
    return JSONResponse({"id": "fake-pycsw", "links": []})


async def search(request: Request):
    await asyncio.sleep(SEARCH_S)
    base = str(request.base_url).rstrip("/")
    items = _items(base)
    if bbox := request.query_params.get("bbox"):
        w, s, e, n = (float(v) for v in bbox.split(","))
        items = [
            i
            for i in items
            if i["bbox"][0] < e
            and i["bbox"][2] > w
            and i["bbox"][1] < n
            and i["bbox"][3] > s
        ]
    offset = int(request.query_params.get("offset", 0))
    limit = int(request.query_params.get("limit", PAGE_SIZE))
    size = min(limit, PAGE_SIZE)
    page = items[offset : offset + size]

    links = []
    if offset + size < len(items):
        params = dict(request.query_params)
        params["offset"] = str(offset + size)
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        links.append({"rel": "next", "href": f"{base}/stac/search?{qs}"})

    return JSONResponse(
        {
            "type": "FeatureCollection",
            "features": page,
            "numberMatched": len(items),
            "links": links,
        }
    )


@lru_cache(maxsize=64)
def _blob(name: str) -> bytes:
    return (DATA_DIR / name).read_bytes()


async def data(request: Request):
    await asyncio.sleep(DATA_S)
    blob = _blob(request.path_params["name"])
    size = len(blob)
    rng = request.headers.get("range")
    if request.method == "HEAD" or not rng:
        return Response(
            b"" if request.method == "HEAD" else blob,
            headers={"Accept-Ranges": "bytes", "Content-Length": str(size)},
            media_type="image/tiff",
        )

    # single "bytes=a-b" range is all GDAL and obstore ask for here
    start_s, end_s = rng.split("=", 1)[1].split(",")[0].split("-")
    start = int(start_s)
    end = min(int(end_s) if end_s else size - 1, size - 1)
    return Response(
        blob[start : end + 1],
        status_code=206,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{size}",
        },
        media_type="image/tiff",
    )


app = Starlette(
    routes=[
        Route("/stac", landing),
        Route("/stac/search", search),
        Route("/data/{name}", data, methods=["GET", "HEAD"]),
    ]
)
