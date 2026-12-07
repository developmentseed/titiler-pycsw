"""titiler.pycsw direct Elasticsearch search client.

Searches the Elasticsearch index behind a pycsw configured with its
Elasticsearch repository plugin, instead of going through pycsw's STAC API.

That plugin is not in a pycsw release: it lives on the `repo-abstract` branch
(geopython/pycsw#1158). It stores each STAC Item as the document `_source` with
the item id as `_id`, and defines no index mapping, so the field names here are
settings and the index must map the geometry field as `geo_shape` for bbox
searches to work. See docs/research/elasticsearch-backend.md.
"""

import difflib
import logging
from typing import Any, Dict, List, Optional, Tuple

import httpx
from cachetools import TTLCache, cached
from cachetools.keys import hashkey
from rasterio.features import bounds as feature_bounds
from rio_tiler.types import BBox

from titiler.pycsw.client import (
    BBOX_PRECISION,
    DEFAULT_FILTER_LANG,
    ERROR_BODY_CHARS,
    SUGGESTION_CUTOFF,
    PyCSWInvalidFilterError,
    PyCSWSTACError,
    PyCSWSTACServerError,
    SearchBackendConfigError,
    cql2_property_names,
    unique_by_id,
)
from titiler.pycsw.reader import bbox_is_wgs84
from titiler.pycsw.settings import CacheSettings, ElasticsearchSettings, PyCSWSettings

logger = logging.getLogger(__name__)

cache_config = CacheSettings()
pycsw_config = PyCSWSettings()
es_config = ElasticsearchSettings()

# pycsw queryable names, accepted so a filter written for the STAC backend still
# works; everything else is taken as a STAC property name
PYCSW_TO_STAC = {
    "identifier": "id",
    "collections": "collection",
    "parentidentifier": "collection",
    "cloudcover": "eo:cloud_cover",
    "instrument": "instruments",
    "off_nadir": "view:off_nadir",
    "time_begin": "start_datetime",
    "time_end": "end_datetime",
    "date": "datetime",
}

# CQL2 comparison operators that become an ES `range`
RANGE_OPS = {"<": "lt", "<=": "lte", ">": "gt", ">=": "gte"}

# CQL2 scalar operators the translator handles
SCALAR_OPS = {"isnull", "=", "<>", "between", "in", "like", *RANGE_OPS}

# CQL2 spatial operators and the geo_shape relation they become
SPATIAL_OPS = {
    "s_intersects": "intersects",
    "s_within": "within",
    "s_contains": "contains",
    "s_disjoint": "disjoint",
}

# ES status codes that mean the deployment is misconfigured, not the request
CONFIG_ERROR_STATUS = {401, 403, 404}


def flatten_mapping(properties: Dict[str, Any], prefix: str = "") -> Dict[str, str]:
    """Dotted field name -> ES type, including multi-fields like `x.keyword`."""
    fields: Dict[str, str] = {}
    for name, spec in properties.items():
        path = f"{prefix}{name}"
        if "properties" in spec:
            fields[path] = spec.get("type", "object")
            fields.update(flatten_mapping(spec["properties"], f"{path}."))
        else:
            fields[path] = spec.get("type", "object")
        for sub, sub_spec in spec.get("fields", {}).items():
            fields[f"{path}.{sub}"] = sub_spec.get("type", "object")

    return fields


def parse_interval(value: str) -> Tuple[Optional[str], Optional[str]]:
    """A STAC `datetime` parameter as (start, end); either may be open (None)."""
    if "/" not in value:
        return value, value

    start, end = value.split("/", 1)

    def _open(v: str) -> Optional[str]:
        return None if v in ("", "..") else v

    return _open(start), _open(end)


def envelope(bbox: BBox) -> Dict[str, Any]:
    """An ES geo_shape for a lon/lat bbox; a degenerate bbox becomes a point."""
    xmin, ymin, xmax, ymax = (round(c, BBOX_PRECISION) for c in bbox[:4])
    if xmin == xmax and ymin == ymax:
        return {"type": "point", "coordinates": [xmin, ymin]}

    return {"type": "envelope", "coordinates": [[xmin, ymax], [xmax, ymin]]}


def range_query(field: str, **bounds: Any) -> Dict[str, Any]:
    """An ES `range` query with the unset bounds left out."""
    return {"range": {field: {op: v for op, v in bounds.items() if v is not None}}}


class ElasticsearchSearchClient:
    """STAC item search straight against pycsw's Elasticsearch index."""

    def __init__(
        self,
        url: str,
        index: str,
        client: Optional[httpx.Client] = None,
        timeout: float = pycsw_config.request_timeout,
        settings: Optional[ElasticsearchSettings] = None,
    ) -> None:
        """Initialize the client.

        Args:
            url: Elasticsearch base URL, e.g. `http://es:9200`.
            index: index (or alias) holding the STAC Item documents.
            client: pre-configured `httpx.Client`, carrying auth if ES needs it.
            timeout: request timeout in seconds, used when `client` is not given.
            settings: field names and item filter; defaults to the environment.

        """
        self.es_url = url.rstrip("/")
        self.index = index
        # identifies the catalogue in the backend's cache keys
        self.url = f"{self.es_url}/{self.index}"
        self.settings = settings or es_config
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None

    def close(self) -> None:
        """Close the underlying HTTP client if we own it."""
        if self._owns_client:
            self._client.close()

    # -- index mapping ----------------------------------------------------

    @cached(  # type: ignore
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.url),
    )
    def mapping(self) -> Dict[str, str]:
        """Dotted field name -> type for the index (merged across an alias).

        Empty when the credentials may search but not read the mapping; that
        turns off filter validation and the `.keyword` rewrite rather than the
        backend. Any other failure raises, as the search would fail too.
        """
        resp = self._client.get(f"{self.url}/_mapping")
        if resp.status_code == 403:
            logger.warning(
                "cannot read the mapping of %s (403); filters go unvalidated and "
                "exact matches assume keyword fields",
                self.url,
            )
            return {}

        self._raise_for_status(resp, "mapping")

        fields: Dict[str, str] = {}
        for index_body in resp.json().values():
            props = index_body.get("mappings", {}).get("properties", {})
            fields.update(flatten_mapping(props))

        return fields

    def check_geometry_mapping(self) -> None:
        """Fail clearly when the index cannot answer a spatial query.

        pycsw's plugin creates no mapping, and ES's dynamic mapping turns a
        GeoJSON geometry into a plain object, on which `geo_shape` queries 400.
        """
        field = self.settings.geometry_field
        kind = self.mapping().get(field)
        if kind is None or kind in ("geo_shape", "shape"):
            return

        raise SearchBackendConfigError(
            f"`{field}` in {self.url} is mapped as `{kind}`, not `geo_shape`, so "
            "bbox searches cannot run; recreate the index with a geo_shape "
            "mapping (see stack/es-mapping.json) and reindex."
        )

    # -- field names ------------------------------------------------------

    def field(self, name: str) -> str:
        """The ES field for a STAC (or pycsw) property name."""
        s = self.settings
        name = PYCSW_TO_STAC.get(name, name)
        special = {
            "id": s.id_field,
            "collection": s.collection_field,
            "geometry": s.geometry_field,
            "datetime": s.datetime_field,
            "start_datetime": s.start_datetime_field,
            "end_datetime": s.end_datetime_field,
            "type": s.type_field,
        }
        if name in special:
            return special[name]

        if name.startswith("_") or name in self.mapping():
            return name

        return f"{s.properties_prefix}{name}"

    def exact(self, field: str) -> str:
        """Where to send an exact match: `text` fields need their keyword twin."""
        fields = self.mapping()
        if fields.get(field) == "text" and f"{field}.keyword" in fields:
            return f"{field}.keyword"

        return field

    # -- query building ---------------------------------------------------

    def validate_filter(self, filter: Dict[str, Any]) -> None:
        """Reject properties the index has no field for (ES would match nothing)."""
        fields = self.mapping()
        if not fields:
            return

        unknown = sorted(
            name
            for name in cql2_property_names(filter)
            if not self.field(name).startswith("_") and self.field(name) not in fields
        )
        if not unknown:
            return

        prefix = self.settings.properties_prefix
        names = {f[len(prefix) :] if f.startswith(prefix) else f for f in fields}
        hints = []
        for name in unknown:
            match = difflib.get_close_matches(
                name, names, n=1, cutoff=SUGGESTION_CUTOFF
            )
            if match:
                hints.append(f"`{name}` -> `{match[0]}`")

        message = (
            f"Unknown propert(ies) in `filter`: {', '.join(unknown)}. "
            "The Elasticsearch backend filters on STAC property names."
        )
        if hints:
            message += f" Did you mean {', '.join(hints)}?"

        raise PyCSWInvalidFilterError(message)

    def build_query(
        self,
        bbox: Optional[BBox] = None,
        datetime: Optional[str] = None,
        collections: Optional[List[str]] = None,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
        sortby: Optional[str] = None,
        limit: int = pycsw_config.default_limit,
    ) -> Dict[str, Any]:
        """Translate STAC item-search parameters into an ES `_search` body."""
        s = self.settings
        clauses: List[Dict[str, Any]] = []

        if s.item_type:
            clauses.append({"term": {self.exact(s.type_field): s.item_type}})

        if bbox is not None:
            clauses.append(
                {
                    "geo_shape": {
                        s.geometry_field: {
                            "shape": envelope(bbox),
                            "relation": "intersects",
                        }
                    }
                }
            )

        if collections:
            clauses.append({"terms": {self.exact(s.collection_field): collections}})

        if ids:
            if s.id_field == "_id":
                clauses.append({"ids": {"values": ids}})
            else:
                clauses.append({"terms": {self.exact(s.id_field): ids}})

        if datetime:
            clauses.append(self._datetime_query(datetime))

        if filter is not None:
            clauses.append(self.cql2(filter))

        body: Dict[str, Any] = {
            "size": limit,
            "track_total_hits": False,
            "query": {"bool": {"filter": clauses}},
        }

        if sortby:
            field = self.field(sortby.lstrip("+-"))
            date_fields = {
                s.datetime_field,
                s.start_datetime_field,
                s.end_datetime_field,
            }
            body["sort"] = [
                {
                    self.exact(field): {
                        "order": "desc" if sortby.startswith("-") else "asc",
                        "missing": "_last",
                        # a field no document has yet sorts as absent, not a 400
                        "unmapped_type": "date" if field in date_fields else "keyword",
                    }
                }
            ]

        return body

    def _datetime_query(self, value: str) -> Dict[str, Any]:
        """STAC `datetime` semantics: the instant, or the start/end range, overlaps."""
        s = self.settings
        start, end = parse_interval(value)

        return {
            "bool": {
                "should": [
                    range_query(s.datetime_field, gte=start, lte=end),
                    {
                        "bool": {
                            "filter": [
                                range_query(s.start_datetime_field, lte=end),
                                range_query(s.end_datetime_field, gte=start),
                            ]
                        }
                    },
                ],
                "minimum_should_match": 1,
            }
        }

    def cql2(self, node: Dict[str, Any]) -> Dict[str, Any]:
        """Translate the tractable subset of CQL2-JSON into ES query DSL."""
        if not isinstance(node, dict) or "op" not in node:
            raise PyCSWInvalidFilterError(f"Not a CQL2-JSON expression: {node!r}")

        op = str(node["op"]).lower()
        args = node.get("args", [])

        if op == "and":
            return {"bool": {"filter": [self.cql2(a) for a in args]}}

        if op == "or":
            subs = [self.cql2(a) for a in args]
            return {"bool": {"should": subs, "minimum_should_match": 1}}

        if op == "not":
            return {"bool": {"must_not": [self.cql2(args[0])]}}

        if op in SPATIAL_OPS:
            return {
                "geo_shape": {
                    self._prop(args[0]): {
                        "shape": self._shape(args[1]),
                        "relation": SPATIAL_OPS[op],
                    }
                }
            }

        if op in ("t_intersects", "t_before", "t_after"):
            return self._temporal(op, args[0], args[1])

        return self._comparison(op, args)

    def _comparison(self, op: str, args: List[Any]) -> Dict[str, Any]:
        """Scalar CQL2 predicates; anything else is refused, not ignored."""
        if op not in SCALAR_OPS:
            raise PyCSWInvalidFilterError(
                f"CQL2 operator `{op}` is not supported by the Elasticsearch backend."
            )

        field = self._prop(args[0])

        if op == "isnull":
            return {"bool": {"must_not": [{"exists": {"field": field}}]}}

        if op in ("=", "<>"):
            q = {"term": {self.exact(field): self._literal(args[1])}}
            return q if op == "=" else {"bool": {"must_not": [q]}}

        if op in RANGE_OPS:
            return range_query(field, **{RANGE_OPS[op]: self._literal(args[1])})

        if op == "between":
            low, high = self._literal(args[1]), self._literal(args[2])
            return range_query(field, gte=low, lte=high)

        if op == "in":
            values = [self._literal(v) for v in args[1]]
            return {"terms": {self.exact(field): values}}

        # like
        pattern = str(self._literal(args[1])).replace("%", "*").replace("_", "?")
        return {"wildcard": {self.exact(field): {"value": pattern}}}

    def _prop(self, arg: Any) -> str:
        if not isinstance(arg, dict) or "property" not in arg:
            raise PyCSWInvalidFilterError(f"Expected a property reference, got {arg!r}")
        return self.field(arg["property"])

    @staticmethod
    def _literal(arg: Any) -> Any:
        if isinstance(arg, dict):
            for key in ("timestamp", "date"):
                if key in arg:
                    return arg[key]
            raise PyCSWInvalidFilterError(f"Unsupported CQL2 literal: {arg!r}")
        return arg

    @staticmethod
    def _shape(arg: Any) -> Dict[str, Any]:
        if isinstance(arg, dict) and "bbox" in arg:
            return envelope(arg["bbox"])
        if isinstance(arg, dict) and "type" in arg and "coordinates" in arg:
            return arg
        raise PyCSWInvalidFilterError(f"Unsupported CQL2 geometry: {arg!r}")

    def _temporal(self, op: str, prop: Any, value: Any) -> Dict[str, Any]:
        field = self._prop(prop)
        if isinstance(value, dict) and "interval" in value:
            start, end = (None if v == ".." else v for v in value["interval"])
        else:
            start = end = self._literal(value)

        if op == "t_before":
            return range_query(field, lt=start)
        if op == "t_after":
            return range_query(field, gt=end)
        return range_query(field, gte=start, lte=end)

    # -- search -----------------------------------------------------------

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
        """Run a STAC item search as one `_search` request of `size=limit`.

        `limit` is capped at 10 000 by the query parameter, which is also ES's
        default `index.max_result_window`, so no paging is needed.
        """
        if bbox is not None and not bbox_is_wgs84(list(bbox)):
            # geo_shape only holds lon/lat, so an alt-CRS search can match nothing
            logger.debug("skipping non lon/lat bbox %s on Elasticsearch", bbox)
            return []

        if bbox is not None:
            self.check_geometry_mapping()

        if filter is not None:
            if filter_lang != DEFAULT_FILTER_LANG:
                raise PyCSWInvalidFilterError(
                    f"Unsupported filter-lang `{filter_lang}`; use `cql2-json`."
                )
            self.validate_filter(filter)

        try:
            body = self.build_query(
                bbox, datetime, collections, ids, filter, sortby, limit
            )
        except (IndexError, KeyError, TypeError, ValueError) as e:
            raise PyCSWInvalidFilterError(f"Malformed CQL2-JSON `filter`: {e}") from e
        resp = self._client.post(f"{self.url}/_search", json=body)
        self._raise_for_status(resp, "search")

        items = [self._to_item(hit) for hit in resp.json()["hits"]["hits"]]

        return unique_by_id(items, set())[:limit]

    @staticmethod
    def _to_item(hit: Dict[str, Any]) -> Dict[str, Any]:
        """A hit's `_source` as a STAC Item, filling what pycsw would have."""
        item = dict(hit.get("_source") or {})
        item.setdefault("id", hit.get("_id"))

        if not item.get("bbox") and item.get("geometry"):
            # pycsw's STAC API derives a missing bbox from the geometry too
            item["bbox"] = list(feature_bounds(item["geometry"]))

        return item

    @staticmethod
    def _raise_for_status(resp: httpx.Response, what: str) -> None:
        if resp.status_code < 400:
            return

        message = (
            f"Elasticsearch {what} request failed ({resp.status_code}): "
            f"{resp.text[:ERROR_BODY_CHARS]}"
        )
        if resp.status_code >= 500:
            raise PyCSWSTACServerError(message)
        if resp.status_code in CONFIG_ERROR_STATUS:
            raise SearchBackendConfigError(message)
        raise PyCSWSTACError(message)


def es_http_client(
    settings: ElasticsearchSettings, timeout: float, headers: Dict[str, str]
) -> httpx.Client:
    """An `httpx.Client` carrying the configured Elasticsearch credentials."""
    headers = dict(headers)
    auth = None
    if settings.api_key is not None:
        headers["Authorization"] = f"ApiKey {settings.api_key.get_secret_value()}"
    elif settings.username:
        password = settings.password.get_secret_value() if settings.password else ""
        auth = httpx.BasicAuth(settings.username, password)

    return httpx.Client(
        timeout=timeout, headers=headers, auth=auth, verify=settings.verify_certs
    )
