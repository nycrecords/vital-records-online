# -*- coding: utf-8 -*-
"""Test browse pagination, including pages beyond Elasticsearch's max_result_window."""
import pytest
from elasticsearch.exceptions import ConnectionTimeout, TransportError

from vro.public import views
from vro.search.pagination import BrowsePaginator, clamp_page, get_page_window, resolve_anchor
from elasticsearch_dsl import Q


class FakeElasticsearch:
    """
    Minimal in-memory stand-in for the Elasticsearch client.

    Supports the query, sort, from/size and min/max aggregations used by browse pagination, and enforces
    max_result_window like a real index.
    """

    def __init__(self, docs, max_result_window=10000):
        self.docs = docs
        self.max_result_window = max_result_window
        self.count_calls = 0
        self.search_calls = 0

    def _matches(self, doc, query):
        (kind, body), = query.items()
        if kind == "match_all":
            return True
        if kind == "bool":
            clauses = [body.get(key, []) for key in ("must", "filter")]
            clauses = [c if isinstance(c, list) else [c] for c in clauses]
            return all(self._matches(doc, c) for group in clauses for c in group)
        if kind in ("match", "term"):
            (field, value), = body.items()
            if isinstance(value, dict):
                value = value.get("query", value.get("value"))
            return doc.get(field) == value
        if kind == "terms":
            (field, values), = body.items()
            return doc.get(field) in values
        if kind == "range":
            (field, bounds), = body.items()
            value = doc.get(field)
            ops = {"lt": lambda a, b: a < b, "lte": lambda a, b: a <= b,
                   "gt": lambda a, b: a > b, "gte": lambda a, b: a >= b}
            return all(ops[op](value, bound) for op, bound in bounds.items())
        raise NotImplementedError(kind)

    def _filter(self, body):
        query = (body or {}).get("query", {"match_all": {}})
        return [d for d in self.docs if self._matches(d, query)]

    def count(self, index=None, body=None, **kwargs):
        self.count_calls += 1
        return {"count": len(self._filter(body))}

    def search(self, index=None, body=None, **kwargs):
        self.search_calls += 1
        body = dict(body or {}, **kwargs)
        if "from_" in body:
            body["from"] = body.pop("from_")
        start, size = body.get("from", 0), body.get("size", 10)
        if start + size > self.max_result_window:
            raise ValueError("Result window is too large")
        hits = sorted(self._filter(body), key=lambda d: d["seq"])
        response = {"took": 1, "timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
                    "hits": {"total": {"value": len(hits), "relation": "eq"}, "max_score": None,
                             "hits": [{"_index": index, "_id": str(d["id"]), "_score": None, "_source": d}
                                      for d in hits[start:start + size]]}}
        if "aggs" in body:
            seqs = [d["seq"] for d in hits]
            response["aggregations"] = {
                name: {"value": (min if list(agg)[0] == "min" else max)(seqs) if seqs else None}
                for name, agg in body["aggs"].items()
            }
        return response


def make_docs(n, seq_step=3):
    """Docs with gaps between seq values, inserted out of order, alternating certificate types."""
    docs = []
    for i in range(n):
        docs.append({
            "id": i + 1,
            "seq": 7 + i * seq_step,
            "cert_type": "birth" if i % 3 else "death",
            "county": "bronx",
            "display_string": "DOC-{:05d}".format(i),
            "full_name": "Name {}".format(i),
        })
    return list(reversed(docs))


class TestResolveAnchor:
    @pytest.mark.parametrize("max_skip", [0, 1, 10, 250])
    def test_anchor_is_within_max_skip_of_every_offset(self, max_skip):
        seqs = sorted({(i * 7919) % 100003 for i in range(5000)})

        def count_below(value):
            return sum(1 for s in seqs if s < value)

        for offset in range(0, len(seqs), 97):
            seq, before = resolve_anchor(count_below, offset, seqs[0], seqs[-1] + 1, len(seqs), max_skip)
            assert before == count_below(seq)
            assert 0 <= offset - before <= max_skip

    def test_skewed_distribution_converges_quickly(self):
        # Most documents are packed at the end of a huge seq range, which defeats pure interpolation.
        seqs = [0] + list(range(10 ** 12, 10 ** 12 + 100000))
        calls = []

        def count_below(value):
            calls.append(value)
            import bisect
            return bisect.bisect_left(seqs, value)

        seq, before = resolve_anchor(count_below, 75000, seqs[0], seqs[-1] + 1, len(seqs), 0)
        assert seqs[before] == seq and before == 75000
        assert len(calls) < 100

    def test_offset_outside_result_set_is_rejected(self):
        with pytest.raises(ValueError):
            resolve_anchor(lambda v: 0, 10, 0, 10, 10, 5)


class TestPageHelpers:
    @pytest.mark.parametrize("page, expected", [
        (None, 1), ("abc", 1), (-5, 1), (0, 1), (1, 1), (3, 3), (21, 21), (22, 21), (10 ** 9, 21),
    ])
    def test_clamp_page(self, page, expected):
        assert clamp_page(page, 1001, 50) == expected

    def test_clamp_page_without_results(self):
        assert clamp_page(5, 0, 50) == 1

    @pytest.mark.parametrize("page, last_page, expected", [
        (1, 1, [1]),
        (1, 3, [1, 2, 3]),
        (1, 200000, [1, 2, 3, 4, 5]),
        (100000, 200000, [99998, 99999, 100000, 100001, 100002]),
        (200000, 200000, [199996, 199997, 199998, 199999, 200000]),
    ])
    def test_page_window(self, page, last_page, expected):
        assert get_page_window(page, last_page) == expected


class TestBrowsePaginator:
    @pytest.mark.parametrize("query", [Q("bool", filter=[]), Q("bool", filter=[Q("match", cert_type="birth")])])
    def test_every_page_matches_seq_order(self, app, query):
        docs = make_docs(1000)
        es = FakeElasticsearch(docs, max_result_window=60)
        expected = sorted((d for d in docs if es._matches(d, query.to_dict())), key=lambda d: d["seq"])
        paginator = BrowsePaginator(es, "test", query, len(expected), page_size=10, max_result_window=60)

        seen = []
        for page in range(1, paginator.last_page + 1):
            seen.extend(hit.id for hit in paginator.get_page(page))
        assert seen == [d["id"] for d in expected]

    def test_deep_page_jump_and_cached_neighbours(self, app):
        docs = make_docs(5000)
        es = FakeElasticsearch(docs, max_result_window=100)
        paginator = BrowsePaginator(es, "test", Q("bool", filter=[]), 5000, page_size=10, max_result_window=100)
        ordered = sorted(docs, key=lambda d: d["seq"])

        assert [h.id for h in paginator.get_page(377)] == [d["id"] for d in ordered[3760:3770]]
        first_jump_counts = es.count_calls
        assert first_jump_counts > 0

        # Neighbouring pages reuse the cached anchor and need no more count queries.
        assert [h.id for h in paginator.get_page(378)] == [d["id"] for d in ordered[3770:3780]]
        assert [h.id for h in paginator.get_page(376)] == [d["id"] for d in ordered[3750:3760]]
        assert es.count_calls == first_jump_counts

        # Early pages use from/size directly.
        assert [h.id for h in paginator.get_page(9)] == [d["id"] for d in ordered[80:90]]
        assert es.count_calls == first_jump_counts

    def test_out_of_range_page_is_rejected(self, app):
        paginator = BrowsePaginator(FakeElasticsearch([]), "test", Q("bool", filter=[]), 20, page_size=10)
        with pytest.raises(ValueError):
            paginator.get_page(3)


@pytest.fixture
def fake_es(monkeypatch, app, db):
    def install(docs, page_size=10, max_result_window=30):
        es = FakeElasticsearch(docs, max_result_window=max_result_window)
        monkeypatch.setattr(views, "es", es)
        app.config["BROWSE_PAGE_SIZE"] = page_size
        app.config["BROWSE_MAX_RESULT_WINDOW"] = max_result_window
        return es
    return install


class TestBrowseAllPagination:
    def test_deep_page_renders_exact_page(self, testapp, fake_es):
        docs = make_docs(500)
        fake_es(docs)
        births = sorted((d for d in docs if d["cert_type"] == "birth"), key=lambda d: d["seq"])

        res = testapp.get("/browse-all", {"certificate_type": "birth", "page": "30"})

        assert res.status_code == 200
        names = [d["display_string"] for d in births[290:300]]
        for name in names:
            assert name in res
        assert births[289]["display_string"] not in res
        assert births[300]["display_string"] not in res
        assert "Showing 291&ndash;300 of 333 results" in res.text.replace("\u2013", "&ndash;")
        assert 'max="34"' in res
        assert "certificate_type=birth&amp;page=29" in res
        assert "certificate_type=birth&amp;page=34" in res
        assert "Only the first 100 pages" not in res

    @pytest.mark.parametrize("page, expected_page", [("9999999", 50), ("0", 1), ("-3", 1), ("abc", 1)])
    def test_page_is_clamped(self, testapp, fake_es, page, expected_page):
        docs = make_docs(500)
        fake_es(docs)
        ordered = sorted(docs, key=lambda d: d["seq"])

        res = testapp.get("/browse-all", {"page": page})

        assert res.status_code == 200
        first = (expected_page - 1) * 10
        assert ordered[first]["display_string"] in res
        assert 'value="{}"'.format(expected_page) in res
        assert '<span class="page-link">{}<span class="sr-only"> (current page)'.format(expected_page) in res

    def test_single_result_redirects_to_certificate(self, testapp, fake_es):
        fake_es(make_docs(1))
        res = testapp.get("/browse-all")
        assert res.status_code == 302
        assert res.location.endswith("/view/1")

    def test_page_links_are_nofollow(self, testapp, fake_es):
        fake_es(make_docs(500))
        res = testapp.get("/browse-all", {"page": "3"})
        links = res.html.select("a.page-link")
        assert len(links) >= 7
        assert all(link.get("rel") == ["nofollow"] for link in links)

    @pytest.mark.parametrize("error", [
        ConnectionTimeout("TIMEOUT", "timed out"),
        TransportError(429, "es_rejected_execution_exception"),
        TransportError(503, "unavailable"),
    ])
    @pytest.mark.parametrize("method", ["count", "search"])
    def test_es_errors_return_503(self, testapp, fake_es, monkeypatch, error, method):
        es = fake_es(make_docs(50))

        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(es, method, fail)

        res = testapp.get("/browse-all", expect_errors=True)

        assert res.status_code == 503
        assert res.headers["Retry-After"] == "5"
        assert "The service is busy" in res

    def test_missing_seq_is_not_swallowed(self, testapp, fake_es):
        docs = make_docs(50)
        for d in docs:
            d["seq"] = None
        fake_es(docs, max_result_window=10)
        with pytest.raises(Exception):
            testapp.get("/browse-all", {"page": "4"})

    def test_request_timeout_is_passed_to_es(self, testapp, fake_es, app):
        es = fake_es(make_docs(50))
        app.config["BROWSE_ES_TIMEOUT"] = 7
        seen = []
        original = es.count

        def count(*args, **kwargs):
            seen.append(kwargs.get("request_timeout"))
            return original(*args, **kwargs)
        es.count = count
        testapp.get("/browse-all")
        assert seen == [7]


class TestRobotsTxt:
    def test_robots_txt(self, testapp):
        res = testapp.get("/robots.txt")
        assert res.status_code == 200
        assert res.content_type == "text/plain"
        assert res.text == "User-agent: *\nDisallow: /*page=\n"
