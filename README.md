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
python stack/seed.py --wait 60     # load the sample records
```

pycsw starts with an empty repository. `stack/seed.py` loads
`stack/sample_collection.json` and every item in `stack/items/` through pycsw's
STAC transactional endpoints. It uses only the standard library, and running it
again replaces the records. Pass `--url` if pycsw's STAC root is not
`http://localhost:8000/stac`. It only writes to localhost unless you pass
`--allow-remote`.

The sample records are copied from the `sentinel-2-iceland` collection of
EOEPCA's develop-v2 resource catalogue
(`https://resource-catalogue.develop-v2.eoepca.org/stac`), so the local stack
serves the same records as EOEPCA does. Each item links back to its source
with `rel=via`. They are four Sentinel-2 L2A scenes over south-west Iceland
from summer 2023. Their COGs are read from the public `sentinel-cogs` bucket
(us-west-2), so the tiler needs internet access:

- three of MGRS tile 27WVM (Reykjavik): 11 July (4.8 % cloud, a cloud bank
  east of the city), 18 July (1.1 %), and 13 August (clear, but only the
  western half of the tile has data), so `sortby` and `limit` visibly change
  the result, and
- one of the adjacent tile 27WWM from the same 18 July pass, for mosaicking
  across tiles.

Try:

```
http://localhost:8081/mosaic/bbox/-22.2,63.93,-20.85,64.3/640x400.png?assets=visual&sortby=datetime
```

## Notebooks

`docs/notebooks/` has two tutorials:

- `quickstart.ipynb` checks the stack, seeds it, and shows TileJSON, a map,
  `/point` and `/bbox`.
- `searching.ipynb` covers `collections`, `ids`, `datetime`, `sortby`, `limit`,
  `alt_crs`, `filter`, `POST /feature`, and how paging interacts with `filter`.

Their packages are in the `notebook` dependency group, which is not part of the
published package:

```bash
uv sync --group notebook           # or, with pip >= 25.1: pip install --group notebook -e .
uv run jupyter lab docs/notebooks/
```

By default they run against the compose stack. Set `CATALOGUE=develop-v2` to
run them read-only against EOEPCA's develop-v2 catalogue instead. They then
skip seeding and expect a tiler on port 8082 that reads it:

```bash
TITILER_PYCSW_STAC_API_URL=https://resource-catalogue.develop-v2.eoepca.org/stac \
  uv run --extra uvicorn uvicorn titiler.pycsw.main:app --port 8082
CATALOGUE=develop-v2 uv run jupyter lab docs/notebooks/
```

develop-v2 is a shared service: keep requests small, and never seed it.
`PYCSW_URL` and `TILER_URL` override the default addresses (local:
`http://localhost:8000/stac` and `http://localhost:8081`).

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

All settings are environment variables prefixed `TITILER_PYCSW_`.

| Variable | Default | Notes |
|---|---|---|
| `STAC_API_URL` | `http://localhost:8000/stac` | Catalogue to search |
| `DEFAULT_LIMIT` | `100` | Items per mosaic request |
| `DEFAULT_SORTBY` | `-datetime` | Decides which item wins overlapping pixels |
| `MAX_PAGES` | `10` | `rel=next` hops per search; each is a round trip |
| `ASSET_BASE_URL` | catalogue origin | Base for assets published as server paths |
| `ALT_SEARCH_CRS` | unset | CRS for a second bbox search, for items whose `bbox` is projected |
| `REQUEST_TIMEOUT` | `30.0` | Seconds |
| `CACHE_TTL` / `CACHE_MAXSIZE` | `300` / `512` | Search-response cache |
| `RETRY` / `DELAY` | `3` / `0.0` | Retries on transport and 5xx errors |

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
