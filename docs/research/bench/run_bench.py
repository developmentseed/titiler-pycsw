"""Compare TITILER_PYCSW_SEARCH_MODE=sync vs async under concurrent tile load.

    uv run --extra uvicorn python docs/research/bench/make_cogs.py /tmp/cogs
    uv run --extra uvicorn python docs/research/bench/run_bench.py \\
        --data /tmp/cogs --out results.json

Starts `fake_pycsw.py` (catalogue + range-serving COG store, with injected
latency) and then titiler-pycsw once per mode, all on localhost, and fires
tile requests at fixed concurrency. Every request is cold: the search cache is
disabled and GDAL's /vsicurl/ cache is bypassed for the fake store, so each
tile pays its search and its range reads.

This measures how the two request paths schedule work. It does not measure
pycsw, Elasticsearch, S3 or real network behaviour.
"""

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).parent
FAKE_PORT = 8765
TILER_PORT = 8766

SCENARIOS = {
    # 1 COG, catalogue answers in one page
    "few": {"FAKE_SCENARIO": "few", "FAKE_PAGE_SIZE": "100"},
    # 16 COGs, catalogue pages 5 at a time (4 sequential pages), like pycsw caps
    "many": {"FAKE_SCENARIO": "many", "FAKE_PAGE_SIZE": "5"},
    # 1 COG plus TITILER_PYCSW_ALT_SEARCH_CRS: a second search per request
    "few+alt_crs": {
        "FAKE_SCENARIO": "few",
        "FAKE_PAGE_SIZE": "100",
        "_ALT_CRS": "EPSG:3857",
    },
    # 1 COG behind a slow catalogue (500 ms per search page)
    "few+slow_search": {
        "FAKE_SCENARIO": "few",
        "FAKE_PAGE_SIZE": "100",
        "FAKE_SEARCH_MS": "500",
    },
}


def wait_ready(url: str, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{url} did not come up")


def start(args, env) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", *args, "--log-level", "warning"],
        env={**os.environ, **env},
        stdout=subprocess.DEVNULL,
    )


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


async def load(url: str, concurrency: int, total: int):
    sem = asyncio.Semaphore(concurrency)
    latencies, errors = [], 0
    limits = httpx.Limits(max_connections=concurrency)

    async with httpx.AsyncClient(timeout=300, limits=limits) as client:

        async def one():
            nonlocal errors
            async with sem:
                t0 = time.perf_counter()
                r = await client.get(url)
                latencies.append(time.perf_counter() - t0)
                if r.status_code != 200:
                    errors += 1

        t0 = time.perf_counter()
        await asyncio.gather(*(one() for _ in range(total)))
        wall = time.perf_counter() - t0

    latencies.sort()
    return {
        "n": total,
        "rps": round(total / wall, 1),
        "p50_ms": round(1000 * statistics.median(latencies)),
        "p95_ms": round(1000 * latencies[int(0.95 * (len(latencies) - 1))]),
        "errors": errors,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--search-ms", default="100")
    ap.add_argument("--data-ms", default="30")
    ap.add_argument("--concurrency", default="1,16,64,128")
    ap.add_argument("--scenarios", default=",".join(SCENARIOS))
    ap.add_argument("--fake-workers", default="12")
    # `mode:uvicorn_workers` pairs to run for every scenario
    ap.add_argument("--modes", default="sync:1,async:1,sync:4")
    args = ap.parse_args()

    layout = json.loads((args.data / "layout.json").read_text())
    x, y, z = layout["tile"]
    levels = [int(c) for c in args.concurrency.split(",")]
    results = []

    for name in args.scenarios.split(","):
        scenario = dict(SCENARIOS[name])
        alt_crs = scenario.pop("_ALT_CRS", None)
        fake = start(
            [
                "fake_pycsw:app",
                "--app-dir",
                str(HERE),
                "--port",
                str(FAKE_PORT),
                "--workers",
                args.fake_workers,
            ],
            {
                "FAKE_DATA_DIR": str(args.data.resolve()),
                "FAKE_DATA_MS": args.data_ms,
                "FAKE_SEARCH_MS": args.search_ms,
                **scenario,
            },
        )
        try:
            wait_ready(f"http://127.0.0.1:{FAKE_PORT}/stac")
            for mode_workers in args.modes.split(","):
                mode, workers = mode_workers.split(":")
                env = {
                    "TITILER_PYCSW_STAC_API_URL": f"http://127.0.0.1:{FAKE_PORT}/stac",
                    "TITILER_PYCSW_SEARCH_MODE": mode,
                    "TITILER_PYCSW_CACHE_DISABLE": "true",
                    "TITILER_PYCSW_DEFAULT_SORTBY": "",
                    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
                    "CPL_VSIL_CURL_NON_CACHED": f"/vsicurl/http://127.0.0.1:{FAKE_PORT}",
                    "VSI_CACHE": "FALSE",
                }
                if alt_crs:
                    env["TITILER_PYCSW_ALT_SEARCH_CRS"] = alt_crs
                tiler = start(
                    [
                        "titiler.pycsw.main:app",
                        "--port",
                        str(TILER_PORT),
                        "--workers",
                        workers,
                    ],
                    env,
                )
                try:
                    wait_ready(f"http://127.0.0.1:{TILER_PORT}/healthz")
                    url = (
                        f"http://127.0.0.1:{TILER_PORT}/mosaic/tiles/WebMercatorQuad/"
                        f"{z}/{x}/{y}.png?assets=data"
                    )
                    first = httpx.get(url, timeout=60)
                    assert first.status_code == 200, (first.status_code, first.text)
                    asyncio.run(load(url, 4, 8))  # warm-up
                    for c in levels:
                        row = {
                            "scenario": name,
                            "mode": mode,
                            "workers": int(workers),
                            "concurrency": c,
                            **asyncio.run(load(url, c, max(4 * c, 32))),
                        }
                        print(json.dumps(row), flush=True)
                        results.append(row)
                finally:
                    stop(tiler)
        finally:
            stop(fake)

    args.out.write_text(
        json.dumps(
            {
                "conditions": {
                    "search_ms_per_page": args.search_ms,
                    "data_ms_per_request": args.data_ms,
                    "cpu_count": os.cpu_count(),
                    "tile": [z, x, y],
                },
                "results": results,
            },
            indent=1,
        )
    )


if __name__ == "__main__":
    main()
