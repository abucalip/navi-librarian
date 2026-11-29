"""Direct-import personal feed regressions; no live provider traffic."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
from threading import Event

import httpx
import pytest

from integrations.listenbrainz import fresh_releases as source

FIXTURE = Path(__file__).parent / "fixtures" / "listenbrainz_fresh_releases.json"


class Limiter:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = []

    def admit(self, provider, remaining):
        self.calls.append((provider, remaining))
        return self.allowed


def harness(handler):
    cache = {}
    limiter = Limiter()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return cache, limiter, dict(token="secret", read=cache.get, write=cache.__setitem__,
                               limiter=limiter, client=client)


def body():
    return json.loads(FIXTURE.read_text())


def test_request_is_personal_encoded_bounded_and_cached(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.raw_path.startswith(b"/1/user/owner%2Fname/fresh_releases?")
        assert dict(request.url.params) == {"days": "30", "past": "true", "future": "true"}
        assert request.headers["Authorization"] == "Token secret"
        assert request.headers["User-Agent"].startswith("Discair/")
        assert request.extensions["timeout"]["read"] <= 10
        return httpx.Response(200, json=body())

    cache, limiter, kwargs = harness(handler)
    first = source.fresh_releases("owner/name", **kwargs)
    assert source.fresh_releases("owner/name", **kwargs) == first
    assert len(calls) == len(limiter.calls) == 1
    assert len(first) == 8  # Source editions are retained for LB-23.
    assert first[1]["release_date"] == "2026-11"
    assert first[2]["release_date"] == "2027"
    assert first[0]["release_group_mbid"] == first[3]["release_group_mbid"]
    assert first[1]["caa_id"] is None
    assert "secret" not in next(iter(cache))
    monkeypatch.setattr(source.time, "time", lambda: next(iter(cache.values()))["at"] + source.TTL)
    source.fresh_releases("owner/name", **kwargs)
    assert len(calls) == 2


@pytest.mark.parametrize("username,token", [("", "secret"), ("owner", ""), (None, None)])
def test_unconfigured_never_reads_cache_or_network(username, token):
    _, _, kwargs = harness(lambda r: pytest.fail("network"))
    kwargs.update(token=token, read=lambda key: pytest.fail("cache"))
    assert source.fresh_releases(username, **kwargs) is None


@pytest.mark.parametrize("days", [0, 91, True, "30"])
def test_invalid_window_is_refused(days):
    _, _, kwargs = harness(lambda r: pytest.fail("network"))
    with pytest.raises(ValueError):
        source.fresh_releases("owner", days=days, **kwargs)


def test_empty_success_cached_and_account_token_and_window_isolated():
    calls = []
    cache, _, kwargs = harness(lambda r: calls.append(r) or httpx.Response(200, json={"payload": {"releases": []}}))
    assert source.fresh_releases("owner", **kwargs) == []
    assert source.fresh_releases("owner", **kwargs) == []
    source.fresh_releases("other", **kwargs)
    source.fresh_releases("owner", **{**kwargs, "token": "changed"})
    source.fresh_releases("owner", days=90, **kwargs)
    assert len(calls) == len(cache) == 4


@pytest.mark.parametrize("status,code", [(401, "upstream_error"), (429, "rate_limited"),
                                        (503, "upstream_error"), (302, "upstream_error")])
def test_http_errors_are_sanitized_and_not_cached(status, code):
    cache, _, kwargs = harness(lambda r: httpx.Response(status, text="secret", headers={"Location": "https://elsewhere.test"}))
    with pytest.raises(source.FreshReleasesError, match=f"^{code}$"):
        source.fresh_releases("owner", **kwargs)
    assert not cache


@pytest.mark.parametrize("payload", [{}, {"payload": {}}, {"payload": {"releases": [None]}},
                                     {"payload": {"releases": [{}] * (source.MAX_RELEASES + 1)}}])
def test_malformed_or_overlarge_row_sets_not_cached(payload):
    cache, _, kwargs = harness(lambda r: httpx.Response(200, json=payload))
    with pytest.raises(source.FreshReleasesError, match="upstream_error"):
        source.fresh_releases("owner", **kwargs)
    assert not cache


def test_stream_size_limit_timeout_and_pacing_refusal(monkeypatch):
    cache, limiter, kwargs = harness(lambda r: httpx.Response(200, content=b" " * 101))
    monkeypatch.setattr(source, "MAX_RESPONSE_BYTES", 100)
    with pytest.raises(source.FreshReleasesError, match="upstream_error"):
        source.fresh_releases("owner", **kwargs)

    def timeout(request):
        raise httpx.ReadTimeout("secret", request=request)
    kwargs["client"] = httpx.Client(transport=httpx.MockTransport(timeout))
    with pytest.raises(source.FreshReleasesError, match="^timeout$"):
        source.fresh_releases("owner", **kwargs)
    limiter.allowed = False
    with pytest.raises(source.FreshReleasesError, match="rate_limited"):
        source.fresh_releases("owner", **kwargs)
    assert not cache


def test_stale_cache_retained_on_failure_and_corrupt_cache_refetched():
    cache, _, kwargs = harness(lambda r: httpx.Response(503))
    key = source.cache_key("owner", "secret", 30)
    previous = {"at": 0, "body": body()}
    cache[key] = deepcopy(previous)
    with pytest.raises(source.FreshReleasesError):
        source.fresh_releases("owner", **kwargs)
    assert cache[key] == previous
    cache[key] = {"at": source.time.time(), "body": {}}
    kwargs["client"] = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body())))
    assert len(source.fresh_releases("owner", **kwargs)) == 8


def test_concurrent_readers_share_success():
    entered, release = Event(), Event()
    calls = []

    def handler(request):
        calls.append(request)
        entered.set()
        assert release.wait(5)
        return httpx.Response(200, json=body())

    _, _, kwargs = harness(handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(source.fresh_releases, "owner", **kwargs)
        assert entered.wait(5)
        second = pool.submit(source.fresh_releases, "owner", **kwargs)
        release.set()
        assert first.result(5) == second.result(5)
    assert len(calls) == 1


def test_budget_spent_waiting_for_limiter_prevents_http_request(monkeypatch):
    cache, limiter, kwargs = harness(lambda request: pytest.fail("request after deadline"))
    clock = [0.0]
    monkeypatch.setattr(source.time, "monotonic", lambda: clock[0])

    def admit(*args):
        clock[0] += source.REQUEST_BUDGET + 1
        return True
    limiter.admit = admit
    with pytest.raises(source.FreshReleasesError, match="^timeout$"):
        source.fresh_releases("owner", **kwargs)
    assert not cache


def test_total_stream_deadline_prevents_cache_write(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(source.time, "monotonic", lambda: clock[0])

    class SlowBody(httpx.SyncByteStream):
        def __iter__(self):
            clock[0] = source.REQUEST_BUDGET + 1
            yield json.dumps(body()).encode()

    cache, _, kwargs = harness(lambda r: httpx.Response(200, stream=SlowBody()))
    with pytest.raises(source.FreshReleasesError, match="^timeout$"):
        source.fresh_releases("owner", **kwargs)
    assert not cache
