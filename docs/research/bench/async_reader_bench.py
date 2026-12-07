"""GDAL thread pool vs rio-tiler's async GeoTIFF reader, same COGs, same store.

Needs rio-tiler>=9.1 with the `geotiff` extra (async-geotiff + obstore), which
titiler-pycsw (rio-tiler 7) does not use, so run it from a separate env:

    uv venv /tmp/venv-async && uv pip install --python /tmp/venv-async/bin/python \\
        "rio-tiler[geotiff]==9.6.0"
    # with fake_pycsw.py serving the COGs on :8765 (see run_bench.py)
    CPL_VSIL_CURL_NON_CACHED=/vsicurl/http://127.0.0.1:8765 \\
        /tmp/venv-async/bin/python async_reader_bench.py http://127.0.0.1:8765

Reads the z=10 tile from each of the 16 "many" grid COGs, ROUNDS times, at
several concurrency levels: threads for the GDAL reader, an asyncio semaphore
for the async one. Every read opens the file again (header fetch included), as
a titiler request does. Reports item reads per second and CPU use.
"""

import asyncio
import json
import os
import resource
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import rasterio
from obstore.store import HTTPStore
from rio_tiler.io import Reader as GDALReader

try:  # rio-tiler >= 10
    from rio_tiler.io.geotiff import Reader as AsyncReader
except ImportError:  # rio-tiler 9.x
    from rio_tiler.experimental.geotiff import Reader as AsyncReader

from async_geotiff import GeoTIFF

BASE = sys.argv[1].rstrip("/")
NAMES = [f"grid_{r}_{c}.tif" for r in range(4) for c in range(4)]
TILE = (540, 367, 10)
ROUNDS = int(os.environ.get("ROUNDS", "8"))
LEVELS = [int(n) for n in os.environ.get("LEVELS", "1,16,64,256").split(",")]


def cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def gdal_read(name: str) -> None:
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
        with GDALReader(f"{BASE}/data/{name}") as src:
            src.tile(*TILE)


def run_gdal(threads: int) -> dict:
    jobs = NAMES * (ROUNDS if threads > 1 else 1)
    c0, t0 = cpu_seconds(), time.perf_counter()
    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(gdal_read, jobs))
    wall = time.perf_counter() - t0
    return {
        "reads_per_s": round(len(jobs) / wall, 1),
        "cpu_pct": round(100 * (cpu_seconds() - c0) / wall),
    }


async def run_async(concurrency: int) -> dict:
    store = HTTPStore.from_url(f"{BASE}/data", client_options={"allow_http": True})
    sem = asyncio.Semaphore(concurrency)

    async def read(name: str) -> None:
        async with sem:
            geotiff = await GeoTIFF.open(name, store=store)
            async with AsyncReader(geotiff) as src:
                await src.tile(*TILE)

    jobs = NAMES * (ROUNDS if concurrency > 1 else 1)
    c0, t0 = cpu_seconds(), time.perf_counter()
    await asyncio.gather(*(read(n) for n in jobs))
    wall = time.perf_counter() - t0
    return {
        "reads_per_s": round(len(jobs) / wall, 1),
        "cpu_pct": round(100 * (cpu_seconds() - c0) / wall),
    }


if __name__ == "__main__":
    out = {"gdal_threads": {}, "async_geotiff": {}}
    for n in LEVELS:
        out["gdal_threads"][n] = run_gdal(n)
        out["async_geotiff"][n] = asyncio.run(run_async(n))
        print(n, out["gdal_threads"][n], out["async_geotiff"][n], flush=True)
    print(json.dumps(out))
