"""Unit tests for the direct Elasticsearch search client (ES mocked with respx)."""

import json

import httpx
import pytest
import respx

from titiler.pycsw.client import (
    PyCSWInvalidFilterError,
    PyCSWSTACError,
    PyCSWSTACServerError,
    SearchBackendConfigError,
)
from titiler.pycsw.es_client import ElasticsearchSearchClient, flatten_mapping
from titiler.pycsw.settings import ElasticsearchSettings

ES_URL = "http://es.test:9200"
INDEX = "records"
INDEX_URL = f"{ES_URL}/{INDEX}"

ITEM = {
    "type": "Feature",
    "stac_version": "1.0.0",
    "id": "scene-1",
    "collection": "my-collection",
    "bbox": [0, 0, 10, 10],
    "geometry": {
        "type": "Polygon",
        "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]],
    },
    "properties": {"datetime": "2021-01-01T00:00:00Z", "eo:cloud_cover": 5},
    "assets": {"cog": {"href": "s3://bucket/scene-1.tif"}},
}

# what ES's dynamic mapping makes of a STAC item: strings become text + keyword
DYNAMIC_MAPPING = {
    INDEX: {
        "mappings": {
            "properties": {
                "type": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
                "id": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
                "collection": {
                    "type": "text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "geometry": {"type": "geo_shape"},
                "properties": {
                    "properties": {
                        "datetime": {"type": "date"},
                        "eo:cloud_cover": {"type": "long"},
                        "platform": {
                            "type": "text",
                            "fields": {"keyword": {"type": "keyword"}},
                        },
                    }
                },
            }
        }
    }
}

# the explicit mapping stack/es-mapping.json installs
KEYWORD_MAPPING = {
    INDEX: {
        "mappings": {
            "properties": {
                "type": {"type": "keyword"},
                "id": {"type": "keyword"},
                "collection": {"type": "keyword"},
                "geometry": {"type": "geo_shape"},
                "properties": {"properties": {"datetime": {"type": "date"}}},
            }
        }
    }
}


def _hits(*sources):
    return {
        "hits": {
            "hits": [
                {"_id": s.get("id", f"doc-{i}"), "_source": s}
                for i, s in enumerate(sources)
            ]
        }
    }


@pytest.fixture(autouse=True)
def _clear_mapping_cache():
    ElasticsearchSearchClient.mapping.cache.clear()
    yield
    ElasticsearchSearchClient.mapping.cache.clear()


def _client(mapping=DYNAMIC_MAPPING, **settings):
    respx.get(f"{INDEX_URL}/_mapping").mock(
        return_value=httpx.Response(200, json=mapping)
    )
    return ElasticsearchSearchClient(
        ES_URL,
        INDEX,
        client=httpx.Client(),
        settings=ElasticsearchSettings(url=ES_URL, index=INDEX, **settings),
    )


def _body(route):
    return json.loads(route.calls.last.request.content)


def test_flatten_mapping_includes_objects_and_multifields():
    fields = flatten_mapping(DYNAMIC_MAPPING[INDEX]["mappings"]["properties"])
    assert fields["collection"] == "text"
    assert fields["collection.keyword"] == "keyword"
    assert fields["properties.datetime"] == "date"
    assert fields["geometry"] == "geo_shape"


@respx.mock
def test_search_translates_stac_parameters_to_query_dsl():
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits(ITEM))
    )

    features = client.search(
        bbox=(0, 0, 10, 10),
        collections=["my-collection"],
        ids=["scene-1"],
        datetime="2021-01-01T00:00:00Z/..",
        sortby="-datetime",
        limit=50,
    )

    assert [f["id"] for f in features] == ["scene-1"]
    body = _body(route)
    assert body["size"] == 50
    clauses = body["query"]["bool"]["filter"]
    # only items, not the collections pycsw keeps in the same index
    assert {"term": {"type.keyword": "Feature"}} in clauses
    assert {
        "geo_shape": {
            "geometry": {
                "shape": {"type": "envelope", "coordinates": [[0, 10], [10, 0]]},
                "relation": "intersects",
            }
        }
    } in clauses
    # dynamic mapping made `collection` text: exact matches go to the keyword twin
    assert {"terms": {"collection.keyword": ["my-collection"]}} in clauses
    assert {"ids": {"values": ["scene-1"]}} in clauses
    assert body["sort"] == [
        {
            "properties.datetime": {
                "order": "desc",
                "missing": "_last",
                "unmapped_type": "date",
            }
        }
    ]


@respx.mock
def test_keyword_mapping_matches_fields_directly():
    client = _client(KEYWORD_MAPPING)
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits(ITEM))
    )

    client.search(collections=["a", "b"])

    clauses = _body(route)["query"]["bool"]["filter"]
    assert {"terms": {"collection": ["a", "b"]}} in clauses
    assert {"term": {"type": "Feature"}} in clauses


@respx.mock
def test_datetime_matches_instant_or_overlapping_range():
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits())
    )

    client.search(datetime="2021-01-01T00:00:00Z/2021-02-01T00:00:00Z")

    dt = _body(route)["query"]["bool"]["filter"][-1]["bool"]
    assert dt["minimum_should_match"] == 1
    instant, overlap = dt["should"]
    assert instant == {
        "range": {
            "properties.datetime": {
                "gte": "2021-01-01T00:00:00Z",
                "lte": "2021-02-01T00:00:00Z",
            }
        }
    }
    assert overlap["bool"]["filter"] == [
        {"range": {"properties.start_datetime": {"lte": "2021-02-01T00:00:00Z"}}},
        {"range": {"properties.end_datetime": {"gte": "2021-01-01T00:00:00Z"}}},
    ]


@respx.mock
def test_open_ended_datetime_drops_the_open_bound():
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits())
    )

    client.search(datetime="../2021-02-01T00:00:00Z")

    instant = _body(route)["query"]["bool"]["filter"][-1]["bool"]["should"][0]
    assert instant == {
        "range": {"properties.datetime": {"lte": "2021-02-01T00:00:00Z"}}
    }


@respx.mock
def test_point_bbox_becomes_a_point_shape():
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits())
    )

    client.search(bbox=(5, 5, 5, 5))

    geo = _body(route)["query"]["bool"]["filter"][1]["geo_shape"]["geometry"]
    assert geo["shape"] == {"type": "point", "coordinates": [5, 5]}


@respx.mock
def test_projected_bbox_is_skipped_without_a_request():
    """geo_shape is lon/lat only, so the alt-CRS search cannot match anything."""
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search")

    assert client.search(bbox=(400000, 4000000, 500000, 4100000)) == []
    assert not route.called


@respx.mock
def test_cql2_filter_uses_stac_names_and_pycsw_aliases():
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits(ITEM))
    )

    cql2 = {
        "op": "and",
        "args": [
            {"op": "<", "args": [{"property": "eo:cloud_cover"}, 20]},
            # the pycsw spelling of the same property still works
            {"op": ">=", "args": [{"property": "cloudcover"}, 0]},
            {"op": "in", "args": [{"property": "platform"}, ["s2a", "s2b"]]},
            {"op": "not", "args": [{"op": "isNull", "args": [{"property": "id"}]}]},
            {
                "op": "s_intersects",
                "args": [{"property": "geometry"}, {"bbox": [1, 1, 2, 2]}],
            },
            {
                "op": "t_intersects",
                "args": [
                    {"property": "datetime"},
                    {"interval": ["2021-01-01T00:00:00Z", ".."]},
                ],
            },
        ],
    }
    client.search(filter=cql2)

    translated = _body(route)["query"]["bool"]["filter"][-1]["bool"]["filter"]
    assert translated[0] == {"range": {"properties.eo:cloud_cover": {"lt": 20}}}
    assert translated[1] == {"range": {"properties.eo:cloud_cover": {"gte": 0}}}
    assert translated[2] == {"terms": {"properties.platform.keyword": ["s2a", "s2b"]}}
    assert translated[3] == {
        "bool": {"must_not": [{"bool": {"must_not": [{"exists": {"field": "_id"}}]}}]}
    }
    assert translated[4]["geo_shape"]["geometry"]["relation"] == "intersects"
    assert translated[5] == {
        "range": {"properties.datetime": {"gte": "2021-01-01T00:00:00Z"}}
    }


@respx.mock
def test_filter_rejects_unknown_properties_with_a_hint():
    client = _client()
    route = respx.post(f"{INDEX_URL}/_search")

    cql2 = {"op": "=", "args": [{"property": "eo:cloudcover"}, 1]}
    with pytest.raises(PyCSWInvalidFilterError) as exc:
        client.search(filter=cql2)

    assert "eo:cloudcover" in str(exc.value)
    assert "eo:cloud_cover" in str(exc.value)
    assert not route.called


@respx.mock
def test_filter_rejects_unsupported_operators():
    client = _client()
    cql2 = {"op": "a_contains", "args": [{"property": "platform"}, ["x"]]}
    with pytest.raises(PyCSWInvalidFilterError, match="a_contains"):
        client.search(filter=cql2)


@respx.mock
def test_filter_rejects_malformed_expressions():
    client = _client()
    with pytest.raises(PyCSWInvalidFilterError):
        client.search(filter={"op": "=", "args": [{"property": "platform"}]})


@respx.mock
def test_unreadable_mapping_skips_validation_and_keyword_rewrite():
    """A search-only ES user may not read the mapping; that must not break search."""
    respx.get(f"{INDEX_URL}/_mapping").mock(return_value=httpx.Response(403))
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits(ITEM))
    )
    client = ElasticsearchSearchClient(
        ES_URL,
        INDEX,
        client=httpx.Client(),
        settings=ElasticsearchSettings(url=ES_URL, index=INDEX),
    )

    client.search(
        collections=["c"], filter={"op": "=", "args": [{"property": "nope"}, 1]}
    )

    clauses = _body(route)["query"]["bool"]["filter"]
    assert {"terms": {"collection": ["c"]}} in clauses
    assert clauses[-1] == {"term": {"properties.nope": 1}}


@respx.mock
def test_bbox_search_on_an_object_mapped_geometry_is_a_config_error():
    """ES's dynamic mapping of a GeoJSON geometry cannot answer geo_shape."""
    mapping = {
        INDEX: {
            "mappings": {
                "properties": {
                    "geometry": {
                        "properties": {
                            "type": {"type": "text"},
                            "coordinates": {"type": "float"},
                        }
                    }
                }
            }
        }
    }
    client = _client(mapping)
    route = respx.post(f"{INDEX_URL}/_search")

    with pytest.raises(SearchBackendConfigError, match="geo_shape"):
        client.search(bbox=(0, 0, 1, 1))
    assert not route.called

    # non-spatial searches still work
    route.mock(return_value=httpx.Response(200, json=_hits(ITEM)))
    assert client.search(collections=["my-collection"])


@respx.mock
def test_hits_become_items_with_id_and_bbox_filled_in():
    client = _client()
    source = {k: v for k, v in ITEM.items() if k not in ("id", "bbox")}
    respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(
            200, json={"hits": {"hits": [{"_id": "from-es", "_source": source}]}}
        )
    )

    (item,) = client.search()

    assert item["id"] == "from-es"
    assert item["bbox"] == [0, 0, 10, 10]


@respx.mock
def test_configurable_fields_and_no_type_filter():
    client = _client(
        KEYWORD_MAPPING,
        id_field="id",
        collection_field="parentidentifier",
        item_type=None,
    )
    route = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits())
    )

    client.search(ids=["a"], collections=["c"])

    clauses = _body(route)["query"]["bool"]["filter"]
    assert clauses == [
        {"terms": {"parentidentifier": ["c"]}},
        {"terms": {"id": ["a"]}},
    ]


@pytest.mark.parametrize(
    "status,error",
    [
        (400, PyCSWSTACError),
        (401, SearchBackendConfigError),
        (404, SearchBackendConfigError),
        (503, PyCSWSTACServerError),
    ],
)
@respx.mock
def test_es_errors_map_to_client_errors(status, error):
    client = _client()
    respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(status, text="nope")
    )

    with pytest.raises(error):
        client.search(bbox=(0, 0, 1, 1))


@respx.mock
def test_backend_uses_es_client_and_keeps_assets():
    from titiler.pycsw.backend import PyCSWBackend

    client = _client()
    respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits(ITEM))
    )

    with PyCSWBackend(client=client) as backend:
        assets = backend.get_assets(
            7.111, 8.222, 9.333, 9.444, query={"collections": ["my-collection"]}
        )

    assert assets[0]["assets"]["cog"]["href"] == "s3://bucket/scene-1.tif"


@respx.mock
def test_app_selects_elasticsearch_backend(monkeypatch):
    monkeypatch.setenv("TITILER_PYCSW_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setenv("TITILER_PYCSW_ES_URL", ES_URL)
    monkeypatch.setenv("TITILER_PYCSW_ES_INDEX", INDEX)
    monkeypatch.setenv("TITILER_PYCSW_ES_USERNAME", "reader")
    monkeypatch.setenv("TITILER_PYCSW_ES_PASSWORD", "secret")

    health = respx.get(INDEX_URL).mock(return_value=httpx.Response(200, json={}))
    respx.get(f"{INDEX_URL}/_mapping").mock(
        return_value=httpx.Response(200, json=DYNAMIC_MAPPING)
    )
    search = respx.post(f"{INDEX_URL}/_search").mock(
        return_value=httpx.Response(200, json=_hits())
    )

    import importlib

    import titiler.pycsw.main as main_mod

    importlib.reload(main_mod)
    from starlette.testclient import TestClient

    try:
        with TestClient(main_mod.app) as client:
            assert isinstance(
                main_mod.app.state.pycsw_client, ElasticsearchSearchClient
            )

            h = client.get("/healthz")
            assert h.json() == {
                "search_backend": "elasticsearch",
                "elasticsearch_online": True,
                "elasticsearch_index": INDEX,
            }
            assert health.calls.last.request.headers["Authorization"].startswith(
                "Basic "
            )

            r = client.get(
                "/mosaic/tiles/WebMercatorQuad/3/4/3",
                params={"assets": "cog", "collections": "c"},
            )
            assert r.status_code == 204
            assert search.called
    finally:
        for var in (
            "TITILER_PYCSW_SEARCH_BACKEND",
            "TITILER_PYCSW_ES_URL",
            "TITILER_PYCSW_ES_INDEX",
            "TITILER_PYCSW_ES_USERNAME",
            "TITILER_PYCSW_ES_PASSWORD",
        ):
            monkeypatch.delenv(var, raising=False)
        importlib.reload(main_mod)
