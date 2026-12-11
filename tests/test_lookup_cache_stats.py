from __future__ import annotations

import pytest
from requests import Response
from requests.adapters import HTTPAdapter
from urllib3.response import HTTPResponse

from plextraktsync.config.HttpCacheConfig import HttpCacheConfig
from plextraktsync.factory.cache_session import CachedSession, LookupStats, SyncCacheStats, TraktCache


def test_trakt_lookup_stats_count_cached_and_live_responses_once(monkeypatch):
    def send(adapter, request, **kwargs):
        response = Response()
        response.request = request
        response.url = request.url
        response.status_code = 429 if "/rate-limited" in request.url else 200
        response._content = b"[{}]" if "/match?" in request.url else b"[]"
        response.raw = HTTPResponse(body=response._content, request_url=request.url)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    with CachedSession(backend="memory") as session:
        url = "https://api.trakt.tv/search/tmdb/"
        with session.collect_lookup_stats() as stats:
            for lookup in ("match", "empty"):
                assert not session.get(url + lookup, params={"type": "movie"}).from_cache
                assert session.get(url + lookup, params={"type": "movie"}).from_cache
            assert session.get(url + "rate-limited").status_code == 429
            table_url = "https://api.trakt.tv/shows/example/seasons?extended=episodes"
            assert not session.get(table_url).from_cache
            assert session.get(table_url).from_cache
            assert session.get("https://api.trakt.tv/shows/rate-limited/seasons?extended=episodes").status_code == 429
            session.get("https://api.trakt.tv/shows/example/seasons")
            session.get("https://api.trakt.tv/sync/history")
            session.get("https://plex.example/search/tmdb/empty")

        assert stats.id_search == LookupStats(hits=2, misses=3, empty_results=2, rate_limited=1)
        assert stats.season_tables == LookupStats(hits=1, misses=2, rate_limited=1)
        session.get(url + "match", params={"type": "movie"})
        assert stats.id_search == LookupStats(hits=2, misses=3, empty_results=2, rate_limited=1)
        assert stats.season_tables == LookupStats(hits=1, misses=2, rate_limited=1)
        with session.collect_lookup_stats() as next_run:
            assert next_run == SyncCacheStats()


def test_trakt_lookup_revalidation_counts_as_a_request(monkeypatch, tmp_path):
    def send(adapter, request, **kwargs):
        response = Response()
        response.request = request
        response.url = request.url
        response.status_code = 304 if "If-None-Match" in request.headers else 200
        response.headers["ETag"] = '"example"'
        response._content = b"[{}]" if response.status_code == 200 else b""
        response.raw = HTTPResponse(body=response._content, request_url=request.url)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    url = "https://api.trakt.tv/search/tmdb/example"
    with CachedSession(cache_name=tmp_path / "cache") as session:
        session.get(url)
        with session.collect_lookup_stats() as stats:
            assert session.get(url).from_cache
            assert session.get(url, refresh=True).revalidated
            assert session.get(url).from_cache
        assert stats.id_search == LookupStats(hits=2, misses=1)


@pytest.mark.parametrize(("setting", "expected_empty_ttl"), [(None, 86400), ("12h", 43200), (0, 0)])
def test_only_empty_id_searches_use_the_optional_shorter_expiry(monkeypatch, tmp_path, setting, expected_empty_ttl):
    def send(adapter, request, **kwargs):
        response = Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        response._content = b"[{}]" if "/match?" in request.url else b"[]"
        response.raw = HTTPResponse(body=response._content, request_url=request.url)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    cache_path = tmp_path / "cache"
    config = HttpCacheConfig(empty_id_search_ttl=setting)
    options = (
        {"cache_name": cache_path}
        if setting is None
        else {"backend": TraktCache(cache_path, config.empty_id_search_expiration)}
    )

    with CachedSession(urls_expire_after=config.urls_expire_after, **options) as session:
        urls = {
            "https://api.trakt.tv/search/tmdb/match?type=movie": 86400,
            "https://api.trakt.tv/search/tmdb/empty?type=movie": expected_empty_ttl,
            "https://api.trakt.tv/shows/example/seasons?extended=episodes": 28800,
        }
        for url, ttl in urls.items():
            response = session.get(url)
            cached = session.cache.get_response(response.cache_key)
            assert (cached.expires - cached.created_at).total_seconds() == pytest.approx(ttl, abs=1)
            assert session.get(url).from_cache == (ttl > 0)
