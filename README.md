# titiler-pycsw

Connect a [pycsw](https://pycsw.org) STAC API to
[TiTiler](https://github.com/developmentseed/titiler) for dynamic tiling.

Every tile request issues a bbox item-search against the catalogue and mosaics
the assets that come back. There is no persisted MosaicJSON, so the map always
reflects the catalogue's current contents.

## Quickstart

```bash
pip install -e ".[uvicorn]"

TITILER_PYCSW_STAC_API_URL="https://host/pycsw/stac" \
uvicorn titiler.pycsw.main:app --port 8081
```

`/docs` serves the API reference.

A local pycsw to load your own records into:

```bash
docker compose up --build          # pycsw on :8000, tiler on :8081
```

It starts with an empty repository; `stack/` has a sample collection and item
to POST into the transactional endpoints. The sample item's asset href is a
placeholder — point it at a real COG before expecting pixels.

## Endpoints

```
/mosaic/tiles/{tileMatrixSetId}/{z}/{x}/{y}[@{scale}x][.{format}]
/mosaic/{tileMatrixSetId}/tilejson.json
/mosaic/point/{lon},{lat}
/mosaic/bbox/{minx},{miny},{maxx},{maxy}[/{width}x{height}].{format}
/mosaic/feature[/{width}x{height}][.{format}]        (POST, GeoJSON body)
/healthz
```

Search is controlled by `collections`, `ids`, `datetime`, `sortby`, `filter`,
`limit` and `alt_crs`; rendering by the usual TiTiler parameters (`assets`,
`rescale`, `colormap_name`, `expression`, …).

## Configuration

All settings are environment variables. They are also read from a `.env` file
in the working directory.

**Catalogue and search**

| Variable | Default | Notes |
|---|---|---|
| `TITILER_PYCSW_STAC_API_URL` | `http://localhost:8000/stac` | Catalogue to search |
| `TITILER_PYCSW_DEFAULT_LIMIT` | `100` | Items per mosaic request (1–10000); `limit` overrides it per request |
| `TITILER_PYCSW_DEFAULT_SORTBY` | `-datetime` | Decides which item wins overlapping pixels; `sortby` overrides it |
| `TITILER_PYCSW_MAX_PAGES` | `10` | `rel=next` hops per search (1–1000); each is a round trip |
| `TITILER_PYCSW_ASSET_BASE_URL` | catalogue origin | Base for assets published as server paths |
| `TITILER_PYCSW_ALT_SEARCH_CRS` | unset | CRS for a second bbox search, for items whose `bbox` is projected; `alt_crs` overrides it |
| `TITILER_PYCSW_REQUEST_TIMEOUT` | `30.0` | Seconds, for every call to pycsw, including `/healthz` |
| `TITILER_PYCSW_RETRY` | `3` | Retries on transport and 5xx errors |
| `TITILER_PYCSW_DELAY` | `0.0` | Seconds between retries |
| `TITILER_PYCSW_CACHE_TTL` | `300` | Seconds a search response is cached |
| `TITILER_PYCSW_CACHE_MAXSIZE` | `512` | Cached search responses, per worker process |
| `TITILER_PYCSW_CACHE_DISABLE` | `false` | `true` turns the search cache off |

**API**

| Variable | Default | Notes |
|---|---|---|
| `TITILER_PYCSW_NAME` | `titiler-pycsw` | Title in the OpenAPI document |
| `TITILER_PYCSW_ROOT_PATH` | empty | Path prefix the service is published under, e.g. `/pycsw`; works whether or not the proxy strips it |
| `TITILER_PYCSW_CORS_ORIGINS` | `*` | Comma-separated allowed origins |
| `TITILER_PYCSW_CACHECONTROL` | `public, max-age=3600` | `Cache-Control` on responses (empty tiles always get `no-store`) |
| `TITILER_PYCSW_DEBUG` | `false` | Not used yet |

**Server** (read by uvicorn in the Docker image)

| Variable | Default | Notes |
|---|---|---|
| `UVICORN_HOST` | `0.0.0.0` | Bind address |
| `UVICORN_PORT` | `8081` | Listen port |
| `WEB_CONCURRENCY` | `1` | Worker processes; each has its own search cache |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1,::1` | Proxies trusted for `X-Forwarded-Proto`; set `*` behind an ingress so TileJSON URLs use `https` |

GDAL's own variables (`GDAL_DISABLE_READDIR_ON_OPEN`, `VSI_CACHE`, `AWS_*`, …)
apply to asset reads as in any TiTiler deployment; `docker-compose.yml` and the
Helm chart set sensible ones.

## Deployment

The image is published to `ghcr.io/developmentseed/titiler-pycsw` (see
[RELEASING.md](RELEASING.md)). It runs as uid 65532, works with a read-only root
filesystem as long as `/tmp` is writable, and has a `HEALTHCHECK` on `/healthz`.

```bash
docker run -p 8081:8081 \
  -e TITILER_PYCSW_STAC_API_URL="https://host/pycsw/stac" \
  -e WEB_CONCURRENCY=2 \
  ghcr.io/developmentseed/titiler-pycsw:latest
```

For Kubernetes, [`deployment/helm/titiler-pycsw`](deployment/helm/titiler-pycsw)
is a Helm chart with a Deployment, Service, ConfigMap (one key per setting
above), and optional Ingress, HorizontalPodAutoscaler and PodDisruptionBudget:

```bash
helm install titiler-pycsw deployment/helm/titiler-pycsw \
  --set settings.stacApiUrl=http://pycsw.catalogue.svc.cluster.local/stac
helm test titiler-pycsw
```

`/healthz` answers 200 whether or not pycsw is reachable (`pycsw_online` in the
body says which), but it waits up to `REQUEST_TIMEOUT` when pycsw hangs. The
chart therefore checks only the socket for liveness and uses `/healthz` for
startup and readiness.

[`deployment/examples/eoepca`](deployment/examples/eoepca) has example values, an
`ApisixRoute` and an ArgoCD `Application` in the shape the EOEPCA develop cluster
uses. Nothing applies them.

## Filtering

pycsw filters on **its own catalogue field names, not STAC property names**.
`GET /queryables` lists them but under-reports, so an unknown name is rejected
with the full set that works:

| STAC | pycsw |
|---|---|
| `collection` | `collections` |
| `id` | `identifier` |
| `eo:cloud_cover` | `cloudcover` |
| `instruments` | `instrument` |
| `view:off_nadir` | `off_nadir` |

```
?filter={"op":"<","args":[{"property":"cloudcover"},20]}
```

A filter composes with `bbox`, `collections`, `datetime` and `ids` rather than
replacing them.
