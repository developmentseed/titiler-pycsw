"""TiTiler + pycsw FastAPI application."""

import logging
from contextlib import asynccontextmanager
from typing import Dict

import httpx
from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware

from titiler.core.errors import DEFAULT_STATUS_CODES, add_exception_handlers
from titiler.core.factory import AlgorithmFactory, TMSFactory
from titiler.core.middleware import CacheControlMiddleware
from titiler.mosaic.errors import MOSAIC_STATUS_CODES
from titiler.pycsw import __version__ as titiler_pycsw_version
from titiler.pycsw.client import PYCSW_STATUS_CODES, PyCSWSTACClient, SearchClient
from titiler.pycsw.es_client import ElasticsearchSearchClient, es_http_client
from titiler.pycsw.factory import MosaicTilerFactory
from titiler.pycsw.settings import ApiSettings, ElasticsearchSettings, PyCSWSettings

logging.getLogger("rio-tiler").setLevel(logging.ERROR)

settings = ApiSettings()
pycsw_settings = PyCSWSettings()
es_settings = ElasticsearchSettings()


USER_AGENT = {"User-Agent": f"titiler-pycsw/{titiler_pycsw_version}"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Share one HTTP client and item-search client for the app lifetime."""
    http_client = httpx.Client(
        timeout=pycsw_settings.request_timeout, headers=USER_AGENT
    )
    app.state.http_client = http_client

    search_client: SearchClient
    if pycsw_settings.search_backend == "elasticsearch":
        # its own client: ES credentials must not leak to the STAC API or assets
        es_client = es_http_client(
            es_settings, pycsw_settings.request_timeout, USER_AGENT
        )
        app.state.es_http_client = es_client
        search_client = ElasticsearchSearchClient(
            url=es_settings.url,
            index=es_settings.index,
            client=es_client,
            settings=es_settings,
        )
    else:
        app.state.es_http_client = None
        search_client = PyCSWSTACClient(
            url=pycsw_settings.stac_api_url,
            client=http_client,
            max_pages=pycsw_settings.max_pages,
        )

    app.state.pycsw_client = search_client
    try:
        yield
    finally:
        http_client.close()
        if app.state.es_http_client is not None:
            app.state.es_http_client.close()


app = FastAPI(
    title=settings.name,
    description="Dynamic tiling backed by a pycsw STAC API.",
    version=titiler_pycsw_version,
    root_path=settings.root_path,
    lifespan=lifespan,
)

add_exception_handlers(app, DEFAULT_STATUS_CODES)
add_exception_handlers(app, MOSAIC_STATUS_CODES)
add_exception_handlers(app, PYCSW_STATUS_CODES)

if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )


@app.middleware("http")
async def do_not_cache_empty_tiles(request, call_next):
    """Keep an empty mosaic out of the browser cache."""
    response = await call_next(request)
    if response.status_code == 204:
        response.headers["Cache-Control"] = "no-store"

    return response


app.add_middleware(CacheControlMiddleware, cachecontrol=settings.cachecontrol)

mosaic = MosaicTilerFactory(router_prefix="/mosaic", name="mosaic")
app.include_router(mosaic.router, tags=["Mosaic"], prefix="/mosaic")

app.include_router(TMSFactory().router, tags=["Tiling Schemes"])
app.include_router(AlgorithmFactory().router, tags=["Algorithms"])


def _reachable(client: httpx.Client, url: str, below: int = 500) -> bool:
    try:
        return client.get(url).status_code < below
    except httpx.HTTPError:
        return False


@app.get("/healthz", description="Health Check", tags=["Health Check"])
def ping() -> Dict:
    """Check that the item-search backend is reachable."""
    health: Dict = {"search_backend": pycsw_settings.search_backend}

    if pycsw_settings.search_backend == "elasticsearch":
        # a missing index or refused credentials is not healthy either
        index_url = f"{es_settings.url.rstrip('/')}/{es_settings.index}"
        health["elasticsearch_online"] = _reachable(
            app.state.es_http_client, index_url, below=400
        )
        health["elasticsearch_index"] = es_settings.index
    else:
        health["pycsw_online"] = _reachable(
            app.state.http_client, pycsw_settings.stac_api_url
        )
        health["pycsw_stac_api_url"] = pycsw_settings.stac_api_url

    return health
