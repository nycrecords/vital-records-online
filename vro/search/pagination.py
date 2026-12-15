"""
Pagination for browse results that can reach every page of a (very) large result set.

Elasticsearch only allows from/size paging inside ``index.max_result_window`` (10,000 hits by default). Every
document in the index has a unique integer ``seq`` field that reflects the browse order, and results are always
sorted by ``seq``. Pages that fit inside the window are fetched directly with from/size. For deeper pages, count
queries (``filter AND seq < v``) are used to search for an "anchor" seq value ``v`` that is at most a window's worth
of hits before the requested offset. The page is then fetched with ``filter AND seq >= v`` and a small ``from``.
Anchors are cached and shared by neighbouring pages, so paging forward/backward from a deep page is cheap.
"""
import hashlib
import json
import math

from elasticsearch_dsl import Q, Search

from vro.extensions import cache

SEQ_FIELD = "seq"

DEFAULT_PAGE_SIZE = 100
DEFAULT_MAX_RESULT_WINDOW = 10000
DEFAULT_CACHE_TIMEOUT = 3600

# Interpolation steps alternate with bisection whenever they fail to halve the search interval, so the search needs
# at most ~2 * log2(seq range) iterations. 128 covers any 64-bit seq range.
MAX_ANCHOR_ITERATIONS = 128


def get_last_page(total, page_size):
    """Return the last page number for ``total`` results (at least 1)."""
    return max(1, math.ceil(total / page_size))


def clamp_page(page, total, page_size):
    """Clamp a requested page number into ``[1, last page]``. Invalid values become page 1."""
    try:
        page = int(page)
    except (TypeError, ValueError):
        return 1
    return min(max(page, 1), get_last_page(total, page_size))


def get_page_window(page, last_page, size=5):
    """
    Return the list of page numbers to show as numbered links around ``page``.

    The window is ``size`` pages wide (fewer if there are not enough pages) and is kept centred on the current page
    where possible.
    """
    size = min(size, last_page)
    start = max(1, min(page - size // 2, last_page - size + 1))
    return list(range(start, start + size))


def resolve_anchor(count_below, offset, lo, hi, total, max_skip, max_iterations=MAX_ANCHOR_ITERATIONS):
    """
    Find a seq value ``v`` and ``before = count_below(v)`` such that ``offset - max_skip <= before <= offset``.

    The hit at position ``offset`` (0-based) of the full, seq-ordered result set is then the hit at position
    ``offset - before`` of the result set restricted to ``seq >= v``.

    :param count_below: callable returning the number of matching documents with ``seq < v``
    :param offset: 0-based position of the wanted hit; must satisfy ``0 <= offset < total``
    :param lo: lowest seq value of the matching documents (``count_below(lo) == 0``)
    :param hi: one more than the highest seq value of the matching documents (``count_below(hi) == total``)
    :param total: number of matching documents
    :param max_skip: largest acceptable ``offset - before`` (how many hits a from/size request may skip)
    :param max_iterations: safety limit on the number of ``count_below`` calls
    :return: tuple ``(v, before)``
    """
    if not 0 <= offset < total:
        raise ValueError("offset {} is outside of the result set (total {})".format(offset, total))

    c_lo, c_hi = 0, total
    # Aim for the middle of the acceptable band so a single good interpolation step is enough.
    target = offset - max_skip // 2
    bisect = False
    for _ in range(max_iterations):
        if offset - c_lo <= max_skip:
            return lo, c_lo
        # Invariant: c_lo <= offset < c_hi, so there are at least two seq values in [lo, hi).
        if bisect:
            mid = (lo + hi) // 2
        else:
            mid = lo + (target - c_lo) * (hi - lo) // (c_hi - c_lo)
        mid = min(max(mid, lo + 1), hi - 1)
        width = hi - lo
        count = count_below(mid)
        if count <= offset:
            lo, c_lo = mid, count
        else:
            hi, c_hi = mid, count
        bisect = (hi - lo) * 2 > width
    raise RuntimeError("Unable to locate page anchor for offset {} within {} iterations".format(offset, max_iterations))


class BrowsePaginator:
    """
    Fetches any page of a seq-ordered browse query.

    :param es: Elasticsearch client
    :param index: index name
    :param query: elasticsearch_dsl query used to filter documents (sorting is always by ``seq``)
    :param total: number of documents matching ``query``
    :param page_size: number of hits per page
    :param max_result_window: largest ``from + size`` that may be requested (must not exceed the index's
                              ``index.max_result_window`` setting)
    :param cache_timeout: seconds to cache page anchors and seq bounds
    :param request_timeout: seconds to wait for each Elasticsearch request (``None`` uses the client default)
    """

    def __init__(self, es, index, query, total, page_size=DEFAULT_PAGE_SIZE,
                 max_result_window=DEFAULT_MAX_RESULT_WINDOW, cache_timeout=DEFAULT_CACHE_TIMEOUT, request_timeout=None):
        if page_size < 1 or max_result_window < page_size:
            raise ValueError("Invalid pagination settings: page_size={}, max_result_window={}".format(
                page_size, max_result_window))
        self.es = es
        self.index = index
        self.query = query
        self.total = total
        self.page_size = page_size
        self.max_result_window = max_result_window
        self.cache_timeout = cache_timeout
        self.request_timeout = request_timeout
        self.count_queries = 0

        # Deep pages are grouped into blocks of ``step`` hits that share a single cached anchor. Each anchor lies at
        # most ``band`` hits before the start of its block, so any offset inside the block skips at most
        # ``band + step - 1 <= max_skip`` hits.
        self.max_skip = max_result_window - page_size
        self.step = max(self.max_skip // 2, 1)
        self.band = max(self.max_skip - self.step, 0)

        key_source = json.dumps({
            "index": index,
            "query": query.to_dict(),
            "total": total,
            "max_skip": self.max_skip,
        }, sort_keys=True, default=str)
        self._cache_key = "browse-pagination:" + hashlib.sha1(key_source.encode("utf-8")).hexdigest()

    @property
    def last_page(self):
        return get_last_page(self.total, self.page_size)

    def _search(self):
        return (Search(using=self.es, index=self.index)
                .params(request_timeout=self.request_timeout)
                .query(self.query)
                .sort({SEQ_FIELD: {"order": "asc"}})
                .extra(track_total_hits=False))

    def _count_below(self, value):
        self.count_queries += 1
        query = Q("bool", filter=[self.query, Q("range", **{SEQ_FIELD: {"lt": value}})])
        return self.es.count(index=self.index, body={"query": query.to_dict()},
                             request_timeout=self.request_timeout)["count"]

    def _seq_bounds(self):
        key = self._cache_key + ":bounds"
        bounds = cache.get(key)
        if bounds is None:
            s = (Search(using=self.es, index=self.index)
                 .params(request_timeout=self.request_timeout)
                 .query(self.query)
                 .extra(size=0, track_total_hits=False))
            s.aggs.metric("min_seq", "min", field=SEQ_FIELD)
            s.aggs.metric("max_seq", "max", field=SEQ_FIELD)
            aggs = s.execute().aggregations
            if aggs.min_seq.value is None or aggs.max_seq.value is None:
                raise RuntimeError("Documents in index '{}' have no '{}' values. Rebuild the index with "
                                   "`flask es-recreate`.".format(self.index, SEQ_FIELD))
            bounds = (int(aggs.min_seq.value), int(aggs.max_seq.value) + 1)
            cache.set(key, bounds, timeout=self.cache_timeout)
        return bounds

    def get_anchor(self, offset):
        """Return a cached or newly resolved ``(seq, before)`` anchor usable for ``offset``."""
        block_start = (offset // self.step) * self.step
        key = "{}:anchor:{}".format(self._cache_key, block_start)
        anchor = cache.get(key)
        if anchor is None:
            lo, hi = self._seq_bounds()
            anchor = resolve_anchor(self._count_below, block_start, lo, hi, self.total, self.band)
            cache.set(key, anchor, timeout=self.cache_timeout)
        return anchor

    def get_page(self, page):
        """
        Execute the search for ``page`` (1-based, must be within ``[1, last_page]``).

        :return: elasticsearch_dsl Response containing at most ``page_size`` hits
        """
        if not 1 <= page <= self.last_page:
            raise ValueError("page {} is out of range (1-{})".format(page, self.last_page))
        offset = (page - 1) * self.page_size
        s = self._search()
        if offset + self.page_size <= self.max_result_window:
            return s[offset:offset + self.page_size].execute()

        anchor_seq, before = self.get_anchor(offset)
        skip = offset - before
        s = s.filter("range", **{SEQ_FIELD: {"gte": anchor_seq}})
        return s[skip:skip + self.page_size].execute()
