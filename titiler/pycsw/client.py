"""titiler.pycsw STAC API client."""

import difflib
import logging
from typing import Any, Dict, Generator, List, NamedTuple, Optional, Set

import httpx
from cachetools import TTLCache, cached
from cachetools.keys import hashkey
from rio_tiler.types import BBox

from titiler.pycsw.settings import CacheSettings, PyCSWSettings
from titiler.pycsw.utils import async_cached

logger = logging.getLogger(__name__)

cache_config = CacheSettings()
pycsw_config = PyCSWSettings()

# how much of an error response body to keep in the raised exception
ERROR_BODY_CHARS = 500

# decimal places a bbox is pinned to on the wire and in cache keys, ~1mm
BBOX_PRECISION = 8

# the only filter language pycsw accepts
DEFAULT_FILTER_LANG = "cql2-json"

# pycsw's query_mappings, which `GET /queryables` under-reports
# TODO: copied from upstream repo, to be derived from backend directly in future version
PYCSW_CORE_QUERYABLES = frozenset(
    {
        "anytext",
        "bbox",
        "cloudcover",
        "collections",
        "date",
        "date_creation",
        "date_modified",
        "datetime",
        "description",
        "distancevalue",
        "edition",
        "geometry",
        "identifier",
        "instrument",
        "keywords",
        "off_nadir",
        "otherconstraints",
        "parentidentifier",
        "platform",
        "sensortype",
        "time_begin",
        "time_end",
        "title",
        "type",
        "typename",
        "updated",
    }
)

# STAC renames that close matching gets wrong or misses entirely
# TODO: copied from upstream repo, to be derived from backend directly in future version
STAC_TO_PYCSW_HINTS = {
    "id": "identifier",
    "created": "date_creation",
    "start_datetime": "time_begin",
    "end_datetime": "time_end",
}

# below this, a close match is more likely to mislead than to help
SUGGESTION_CUTOFF = 0.8


def suggest_queryable(name: str, known: Set[str]) -> Optional[str]:
    """The pycsw spelling of a STAC property name, where there is an obvious one."""
    if name in STAC_TO_PYCSW_HINTS:
        return STAC_TO_PYCSW_HINTS[name]

    bare = name.split(":")[-1]
    for probe in (bare, bare.replace("_", "")):
        match = difflib.get_close_matches(probe, known, n=1, cutoff=SUGGESTION_CUTOFF)
        if match:
            return match[0]

    return None


class PageRequest(NamedTuple):
    """One HTTP request in a paginated search."""

    method: str
    url: str
    body: Optional[Dict[str, Any]] = None
    params: Optional[Dict[str, Any]] = None


class PyCSWSTACError(Exception):
    """pycsw STAC API returned an error response."""


class PyCSWSTACServerError(PyCSWSTACError):
    """pycsw STAC API returned a 5xx response (retryable)."""


class PyCSWInvalidFilterError(PyCSWSTACError):
    """`filter` referenced a property the catalogue cannot filter on."""


PYCSW_STATUS_CODES = {
    PyCSWSTACError: 400,
    PyCSWSTACServerError: 502,
    PyCSWInvalidFilterError: 400,
}


def cql2_property_names(node: Any) -> Set[str]:
    """Collect every `{"property": ...}` name in a CQL2-JSON expression."""
    names: Set[str] = set()

    if isinstance(node, dict):
        prop = node.get("property")
        if isinstance(prop, str):
            names.add(prop)

        for value in node.values():
            names |= cql2_property_names(value)

    elif isinstance(node, list):
        for value in node:
            names |= cql2_property_names(value)

    return names


def unique_by_id(items: List[Dict[str, Any]], seen: Set[str]) -> List[Dict[str, Any]]:
    """Items whose id is not already in `seen`, which gains the ids kept."""
    keep = []
    for item in items:
        item_id = item.get("id")
        if item_id is not None:
            if item_id in seen:
                continue
            seen.add(item_id)
        keep.append(item)

    return keep


class _PyCSWSTACClientBase:
    """Request building and pagination shared by the sync and async clients.

    Nothing here does I/O. `_paginate` is a generator that yields the next
    `PageRequest` and is sent back the decoded page, so the sync and async
    clients only differ in how they turn a request into a payload.
    """

    url: str
    max_pages: int

    def _search_request(
        self,
        bbox: Optional[BBox],
        datetime: Optional[str],
        collections: Optional[List[str]],
        ids: Optional[List[str]],
        filter: Optional[Dict[str, Any]],
        filter_lang: str,
        sortby: Optional[str],
        limit: int,
    ) -> PageRequest:
        """First page request: GET unless a CQL2 filter needs a POST body."""
        if filter is not None:
            return PageRequest(
                "POST",
                f"{self.url}/search",
                body=self._post_body(
                    bbox, datetime, collections, ids, filter, filter_lang, sortby, limit
                ),
            )

        return PageRequest(
            "GET",
            f"{self.url}/search",
            params=self._get_params(bbox, datetime, collections, ids, sortby, limit),
        )

    def _paginate(
        self, request: PageRequest, limit: int
    ) -> Generator[PageRequest, Dict[str, Any], List[Dict[str, Any]]]:
        """Follow `rel=next` until `limit` is met; returns the features."""
        features: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        seen_hrefs: Set[str] = set()
        pages = 0

        while True:
            payload = yield request
            page = payload.get("features", [])
            pages += 1

            # offset paging can repeat an item when server ordering is unstable
            features.extend(unique_by_id(page, seen_ids))

            if len(features) >= limit or not page:
                break

            next_request = self._next_request(payload)
            # a server that hands back a link it already gave us would loop forever
            if next_request is None or next_request.url in seen_hrefs:
                break
            seen_hrefs.add(next_request.url)

            if pages >= self.max_pages:
                logger.warning(
                    "pycsw search stopped after max_pages=%d with %d of %s matched "
                    "items; raise TITILER_PYCSW_MAX_PAGES or lower `limit`",
                    self.max_pages,
                    len(features),
                    payload.get("numberMatched", "?"),
                )
                break

            request = next_request

        return features[:limit]

    @staticmethod
    def _search_payload(resp: httpx.Response) -> Dict[str, Any]:
        """Decode a search page, or raise the matching `PyCSWSTACError`."""
        if resp.status_code >= 400:
            error = PyCSWSTACServerError if resp.status_code >= 500 else PyCSWSTACError
            raise error(
                f"pycsw STAC search failed ({resp.status_code}): {resp.text[:ERROR_BODY_CHARS]}"
            )

        return resp.json()

    @staticmethod
    def _queryables_payload(resp: httpx.Response) -> Set[str]:
        """Decode `GET /queryables`, or raise `PyCSWSTACError`."""
        if resp.status_code >= 400:
            raise PyCSWSTACError(
                f"pycsw queryables request failed ({resp.status_code}): "
                f"{resp.text[:ERROR_BODY_CHARS]}"
            )

        return set(resp.json().get("properties", {}))

    @staticmethod
    def _filter_error(requested: Set[str], known: Set[str]) -> Optional[str]:
        """Why `requested` is not filterable against `known`, or None if it is."""
        unknown = sorted(requested - known)
        if not unknown:
            return None

        hints = [
            f"`{name}` -> `{suggestion}`"
            for name, suggestion in ((n, suggest_queryable(n, known)) for n in unknown)
            if suggestion
        ]
        message = (
            f"Unknown queryable(s) in `filter`: {', '.join(unknown)}. "
            "pycsw filters on catalogue field names, not STAC property names."
        )
        if hints:
            message += f" Did you mean {', '.join(hints)}?"
        message += f" Available: {', '.join(sorted(known))}."

        return message

    @staticmethod
    def _next_request(payload: Dict[str, Any]) -> Optional[PageRequest]:
        """Build the follow-up request from a `rel=next` link, if there is one."""
        for link in payload.get("links", []):
            if link.get("rel") != "next":
                continue

            href = link.get("href")
            if not href:
                return None

            method = str(link.get("method") or "GET").upper()

            return PageRequest(method, href, body=link.get("body"))

        return None

    @staticmethod
    def _post_body(
        bbox: Optional[BBox],
        datetime: Optional[str],
        collections: Optional[List[str]],
        ids: Optional[List[str]],
        filter: Dict[str, Any],
        filter_lang: str,
        sortby: Optional[str],
        limit: int,
    ) -> Dict[str, Any]:
        """Build the JSON body for `POST /search`."""
        body: Dict[str, Any] = {
            "limit": limit,
            "filter": filter,
            "filter-lang": filter_lang,
        }
        if bbox is not None:
            body["bbox"] = [round(c, BBOX_PRECISION) for c in bbox]
        if datetime:
            body["datetime"] = datetime
        if collections:
            body["collections"] = collections
        if ids:
            body["ids"] = ids
        if sortby:
            body["sortby"] = [
                {
                    "field": sortby.lstrip("+-"),
                    "direction": "desc" if sortby.startswith("-") else "asc",
                }
            ]

        return body

    @staticmethod
    def _get_params(
        bbox: Optional[BBox],
        datetime: Optional[str],
        collections: Optional[List[str]],
        ids: Optional[List[str]],
        sortby: Optional[str],
        limit: int,
    ) -> Dict[str, Any]:
        """Build the query string for `GET /search`."""
        params: Dict[str, Any] = {"limit": limit}
        if bbox is not None:
            params["bbox"] = ",".join(str(round(c, BBOX_PRECISION)) for c in bbox)
        if datetime:
            params["datetime"] = datetime
        if collections:
            params["collections"] = ",".join(collections)
        if ids:
            params["ids"] = ",".join(ids)
        if sortby:
            field = sortby.lstrip("+-")
            params["sortby"] = f"-{field}" if sortby.startswith("-") else field

        return params


class PyCSWSTACClient(_PyCSWSTACClientBase):
    """Synchronous STAC item-search client for pycsw."""

    def __init__(
        self,
        url: str,
        client: Optional[httpx.Client] = None,
        timeout: float = pycsw_config.request_timeout,
        max_pages: int = pycsw_config.max_pages,
    ) -> None:
        """Initialize the client.

        Args:
            url: base URL of the pycsw STAC API, e.g. `https://host/stac`.
            client: pre-configured `httpx.Client` to share a connection pool with.
            timeout: request timeout in seconds, used when `client` is not given.
            max_pages: most `rel=next` hops to follow before giving up on `limit`.

        """
        self.url = url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None
        self.max_pages = max_pages

    def close(self) -> None:
        """Close the underlying HTTP client if we own it."""
        if self._owns_client:
            self._client.close()

    @cached(  # type: ignore
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.url),
    )
    def queryables(self) -> Set[str]:
        """Property names `GET /queryables` advertises as filterable."""
        return self._queryables_payload(self._client.get(f"{self.url}/queryables"))

    def known_queryables(self) -> Set[str]:
        """Advertised property names unioned with `PYCSW_CORE_QUERYABLES`."""
        try:
            advertised = self.queryables()
        except (PyCSWSTACError, httpx.HTTPError, ValueError):
            advertised = set()

        return set(PYCSW_CORE_QUERYABLES) | advertised

    def validate_filter(self, filter: Dict[str, Any]) -> None:
        """Reject `filter` properties the catalogue cannot filter on."""
        requested = cql2_property_names(filter)
        if not requested:
            return

        message = self._filter_error(requested, self.known_queryables())
        if message:
            raise PyCSWInvalidFilterError(message)

    def search(
        self,
        bbox: Optional[BBox] = None,
        datetime: Optional[str] = None,
        collections: Optional[List[str]] = None,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
        filter_lang: str = DEFAULT_FILTER_LANG,
        sortby: Optional[str] = None,
        limit: int = pycsw_config.default_limit,
    ) -> List[Dict[str, Any]]:
        """Run a STAC item search, following `rel=next` until `limit` is met."""
        if filter is not None:
            self.validate_filter(filter)

        pages = self._paginate(
            self._search_request(
                bbox, datetime, collections, ids, filter, filter_lang, sortby, limit
            ),
            limit,
        )
        request = next(pages)
        while True:
            try:
                request = pages.send(self._fetch(request))
            except StopIteration as done:
                return done.value

    def _fetch(self, request: PageRequest) -> Dict[str, Any]:
        """Issue one page request and return the decoded FeatureCollection."""
        if request.method == "POST":
            resp = self._client.post(
                request.url, params=request.params, json=request.body
            )
        else:
            resp = self._client.get(request.url, params=request.params)

        return self._search_payload(resp)


class AsyncPyCSWSTACClient(_PyCSWSTACClientBase):
    """Asynchronous STAC item-search client for pycsw (EXPERIMENTAL).

    Same requests, pagination and errors as `PyCSWSTACClient`, over an
    `httpx.AsyncClient`, so a search waits on the event loop instead of
    holding a threadpool worker.
    """

    def __init__(
        self,
        url: str,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = pycsw_config.request_timeout,
        max_pages: int = pycsw_config.max_pages,
    ) -> None:
        """Initialize the client; arguments as for `PyCSWSTACClient`."""
        self.url = url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        self.max_pages = max_pages

    async def aclose(self) -> None:
        """Close the underlying HTTP client if we own it."""
        if self._owns_client:
            await self._client.aclose()

    @async_cached(
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.url),
    )
    async def queryables(self) -> Set[str]:
        """Property names `GET /queryables` advertises as filterable."""
        resp = await self._client.get(f"{self.url}/queryables")
        return self._queryables_payload(resp)

    async def known_queryables(self) -> Set[str]:
        """Advertised property names unioned with `PYCSW_CORE_QUERYABLES`."""
        try:
            advertised = await self.queryables()
        except (PyCSWSTACError, httpx.HTTPError, ValueError):
            advertised = set()

        return set(PYCSW_CORE_QUERYABLES) | advertised

    async def validate_filter(self, filter: Dict[str, Any]) -> None:
        """Reject `filter` properties the catalogue cannot filter on."""
        requested = cql2_property_names(filter)
        if not requested:
            return

        message = self._filter_error(requested, await self.known_queryables())
        if message:
            raise PyCSWInvalidFilterError(message)

    async def search(
        self,
        bbox: Optional[BBox] = None,
        datetime: Optional[str] = None,
        collections: Optional[List[str]] = None,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
        filter_lang: str = DEFAULT_FILTER_LANG,
        sortby: Optional[str] = None,
        limit: int = pycsw_config.default_limit,
    ) -> List[Dict[str, Any]]:
        """Run a STAC item search, following `rel=next` until `limit` is met."""
        if filter is not None:
            await self.validate_filter(filter)

        pages = self._paginate(
            self._search_request(
                bbox, datetime, collections, ids, filter, filter_lang, sortby, limit
            ),
            limit,
        )
        request = next(pages)
        while True:
            try:
                request = pages.send(await self._fetch(request))
            except StopIteration as done:
                return done.value

    async def _fetch(self, request: PageRequest) -> Dict[str, Any]:
        """Issue one page request and return the decoded FeatureCollection."""
        if request.method == "POST":
            resp = await self._client.post(
                request.url, params=request.params, json=request.body
            )
        else:
            resp = await self._client.get(request.url, params=request.params)

        return self._search_payload(resp)
