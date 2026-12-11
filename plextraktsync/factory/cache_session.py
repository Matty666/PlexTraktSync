from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from requests_cache import CachedSession as RequestsCachedSession
from requests_cache import SQLiteCache


def trakt_lookup_kind(method, url):
    if method.upper() != "GET":
        return None

    parts = urlsplit(url)
    if parts.hostname != "api.trakt.tv":
        return None

    path = parts.path.strip("/").split("/")
    if len(path) != 3:
        return None
    if path[0] == "search" and path[1] in {"imdb", "tmdb", "tvdb", "trakt"}:
        return "id_search"
    if path[0] == "shows" and path[2] == "seasons" and parse_qs(parts.query).get("extended") == ["episodes"]:
        return "season_tables"
    return None


def is_empty_result(response):
    if response.status_code != 200:
        return False
    try:
        return response.json() == []
    except ValueError:
        return False


class TraktCache(SQLiteCache):
    def __init__(self, cache_path, empty_id_search_expiration):
        super().__init__(cache_path)
        self.empty_id_search_expiration = empty_id_search_expiration

    def save_response(self, response, cache_key=None, expires=None):
        if trakt_lookup_kind(response.request.method, response.url) == "id_search" and is_empty_result(response):
            empty_expiry = datetime.now(UTC) + self.empty_id_search_expiration
            expires = min(expires, empty_expiry) if expires is not None else empty_expiry
        super().save_response(response, cache_key, expires)


@dataclass
class LookupStats:
    hits: int = 0
    misses: int = 0
    empty_results: int = 0
    rate_limited: int = 0


@dataclass
class SyncCacheStats:
    id_search: LookupStats = field(default_factory=LookupStats)
    season_tables: LookupStats = field(default_factory=LookupStats)


class CachedSession(RequestsCachedSession):
    lookup_stats: SyncCacheStats | None = None

    @contextmanager
    def collect_lookup_stats(self):
        previous = self.lookup_stats
        self.lookup_stats = SyncCacheStats()
        try:
            yield self.lookup_stats
        finally:
            self.lookup_stats = previous

    def request(self, method, url, *args, **kwargs):
        response = super().request(method, url, *args, **kwargs)
        if self.lookup_stats is None:
            return response

        kind = trakt_lookup_kind(method, response.url)
        if kind is None:
            return response
        stats = getattr(self.lookup_stats, kind)

        if response.from_cache and not response.revalidated:
            stats.hits += 1
        else:
            stats.misses += 1
            if response.status_code == 429:
                stats.rate_limited += 1

        if kind == "id_search" and is_empty_result(response):
            stats.empty_results += 1
        return response
