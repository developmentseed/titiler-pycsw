# Async request handling for titiler-stacapi / titiler-pycsw: findings

Spike for the "initial exploration of enhancing titiler-stacapi with sync/async
request options" in [EOEPCA/data-access#224][eoepca-224]. Branch
`spike/async-io`, December 2026.

**Status:** research spike. The code on this branch is a prototype behind a
default-off setting. Nothing here has been proposed upstream.

## Summary

- **Reading the data costs more than the catalogue search does.** In the
  synthetic benchmark (§5.1), a tile with a 100 ms catalogue search spent 300
  to 600 ms in COG reads. Moving the search onto the event loop (the
  prototype) left latency and throughput within noise of sync, for both the
  few-big-items and many-small-items workloads. It helped in two cases only:
  - with `alt_crs`, where the two searches now overlap: single-tile latency
    went from 553 to 408 ms, and throughput at c=64 rose 22%;
  - with a 500 ms catalogue: throughput at c=64 rose 12%.

  A second uvicorn worker process gave more than either: 2.1x on many small
  items.
- **Concurrent reads are limited inside one Python process, not by the number
  of threads.** With GDAL's `/vsicurl/` cache bypassed, cold reads from a
  thread pool scaled almost linearly up to 16 threads, then flattened at about
  50-75 reads/s. More threads added nothing (§5.3). rio-tiler's **async**
  GeoTIFF reader (async-geotiff + obstore) did the same cold reads at
  **2.5-3.7x** the rate: ~190 reads/s, with 3-4 round trips per read instead of
  ~9. So for the many-small-items workload, async *reads* are what moves the
  needle; async *search* does not. This is synthetic (localhost, 30 ms
  injected latency, pixel equivalence not checked), but it supports the
  maintainer's long-term direction.
- **The async ecosystem is further along than the July 2026 discussion
  assumed.** rio-tiler 9.1 (June 2026) added `AsyncBaseBackend`,
  `async_mosaic_reader`, `AsyncMultiBaseReader` and an async GeoTIFF reader
  built on async-geotiff + obstore. rio-tiler 10.0.0a1 (27 Nov 2026) moved them
  out of `experimental`. rustac now has an async `ApiClient` with `search`,
  `get_collection` and `get_collections`. **titiler** itself has no async
  factory: every data endpoint is a plain `def`. That is the real blocker for
  an "async option" in titiler-stacapi, which builds its collection endpoints
  on `titiler.mosaic.factory.MosaicTilerFactory`.
- **Recommended first upstream step** (§6): make the existing *sync* path
  cheaper. Stop listing every collection on each KVP WMTS/WMS
  `GetTile`/`GetMap`, and document the concurrency and paging knobs and
  multi-process deployment. HTTP session reuse for STAC searches is drafted as
  a patch, but my one measurement against a public API did not show a median
  win, so it needs measuring before it is proposed. The async work belongs in
  titiler first (an async-capable mosaic factory over rio-tiler's
  `AsyncBaseBackend`), followed by an async-geotiff reader path. That is the
  maintainer's "super long" goal, and its building blocks now exist.
- **titiler-pycsw** should not take a hard dependency on titiler-stacapi's
  backend. The two share almost no code: pycsw needs its own pagination,
  queryables check and alt-CRS search. pycsw should track the same titiler and
  rio-tiler async primitives once they land. It also needs to catch up first:
  it pins `rio-tiler<8` / `titiler.core<0.24`, which predate every async
  primitive above.

## 1. Versions examined

| Project | Version / commit | Notes |
|---|---|---|
| titiler-pycsw | `origin/main` fa0ce29 (v0.1.0) | rio-tiler 7.9.6, titiler 0.23.1, httpx 0.28 (from `uv.lock`) |
| titiler-stacapi | e6e412d (v2.3.0, 2026-11-26) | locks rio-tiler 9.4.4, titiler 2.4.1, pystac-client 0.9.1 |
| titiler | 89c6bc7 (2.5.x, 2026-12-07) | |
| rio-tiler | cf5d1a9 (10.0.0b1+, 2026-12-07); PyPI latest 9.6.0 | |
| async-tiff / async-geotiff / obstore | 0.7.2 / 0.5.1 (alpha classifier) / 0.12.1 | PyPI |
| rustac | 0.9.19 | async `search`, `ApiClient` (from the wheel's `rustac.pyi`) |

Third-party repos were cloned read-only into a scratch directory. titiler-stacapi's
test suite was run in an isolated venv there (97 passed before the patch).

## 2. Where the blocking I/O is

### 2.1 titiler-stacapi (v2.3.0)

| What | Where | How |
|---|---|---|
| Mosaic item search | `titiler/stacapi/backend.py:117-165` `STACAPIBackend.get_assets` | pystac-client `ItemSearch(...).items_as_dicts()`. Blocking `requests`, with sequential `rel=next` paging. TTL-cached per geometry and search (`backend.py:117-127`). **A new `StacApiIO` (a new `requests.Session`) is built for every uncached call** (`backend.py:147-153`; `pystac_client/stac_api_io.py:92`), so no connection reuse, and TCP+TLS is paid again for every uncached tile. |
| Search size | `settings.py:89-93` | `items_per_page=10`, `max_items=100`: up to 10 sequential page round trips per uncached tile |
| Collection lookup | `backend.py:167-185` `_get_collection` | `Client.open` + `get_collection`, TTL-cached, new session each time |
| STAC Item endpoints | `dependencies.py:47-79` `get_stac_item` | `ItemSearch` by id, TTL-cached, new session each time |
| OGC WMTS (KVP) / WMS | `factory.py:327-349` `get_layer_from_collections`, called on **every** request at `factory.py:981` (WMTS) and `factory.py:1600` (WMS) | `Client.open` + `get_collections()` (paged) on every GetCapabilities **and GetTile/GetMap**. Only the per-collection layer parsing is cached (`factory.py:166`). The REST `WMTS_getTile` (`factory.py:1193`) does not do this |
| COG reads | rio-tiler `mosaic_reader` via titiler's `MosaicTilerFactory` (`main.py:163-181`) and `OGCEndpointsFactory.get_tile` (`factory.py:546-560`) | `threads=MOSAIC_THREADS` (`factory.py:75`, env `MOSAIC_CONCURRENCY`, default `RIO_TILER_MAX_THREADS` = 5 x CPU count). rio-tiler opens a `ThreadPoolExecutor` per chunk of `threads` assets (`rio_tiler/tasks.py:48-61`, `rio_tiler/mosaic/reader.py:81-90`) and stops after a chunk once the pixel selection is done |
| Health check | `main.py:409-415` | module-level `httpx2.get` per call |
| Endpoint style | all data endpoints are `def`: `factory.py:938,1193,1537`, `main.py:255,367,410`; titiler's own factories are also `def` (`titiler/mosaic/factory.py:580,706,905,1062,1161`; `titiler/core/factory.py:405,865,1147`; only the TMS endpoints are `async def`, `titiler/core/factory.py:1790,1859`) | Starlette runs each one in the AnyIO threadpool, which defaults to **40** tokens (`anyio/_backends/_asyncio.py:3162`) |

### 2.2 titiler-pycsw (`origin/main`, before this branch)

| What | Where | How |
|---|---|---|
| Item search | `client.py:149-310` `PyCSWSTACClient` | one shared `httpx.Client` from the app lifespan (`main.py:26-42`), so connections are already reused. Sequential `rel=next` paging bounded by `MAX_PAGES` (`client.py:259-293`) |
| Queryables | `client.py:178-192` | TTL-cached `GET /queryables`, only when a `filter` is sent |
| Asset lookup | `backend.py:149-192` `get_assets` | TTL-cached and retried. With `ALT_SEARCH_CRS`, the second search runs **after** the first (`backend.py:187-188, 194-229`): two sequential round trips |
| COG reads | `backend.py:257-266` (tile), `296` (point), `332-339`, `383-390` | rio-tiler 7 `mosaic_reader` / `create_tasks` with `threads=MOSAIC_THREADS` |
| Endpoint style | `factory.py:104,193,267,322,403`: all `def` | one AnyIO worker per request, held for the search **and** the read and render |

## 3. What "sync/async request options" could mean

| Option | What it buys | State today | Cost |
|---|---|---|---|
| A. Reuse HTTP sessions for STAC calls (sync) | no handshake per uncached search, in theory | trivial in titiler-stacapi; titiler-pycsw already does it | very small (patch in §7). The benefit was not shown in §5.4 |
| B. Async STAC search on the event loop (`httpx.AsyncClient`, or rustac's async `ApiClient`) with reads offloaded to the threadpool | an AnyIO worker is not held while the catalogue answers; independent searches (alt-CRS, extra pages) can overlap | prototyped here for pycsw (§4). In titiler-stacapi it needs endpoints that `await`, which `titiler.mosaic.MosaicTilerFactory` does not have | medium: own the endpoints or change titiler |
| C. Concurrent asset reads | | **already there**: rio-tiler thread pool | none |
| D. Pure-async reads: rio-tiler `AsyncBaseBackend` + `async_mosaic_reader` + `rio_tiler.io.geotiff.Reader` (async-geotiff + obstore) | no GDAL `/vsicurl/` threads; Rust I/O outside the GIL; cancel remaining reads when the mosaic is full | rio-tiler 9.1+ (`rio_tiler/mosaic/backend.py:290`, `rio_tiler/mosaic/reader.py:284`, `rio_tiler/io/geotiff.py:57`). async-geotiff is alpha; COG/GeoTIFF only (no VRT, NetCDF or other GDAL formats); warping still in Python/numpy (offloaded to a thread since rio-tiler PR #1027). Needs titiler async factories | large; the "super long" goal |
| E. More processes (`uvicorn --workers N` / gunicorn) | sidesteps the per-process ceiling in §5.3 | available now | configuration only |

### 3.1 Upstream issues and PRs that touch this

- titiler: [#5 "make it async"][t5] (closed 2020), [#8 "Async"][t8] (merged
  2020), [#65][t65] and [#78 "Use normal def to declare routes if no async code
  is called"][t78] (2020: the move *to* sync `def`), [#154 "[WIP] add
  AsyncReader support"][t154] (closed 2021), [#186 "gdal_config option doesn't
  work for threaded readers"][t186] (**open since 2021**; relevant because
  `rasterio.Env` in the endpoint does not follow reads into rio-tiler's pool
  threads). No open titiler issue or PR for async factories was found.
- rio-tiler: [#264][r264] / [#507][r507] (the old `AsyncBaseReader`, removed
  2022); [#853 "Towards integration of async-geotiff"][r853] (closed 2026-03);
  [#876][r876], [#877][r877], [#915][r915]; [#953 perf
  `async_mosaic_reader`][r953]; [#1027 offload blocking warp to a thread in
  async readers][r1027]; [#1080][r1080] / [#1085][r1085] (move the geotiff, zarr
  and async STAC readers out of `experimental`, merged 2026-11-27 for 10.0).
- titiler-stacapi: [#83 "Feat: Switch to rustac"][s83] (open). Its blocker
  [rustac-py#297][rp297] (`get_collection(s)`) is closed. [rustac-py#327][rp327]
  (pgstac URI in `ApiClient`) is open, and is about bypassing the HTTP API, not
  about async. A search for "async" in titiler-stacapi turns up only
  dependabot PRs.
- EOEPCA: [data-access#223][eoepca-223] (the maintainer quote: "most of the
  performances drawback won't be the HTTP call to the API but still the data
  reading … async-tiff and zarr-python … pure async lib") and
  [#224][eoepca-224].
- Not checked: GitHub Discussions (no read-only CLI search for them).

## 4. Prototype in this repo (`TITILER_PYCSW_SEARCH_MODE`)

Default `sync`. With `TITILER_PYCSW_SEARCH_MODE=async`:

- `main.py` also creates an `httpx.AsyncClient` and an `AsyncPyCSWSTACClient`
  (`client.py`). The request building, pagination and error mapping are a
  sans-IO core shared with the sync client: `_PyCSWSTACClientBase._paginate`
  is a generator that yields page requests and receives payloads, so the two
  transports do not duplicate logic.
- The image endpoints (`tile`, `point`, `bbox`, `feature`) are now `async
  def`. They `await backend.aassets_for_*()` (TTL-cached with single-flight,
  retried, with the alt-CRS search sent **concurrently**), then run read and
  render in one `run_in_threadpool` call, passing the result through the new
  `mosaic_assets=` argument so the backend does not search again.
- In `sync` mode the same `async def` endpoint runs search, read and render in
  one `run_in_threadpool` call, which is what a plain `def` endpoint does.
- New helpers: `utils.async_retry`, and `utils.async_cached`. The latter is
  needed because `cachetools.cached` on a coroutine function caches the
  coroutine object, which can only be awaited once.
- Tests: `tests/test_async.py` (12 tests: client parity, pagination, errors,
  single-flight cache, concurrent alt-CRS search, app in async mode).

Caveats:

- The search cache is per process, and per mode: sync and async use separate
  caches.
- `async_cached` keeps in-flight tasks per event loop. That is fine under
  uvicorn and does not apply to a cross-loop setup.
- `tilejson` and `/healthz` stay sync. The health check uses the sync client
  even in async mode.
- Not exercised against a real pycsw. The docker stack was out of scope.

## 5. Where the time goes: micro-benchmarks

Scripts in `docs/research/bench/`. Everything runs on localhost:

- `fake_pycsw.py` stands in for pycsw: `/stac/search` sleeps a fixed time per
  page and pages like pycsw does.
- The same server serves the COGs over HTTP range requests, sleeping a fixed
  time per request as a stand-in for object-store first-byte latency.
- Every request is cold: `TITILER_PYCSW_CACHE_DISABLE=true`, and
  `CPL_VSIL_CURL_NON_CACHED` is set for the fake store.

**Conditions:**

- 16-vCPU WSL2 host (Linux 6.18), Python 3.13, GDAL 3.12.2.
- 100 ms per search page and 30 ms per data request unless stated otherwise.
- The fake server runs with 12 uvicorn workers; the tiler with 1 worker unless
  stated.
- The host was **shared with another agent's benchmark** (a titiler-pycsw
  process at ~120% CPU). Absolute numbers are noisy. Compare rows within a
  table, not across runs.
- This measures how the request paths schedule work. It does not measure
  pycsw, Elasticsearch, S3 or real networks.

Raw data: `docs/research/bench/results-2026-12-07.json`. Re-render it with
`python docs/research/bench/report.py <file>`.

### 5.1 Sync vs async search mode, end to end (`run_bench.py`)

Tile z=10/540/367. "few" is 1 COG (4096 px) per tile. "many" is 16 COGs
(512 px each) per tile, with the catalogue paging 5 items at a time, so 4
sequential pages. Throughput is in tiles/s.

| scenario | concurrency | sync, 1 worker: tiles/s (p50 / p95 ms) | async, 1 worker | sync, 4 workers |
|---|---|---|---|---|
| few | 1 | 2.4 (408 / 415) | 2.4 (411 / 419) | 2.4 (409 / 415) |
| few | 16 | 20.2 (701 / 950) | 18.3 (849 / 959) | 22.6 (674 / 859) |
| few | 64 | 22.1 (2600 / 4009) | 24.9 (2427 / 3422) | 28.4 (2117 / 3398) |
| many | 1 | 1.0 (1001 / 1028) | 1.0 (1007 / 1024) | 1.0 (999 / 1020) |
| many | 16 | 2.8 (5868 / 7080) | 2.3 (6888 / 8732) | 4.4 (3760 / 5174) |
| many | 64 | 2.7 (21854 / 32606) | 2.5 (24606 / 31153) | 5.9 (3609 / 21761) |
| few + alt_crs | 1 | 1.8 (553 / 557) | **2.4 (408 / 413)** | 1.8 (555 / 559) |
| few + alt_crs | 16 | 18.7 (792 / 1005) | 20.4 (756 / 856) | 16.8 (956 / 1059) |
| few + alt_crs | 64 | 20.0 (2994 / 4087) | **24.4 (2475 / 2828)** | 33.3 (1784 / 3450) |
| few + slow search (500 ms) | 1 | 1.2 (808 / 812) | 1.2 (808 / 813) | 1.2 (808 / 816) |
| few + slow search (500 ms) | 16 | 13.6 (1171 / 1271) | 13.0 (1189 / 1349) | 15.6 (972 / 1119) |
| few + slow search (500 ms) | 64 | 18.9 (3030 / 4316) | 21.1 (2832 / 3268) | 26.8 (2181 / 4352) |

How to read it:

- **Single request.** The tile costs search plus reads. Async mode changes
  nothing, except with `alt_crs`, where the two searches overlap. That saves
  one search round trip: 553 ms to 408 ms.
- **Under load, a single search per tile.** Async mode is within run-to-run
  noise of sync, in both directions. The reads, not the threadpool, are the
  limit.
- **Under load, alt-CRS or a slow catalogue.** Async mode gives +10-20%
  throughput and a lower p95 at c=64. This is the only place the prototype
  pays off, and it is smaller than what a second process gives.
- **Many small items.** Throughput stops at about 2.5-2.8 tiles/s in one
  process whatever the mode: the 16 items x 16 tiles are reads, not searches.
  4 processes give 2.1x, which is still well short of 4x. The 4-worker "few"
  rows also scale poorly. Something shared (the host, which another agent was
  using, or the fake store) was likely limiting too. Not resolved.

### 5.2 When would async search pay?

The search has to hold a threadpool worker for a significant share of the
request, and concurrency has to be high enough that the 40 AnyIO tokens run
out. The alt-CRS search is a special case: it is a second, independent round
trip that async overlaps for free. A sync implementation could also overlap it
with one extra thread, at no async cost. With a 100 ms catalogue and reads
costing 300 ms or more per tile, neither condition held.

### 5.3 The per-process read ceiling (`gdal_concurrency.py`, `async_reader_bench.py`)

Cold reads of the 16 grid COGs at the z=10 tile, outside titiler, from the
same fake store (30 ms per request, 12 server workers, no GDAL `/vsicurl/`
cache):

| concurrency | rio-tiler `Reader` (GDAL), threads: reads/s (process CPU %) | same, GDAL tuned* | rio-tiler 9.6 async `geotiff.Reader` (async-geotiff 0.5.1 + obstore), asyncio |
|---|---|---|---|
| 1 | 3.6 (3%) | 5.2 | 9.5 (7%) |
| 16 | 53.8 (38%) | 74.9 | 125.1 (85%) |
| 64 | 51.3 (56%) | 59.0 | 188.4 (129%) |
| 256 | 47.9 (82%) | n/a | 190.6 (132%) |

\* `CPL_VSIL_CURL_USE_HEAD=NO`, `GDAL_INGESTED_BYTES_AT_OPEN=32768` (the same
prefetch as async-geotiff), `GDAL_HTTP_MERGE_CONSECUTIVE_RANGES=YES`.

- One cold GDAL read is about 9 sequential round trips (278 ms at 30 ms each).
  Counting the fake store's access log during titiler load gave ~41 HEAD and
  ~20 range GETs per 16-item tile. The async reader needs about 3-4 (~105 ms).
- GDAL reads from threads scale almost linearly up to 16, then **stop at about
  50-75 reads/s**. More threads add nothing and burn more CPU. A separate run
  showed 81% CPU at 64 threads. I did not identify which lock or GIL
  interaction causes the ceiling (unverified).
- The async reader reached 2.5-3.7x the reads/s at the same concurrency, at
  higher but still sub-2-core CPU. Its decode is in Rust and its warp is
  offloaded to threads.
- Caveats:
  - The two readers are not guaranteed to pick the same overview or produce
    identical pixels. Not compared.
  - async-geotiff only reads GeoTIFF/COG.
  - With GDAL's cache *on* and repeated reads of the same files, GDAL reached
    ~180-340 reads/s in a separate run. Real tile traffic sits somewhere
    between cold and warm.
  - Real S3 latency and behaviour differ from a localhost sleep.

This is the strongest evidence in the spike. **Async *reads* can move the
many-small-items workload; async *search* cannot.** That matches the
maintainer's direction (async-tiff/async-geotiff instead of rasterio for
reads).

### 5.4 Session reuse against a public STAC API (`session_reuse.py`)

Sequential pystac-client `ItemSearch` calls (1 item each) to
`https://earth-search.aws.element84.com/v1`. A fresh `StacApiIO` per search
was interleaved with one reused `StacApiIO`, in alternating order, 30 pairs per
run, over 4 runs (GET and POST):

| | median ms | min ms |
|---|---|---|
| fresh session per search | 223-236 | 206-212 |
| reused session | 280-287 | 157-166 |

The reused connection saves the handshake at the minimum (~45-50 ms). Its
median, however, was consistently ~50 ms *worse*. I did not find out why: it
could be load-balancer stickiness, keep-alive behaviour at the CDN, or
something in urllib3. So the patch in §7 is not shown to help, at least
against this API.

## 6. Recommendation

### 6.1 Scoped first step upstream (titiler-stacapi)

1. **Reusing `StacApiIO` sessions for item searches** (thread-local, keyed by
   forwarded headers) is drafted as a patch:
   `docs/research/patches/0001-perf-reuse-StacApiIO-sessions-for-STAC-searches.patch`.
   Its tests pass in an isolated venv (99 passed). **Do not propose it yet.**
   Against earth-search it saved the handshake at the minimum, but its median
   was *worse* (§5.4), and I did not find out why. Measure it against the
   catalogue it would actually serve first.
2. **Cache or share the collections listing** used by KVP WMTS/WMS
   (`factory.py:981,1600`). Today every `GetTile`/`GetMap` costs
   `Client.open` plus a paged `/collections` walk before any search. The
   comment explains it is uncached because it depends on forwarded
   credentials. A short TTL keyed by the forwarded headers would keep that
   property. Not prototyped.
3. **Document the knobs that already exist**: `MOSAIC_CONCURRENCY`,
   `TITILER_STACAPI_ITEMS_PER_PAGE` / `MAX_ITEMS` (10 pages per uncached tile
   by default), the GDAL `/vsicurl/` cache settings, and running more than one
   worker process.
4. Only then **async**, and in titiler rather than titiler-stacapi: an
   async-capable `MosaicTilerFactory` over rio-tiler's `AsyncBaseBackend` /
   `async_mosaic_reader`. Of all the async pieces, this is the one with a
   measured payoff: §5.3 showed 2.5-3.7x cold-read throughput with the async
   GeoTIFF reader. titiler-stacapi could then ship an
   `AsyncSTACAPIBackend` with rustac's async `ApiClient` or
   `httpx2.AsyncClient`, which it already depends on, for search, and
   `rio_tiler.io.geotiff.Reader` for COG assets. An "async request option" that
   only makes the *search* async needs titiler-stacapi to own its endpoints,
   and the benchmark suggests it would rarely pay off.

### 6.2 Should titiler-pycsw share that code path?

- **Not the backend or client.** pycsw needs its own handling: paging that
  caps page size, the queryables check, catalogue field names, the alt-CRS
  search and relative hrefs. titiler-stacapi's `STACAPIBackend` handles none of
  these. What is worth sharing is upstream primitives: titiler's future async
  factory and rio-tiler's async backend and readers. Both projects would
  subclass those.
- **Upgrade first.** titiler-pycsw is on titiler 0.23 / rio-tiler 7. Every
  async primitive above needs rio-tiler >= 9.1 and titiler 2.x. That upgrade is
  a prerequisite and is useful in its own right.
- **The prototype's `search_mode=async`** is worth keeping only if the real
  pycsw/Elasticsearch search turns out slow (hundreds of ms, several pages) at
  high concurrency, or if `ALT_SEARCH_CRS` is used widely (§5.1-5.2).
  Otherwise it is complexity without a measured win. A cheaper middle ground
  is to keep everything sync and run the alt-CRS search in a second thread.
  That keeps the ~145 ms single-tile saving without async endpoints, but is
  not prototyped. If the direct-Elasticsearch integration in #224 lands, the
  search changes shape anyway.
- **The bigger lever for both projects is the read path**:
  - today: deploy with several worker processes, and set the GDAL `/vsicurl/`
    options (§5.3);
  - next: rio-tiler's async GeoTIFF reader behind an async mosaic factory,
    for COG assets.

## 7. titiler-stacapi patch

`docs/research/patches/0001-perf-reuse-StacApiIO-sessions-for-STAC-searches.patch`
applies to titiler-stacapi e6e412d. It adds `get_stac_io(headers)` in
`dependencies.py`: a thread-local LRU of `StacApiIO` instances keyed by the
forwarded headers. `STACAPIBackend.get_assets` and `get_stac_item` use it.
`Client.open` call sites are left alone because `Client.open` calls
`StacApiIO.update()`, which mutates the instance. The patch adds 2 tests.
Full suite: 99 passed (isolated venv, Python 3.12). Checked with ruff only:
the repo's pre-commit also runs isort and mypy, which were not run. Its
performance benefit is **not demonstrated** (§5.4).

## 8. Open questions for a human decision

1. Should the session-reuse patch be measured against the deployment's own
   STAC endpoint (pycsw behind TLS in EOEPCA dev) before it is proposed? Its
   one measurement was inconclusive or negative (§5.4).
2. Is the async-search prototype worth merging (default off), or should it
   stay a spike until real pycsw latencies are measured (docker stack / EOEPCA
   dev)?
3. Upgrade titiler-pycsw to titiler 2.x / rio-tiler 9+ (10 is in beta) before
   any further async work?
4. Upstream order: propose the WMTS/WMS collection caching to
   titiler-stacapi now, and open a titiler discussion on async
   mosaic factories separately?
5. Should the per-process read ceiling (§5.3) be confirmed on real S3 (with
   GDAL's cache on) before deciding anything about async readers?

[eoepca-223]: https://github.com/EOEPCA/data-access/issues/223
[eoepca-224]: https://github.com/EOEPCA/data-access/issues/224
[t5]: https://github.com/developmentseed/titiler/issues/5
[t8]: https://github.com/developmentseed/titiler/pull/8
[t65]: https://github.com/developmentseed/titiler/issues/65
[t78]: https://github.com/developmentseed/titiler/issues/78
[t154]: https://github.com/developmentseed/titiler/pull/154
[t186]: https://github.com/developmentseed/titiler/issues/186
[r264]: https://github.com/cogeotiff/rio-tiler/issues/264
[r507]: https://github.com/cogeotiff/rio-tiler/issues/507
[r853]: https://github.com/cogeotiff/rio-tiler/issues/853
[r876]: https://github.com/cogeotiff/rio-tiler/issues/876
[r877]: https://github.com/cogeotiff/rio-tiler/issues/877
[r915]: https://github.com/cogeotiff/rio-tiler/issues/915
[r953]: https://github.com/cogeotiff/rio-tiler/pull/953
[r1027]: https://github.com/cogeotiff/rio-tiler/pull/1027
[r1080]: https://github.com/cogeotiff/rio-tiler/issues/1080
[r1085]: https://github.com/cogeotiff/rio-tiler/pull/1085
[s83]: https://github.com/developmentseed/titiler-stacapi/issues/83
[rp297]: https://github.com/stac-utils/rustac-py/issues/297
[rp327]: https://github.com/stac-utils/rustac-py/issues/327
