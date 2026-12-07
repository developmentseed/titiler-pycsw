"""titiler.pycsw mosaic backend.

A cogeo-mosaic `BaseBackend` that mosaics on-the-fly from a pycsw STAC API:
every request issues an item-search with the request geometry's bbox, then
mosaics the returned assets. There is no persisted MosaicJSON.
"""

import asyncio
import math
from typing import Any, Dict, List, Optional, Tuple, Type

import attr
import httpx
import pyproj
import rasterio.errors
from cachetools import TTLCache, cached
from cachetools.keys import hashkey
from cogeo_mosaic.backends import BaseBackend
from cogeo_mosaic.errors import NoAssetFoundError
from cogeo_mosaic.mosaic import MosaicJSON
from morecantile import Tile, TileMatrixSet
from rasterio.crs import CRS
from rasterio.features import bounds as feature_bounds
from rasterio.warp import transform_bounds, transform_geom
from rio_tiler.constants import WEB_MERCATOR_TMS, WGS84_CRS
from rio_tiler.errors import (
    InvalidAssetName,
    MissingAssets,
    PointOutsideBounds,
    TileOutsideBounds,
)
from rio_tiler.models import ImageData
from rio_tiler.mosaic import mosaic_reader
from rio_tiler.tasks import MAX_THREADS, create_tasks, filter_tasks
from rio_tiler.types import BBox

from titiler.pycsw.client import (
    BBOX_PRECISION,
    AsyncPyCSWSTACClient,
    PyCSWSTACClient,
    PyCSWSTACServerError,
    unique_by_id,
)
from titiler.pycsw.reader import PyCSWSTACReader
from titiler.pycsw.settings import CacheSettings, PyCSWSettings, RetrySettings
from titiler.pycsw.utils import async_cached, async_retry, retry

cache_config = CacheSettings()
retry_config = RetrySettings()
pycsw_config = PyCSWSettings()

RETRYABLE_EXCEPTIONS = (httpx.TransportError, PyCSWSTACServerError)

# an item lacking the requested asset drops out like one that misses the tile
MISSING_ASSET_EXCEPTIONS = (InvalidAssetName, MissingAssets)


def _search_cache_key(self, xmin, ymin, xmax, ymax, query=None, limit=None):
    return hashkey(
        self.client.url,
        round(xmin, BBOX_PRECISION),
        round(ymin, BBOX_PRECISION),
        round(xmax, BBOX_PRECISION),
        round(ymax, BBOX_PRECISION),
        repr(query),
        limit,
        self.alt_search_crs,
    )


@attr.s
class PyCSWBackend(BaseBackend):
    """pycsw STAC API Mosaic Backend."""

    client: PyCSWSTACClient = attr.ib()

    # EXPERIMENTAL: when set, the `a*` search methods use it from the event loop
    async_client: Optional[AsyncPyCSWSTACClient] = attr.ib(default=None)

    # not tied to a MosaicJSON, so any TMS works
    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)
    minzoom: int = attr.ib()
    maxzoom: int = attr.ib()

    reader: Type[PyCSWSTACReader] = attr.ib(init=False, default=PyCSWSTACReader)
    reader_options: Dict = attr.ib(factory=dict)

    # CRS this catalogue's items may publish their coordinates in, not WGS84
    alt_search_crs: Optional[str] = attr.ib(default=pycsw_config.alt_search_crs)

    bounds: BBox = attr.ib(default=(-180, -90, 180, 90))
    crs: CRS = attr.ib(default=WGS84_CRS)
    geographic_crs: CRS = attr.ib(default=WGS84_CRS)

    mosaic_def: MosaicJSON = attr.ib(init=False)
    input: str = attr.ib(default="pycsw", init=False)

    _backend_name = "pycsw"

    def __attrs_post_init__(self) -> None:
        """Construct a placeholder MosaicJSON."""
        self.mosaic_def = MosaicJSON(
            mosaicjson="0.0.3",
            name=self.input,
            bounds=self.bounds,
            minzoom=self.minzoom,
            maxzoom=self.maxzoom,
            tiles={},
        )

    @minzoom.default
    def _minzoom(self) -> int:
        return self.tms.minzoom

    @maxzoom.default
    def _maxzoom(self) -> int:
        return self.tms.maxzoom

    def write(self, overwrite: bool = True) -> None:
        """Not used."""

    def update(self) -> None:
        """Not used."""

    def _read(self) -> MosaicJSON:
        """Not used."""

    @property
    def _quadkeys(self) -> List[str]:
        return []

    def _tile_search_bounds(self, x: int, y: int, z: int) -> BBox:
        """WGS84 bbox to search the catalogue with for a tile."""
        return tuple(self.tms.bounds(Tile(x, y, z)))

    @staticmethod
    def _bbox_search_bounds(
        xmin: float, ymin: float, xmax: float, ymax: float, coord_crs: CRS
    ) -> BBox:
        """WGS84 bbox to search the catalogue with for a bbox in `coord_crs`."""
        if coord_crs != WGS84_CRS:
            return transform_bounds(coord_crs, WGS84_CRS, xmin, ymin, xmax, ymax)
        return (xmin, ymin, xmax, ymax)

    @staticmethod
    def _point_search_bounds(lng: float, lat: float, coord_crs: CRS) -> BBox:
        """Degenerate WGS84 bbox to search the catalogue with for a point."""
        if coord_crs != WGS84_CRS:
            lng, lat, _, _ = transform_bounds(coord_crs, WGS84_CRS, lng, lat, lng, lat)
        return (lng, lat, lng, lat)

    @staticmethod
    def _feature_search_bounds(shape: Dict, shape_crs: CRS) -> BBox:
        """WGS84 bbox of a GeoJSON geometry (or Feature) in `shape_crs`."""
        if "geometry" in shape:
            shape = shape["geometry"]
        if shape_crs != WGS84_CRS:
            shape = transform_geom(shape_crs, WGS84_CRS, shape)
        return feature_bounds(shape)

    def assets_for_tile(
        self, x: int, y: int, z: int, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        """Retrieve assets for a tile."""
        return self.get_assets(*self._tile_search_bounds(x, y, z), **kwargs)

    def assets_for_bbox(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
        coord_crs: CRS = WGS84_CRS,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Retrieve assets for a bbox."""
        bounds = self._bbox_search_bounds(xmin, ymin, xmax, ymax, coord_crs)
        return self.get_assets(*bounds, **kwargs)

    def assets_for_point(
        self,
        lng: float,
        lat: float,
        coord_crs: CRS = WGS84_CRS,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Retrieve assets for a point."""
        return self.get_assets(
            *self._point_search_bounds(lng, lat, coord_crs), **kwargs
        )

    def assets_for_feature(
        self, shape: Dict, shape_crs: CRS = WGS84_CRS, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        """Retrieve assets for a GeoJSON geometry (searched by its bbox)."""
        return self.get_assets(*self._feature_search_bounds(shape, shape_crs), **kwargs)

    @cached(  # type: ignore
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=_search_cache_key,
    )
    @retry(
        tries=retry_config.retry,
        delay=retry_config.delay,
        exceptions=RETRYABLE_EXCEPTIONS,
    )
    def get_assets(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
        query: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Find STAC items intersecting the bbox.

        `query` carries the non-spatial search parameters assembled by the
        `PyCSWQueryParams` dependency. Items without a bbox or assets cannot be
        read and are dropped.
        """
        limit = limit or pycsw_config.default_limit
        items = self.client.search(
            bbox=(xmin, ymin, xmax, ymax), limit=limit, **(query or {})
        )

        alt_bounds = self._alt_crs_bounds(xmin, ymin, xmax, ymax)
        if alt_bounds is not None:
            items += self.client.search(bbox=alt_bounds, limit=limit, **(query or {}))

        return self._readable(items)

    @async_cached(
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=_search_cache_key,
    )
    @async_retry(
        tries=retry_config.retry,
        delay=retry_config.delay,
        exceptions=RETRYABLE_EXCEPTIONS,
    )
    async def aget_assets(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
        query: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """`get_assets` over `async_client`; the alt-CRS search runs concurrently."""
        if self.async_client is None:
            raise RuntimeError("PyCSWBackend.aget_assets needs an `async_client`")

        limit = limit or pycsw_config.default_limit
        searches = [
            self.async_client.search(
                bbox=(xmin, ymin, xmax, ymax), limit=limit, **(query or {})
            )
        ]

        alt_bounds = self._alt_crs_bounds(xmin, ymin, xmax, ymax)
        if alt_bounds is not None:
            searches.append(
                self.async_client.search(bbox=alt_bounds, limit=limit, **(query or {}))
            )

        pages = await asyncio.gather(*searches)
        return self._readable([item for page in pages for item in page])

    async def aassets_for_tile(
        self, x: int, y: int, z: int, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        """Async `assets_for_tile`."""
        return await self.aget_assets(*self._tile_search_bounds(x, y, z), **kwargs)

    async def aassets_for_bbox(
        self,
        xmin: float,
        ymin: float,
        xmax: float,
        ymax: float,
        coord_crs: CRS = WGS84_CRS,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Async `assets_for_bbox`."""
        bounds = self._bbox_search_bounds(xmin, ymin, xmax, ymax, coord_crs)
        return await self.aget_assets(*bounds, **kwargs)

    async def aassets_for_point(
        self, lng: float, lat: float, coord_crs: CRS = WGS84_CRS, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        """Async `assets_for_point`."""
        bounds = self._point_search_bounds(lng, lat, coord_crs)
        return await self.aget_assets(*bounds, **kwargs)

    async def aassets_for_feature(
        self, shape: Dict, shape_crs: CRS = WGS84_CRS, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        """Async `assets_for_feature`."""
        bounds = self._feature_search_bounds(shape, shape_crs)
        return await self.aget_assets(*bounds, **kwargs)

    @staticmethod
    def _readable(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Drop items without a bbox or assets, which cannot be read, and repeats."""
        readable = [item for item in items if item.get("bbox") and item.get("assets")]
        return unique_by_id(readable, set())

    def _alt_crs_bounds(
        self, xmin: float, ymin: float, xmax: float, ymax: float
    ) -> Optional[Tuple[float, float, float, float]]:
        """The bounds transformed into `alt_search_crs`, or None to skip that search."""
        if not self.alt_search_crs:
            return None

        try:
            area = pyproj.CRS.from_user_input(self.alt_search_crs).area_of_use
            # outside its area of use transform_bounds extrapolates rather than fails
            if area and (
                xmax < area.west
                or xmin > area.east
                or ymax < area.south
                or ymin > area.north
            ):
                return None

            bounds = transform_bounds(
                WGS84_CRS,
                CRS.from_user_input(self.alt_search_crs),
                xmin,
                ymin,
                xmax,
                ymax,
            )
        except (pyproj.exceptions.CRSError, rasterio.errors.CRSError):
            return None

        if not all(math.isfinite(v) for v in bounds):
            return None

        return bounds

    def tile(
        self,
        tile_x: int,
        tile_y: int,
        tile_z: int,
        pycsw_query: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
        reverse: bool = False,
        mosaic_assets: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Tuple[ImageData, List[Dict[str, Any]]]:
        """Create a mosaic tile.

        `mosaic_assets` skips the search, e.g. when it was already awaited with
        `aassets_for_tile`.
        """
        if mosaic_assets is None:
            mosaic_assets = self.assets_for_tile(
                tile_x, tile_y, tile_z, query=pycsw_query, limit=limit
            )
        if not mosaic_assets:
            raise NoAssetFoundError(
                f"No assets found for tile {tile_z}-{tile_x}-{tile_y}"
            )

        if reverse:
            mosaic_assets = list(reversed(mosaic_assets))

        kwargs.setdefault(
            "allowed_exceptions", (TileOutsideBounds, *MISSING_ASSET_EXCEPTIONS)
        )

        def _reader(item: Dict[str, Any], x: int, y: int, z: int, **kwargs: Any):
            with self.reader(
                item,
                tms=self.tms,
                fallback_crs=self.alt_search_crs,
                **self.reader_options,
            ) as src_dst:
                return src_dst.tile(x, y, z, **kwargs)

        return mosaic_reader(mosaic_assets, _reader, tile_x, tile_y, tile_z, **kwargs)

    def point(
        self,
        lon: float,
        lat: float,
        pycsw_query: Optional[Dict[str, Any]] = None,
        coord_crs: CRS = WGS84_CRS,
        limit: Optional[int] = None,
        mosaic_assets: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> List:
        """Read a point value from every covering item."""
        if mosaic_assets is None:
            mosaic_assets = self.assets_for_point(
                lon, lat, coord_crs=coord_crs, query=pycsw_query, limit=limit
            )
        if not mosaic_assets:
            raise NoAssetFoundError(f"No assets found for point ({lon},{lat})")

        def _reader(item: Dict[str, Any], lon: float, lat: float, **kwargs: Any):
            with self.reader(
                item, fallback_crs=self.alt_search_crs, **self.reader_options
            ) as src_dst:
                return src_dst.point(lon, lat, **kwargs)

        # STAC items are unhashable, so pair results into a list rather than a dict.
        allowed_exceptions = kwargs.pop(
            "allowed_exceptions", (PointOutsideBounds, *MISSING_ASSET_EXCEPTIONS)
        )
        threads = kwargs.pop("threads", MAX_THREADS)

        tasks = create_tasks(_reader, mosaic_assets, threads, lon, lat, **kwargs)
        return [
            (item, pts)
            for pts, item in filter_tasks(tasks, allowed_exceptions=allowed_exceptions)
        ]

    def part(
        self,
        bbox: BBox,
        pycsw_query: Optional[Dict[str, Any]] = None,
        dst_crs: Optional[CRS] = None,
        bounds_crs: CRS = WGS84_CRS,
        limit: Optional[int] = None,
        reverse: bool = False,
        mosaic_assets: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Tuple[ImageData, List[Dict[str, Any]]]:
        """Create an image from a bbox."""
        if mosaic_assets is None:
            mosaic_assets = self.assets_for_bbox(
                *bbox, coord_crs=bounds_crs, query=pycsw_query, limit=limit
            )
        if not mosaic_assets:
            raise NoAssetFoundError("No assets found for bbox input")

        if reverse:
            mosaic_assets = list(reversed(mosaic_assets))

        kwargs.setdefault(
            "allowed_exceptions", (TileOutsideBounds, *MISSING_ASSET_EXCEPTIONS)
        )

        def _reader(item: Dict[str, Any], bbox: BBox, **kwargs: Any):
            with self.reader(
                item, fallback_crs=self.alt_search_crs, **self.reader_options
            ) as src_dst:
                return src_dst.part(bbox, **kwargs)

        return mosaic_reader(
            mosaic_assets,
            _reader,
            bbox,
            bounds_crs=bounds_crs,
            dst_crs=dst_crs or bounds_crs,
            **kwargs,
        )

    def feature(
        self,
        shape: Dict,
        pycsw_query: Optional[Dict[str, Any]] = None,
        dst_crs: Optional[CRS] = None,
        shape_crs: CRS = WGS84_CRS,
        limit: Optional[int] = None,
        reverse: bool = False,
        mosaic_assets: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Tuple[ImageData, List[Dict[str, Any]]]:
        """Create an image from a GeoJSON geometry.

        The catalogue is searched with the geometry's bbox; rio-tiler then clips
        each asset to the geometry itself.
        """
        if "geometry" in shape:
            shape = shape["geometry"]

        if mosaic_assets is None:
            mosaic_assets = self.assets_for_feature(
                shape, shape_crs=shape_crs, query=pycsw_query, limit=limit
            )
        if not mosaic_assets:
            raise NoAssetFoundError("No assets found for Geometry")

        if reverse:
            mosaic_assets = list(reversed(mosaic_assets))

        kwargs.setdefault(
            "allowed_exceptions", (TileOutsideBounds, *MISSING_ASSET_EXCEPTIONS)
        )

        def _reader(item: Dict[str, Any], shape: Dict, **kwargs: Any):
            with self.reader(
                item, fallback_crs=self.alt_search_crs, **self.reader_options
            ) as src_dst:
                return src_dst.feature(shape, **kwargs)

        return mosaic_reader(
            mosaic_assets,
            _reader,
            shape,
            shape_crs=shape_crs,
            dst_crs=dst_crs or shape_crs,
            **kwargs,
        )
