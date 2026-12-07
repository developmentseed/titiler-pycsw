"""How many /vsicurl/ reads does GDAL keep in flight from a thread pool?

    # fake_pycsw.py must be serving the COGs on FAKE_URL (see run_bench.py)
    uv run python docs/research/bench/gdal_concurrency.py http://127.0.0.1:8765

Opens each "many" grid COG with rio-tiler and reads the z=10 tile part it
covers, from N threads, N in (1, 4, 16, 64). With a fixed per-request latency
at the store, perfect overlap would make wall time flat in N; the measured
effective concurrency is (requests the store saw) x latency / wall, reported
here as reads/s instead since the store does not report counts.

Run once with GDAL's /vsicurl/ caching on (default) and once with
CPL_VSIL_CURL_NON_CACHED set for the store, as run_bench.py does.
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import rasterio
from rio_tiler.io import Reader

BASE = sys.argv[1].rstrip("/")
NAMES = [f"grid_{r}_{c}.tif" for r in range(4) for c in range(4)]
TILE = (540, 367, 10)
ROUNDS = int(os.environ.get("ROUNDS", "4"))


def read(name: str) -> None:
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
        with Reader(f"{BASE}/data/{name}") as src:
            src.tile(*TILE)


def run(threads: int) -> float:
    jobs = NAMES * ROUNDS
    t0 = time.perf_counter()
    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(read, jobs))
    return len(jobs) / (time.perf_counter() - t0)


if __name__ == "__main__":
    results = {
        "non_cached": bool(os.environ.get("CPL_VSIL_CURL_NON_CACHED")),
        "reads_per_s": {},
    }
    for n in [int(t) for t in os.environ.get("THREADS", "1,4,16,64").split(",")]:
        results["reads_per_s"][n] = round(run(n), 1)
    print(json.dumps(results))
