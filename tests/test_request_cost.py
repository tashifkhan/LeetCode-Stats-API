"""What a request costs: store calls, upstream calls and time to the response."""

import asyncio

import fakeredis
import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from core import cache, middleware, runtime
from core.runtime import RequestBudgetMiddleware as Budget


class FakeRedis:
    """Counts commands and keeps string values, like the real store."""

    def __init__(self):
        self.data, self.calls = {}, []

    async def mget(self, keys):
        self.calls.append(("mget", tuple(keys)))
        return [self.data.get(key) for key in keys]

    async def get(self, key):
        self.calls.append(("get", key))
        return self.data.get(key)

    async def setex(self, key, ttl, value):
        self.calls.append(("setex", key))
        self.data[key] = value
        return True

    async def set(self, key, value, ex=None, nx=False):
        self.calls.append(("set", key))
        return True

    async def eval(self, script, numkeys, *args):
        self.calls.append(("eval", numkeys))
        return [1, 0, 0]

    def names(self):
        return [name for name, _ in self.calls]


@pytest.fixture
def store(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cache, "get_redis", lambda: fake)
    if hasattr(cache, "_oracle_url"):
        monkeypatch.setattr(cache, "_oracle_url", lambda: None)
    monkeypatch.setattr(middleware, "redis_enabled", lambda: True)
    return fake


def _app(served):
    app = FastAPI()

    # Included routers are nested in newer FastAPI versions, like the docs router.
    files = APIRouter()

    @files.get("/robots.txt")
    async def robots():
        return {"real": True}

    app.include_router(files)

    @app.get("/{username}")
    async def summary(username: str):
        served.append(username)
        return {"status": "success", "username": username}

    @app.get("/{username}/profile")
    async def profile(username: str):
        served.append(username)
        if username == "ghost":
            raise HTTPException(404, "User not found")
        return {"status": "success", "username": username}

    app.add_middleware(middleware.CacheRateLimitMiddleware, platform="test")
    app.add_middleware(Budget)
    return app


def test_unknown_path_does_not_mark_the_user_unknown(store):
    served = []
    with TestClient(_app(served)) as client:
        assert client.get("/alice/nope").status_code == 404
        assert client.get("/alice/profile").status_code == 200
        assert client.get("/ghost/profile").status_code == 404
        repeat = client.get("/ghost/profile")
    assert repeat.headers["x-cache"] == "NEGATIVE-HIT"
    assert served == ["alice", "ghost"]


@pytest.mark.parametrize("path", ["/ads.txt", "/.env", "/wp-login.php", "/sw.js", "/index.html", "/favicon.png"])
def test_crawler_files_never_reach_the_username_route(store, path):
    served = []
    with TestClient(_app(served)) as client:
        response = client.get(path)
    assert response.status_code == 404
    assert "s-maxage=86400" in response.headers["cache-control"]
    assert served == [] and store.calls == []


def test_a_served_file_skips_the_store(store):
    served = []
    with TestClient(_app(served)) as client:
        assert client.get("/robots.txt").json() == {"real": True}
    assert served == [] and store.calls == []


@pytest.mark.parametrize("handle", ["al.ice", "alex.png", "alex.json", "alex.js"])
def test_dotted_handles_are_looked_up_cached_and_limited(store, monkeypatch, handle):
    from core import rate_limit

    if hasattr(rate_limit, "_enabled"):
        monkeypatch.setattr(rate_limit, "_enabled", lambda: True)
    served = []
    with TestClient(_app(served)) as client:
        summary = client.get(f"/{handle}")
        if not middleware.HANDLES_MAY_HAVE_DOTS:
            assert summary.status_code == 404 and served == []
            return
        assert summary.headers["x-cache"] == "MISS"
        assert client.get(f"/{handle}").headers["x-cache"] == "HIT"
        assert client.get(f"/{handle}/profile").headers["x-cache"] == "MISS"
        assert served == [handle, handle]

        async def refused(*args):
            return [0, 30, 1]

        store.eval = refused
        assert client.get(f"/{handle}/other").status_code == 429


def test_store_calls_per_hit_and_miss(store, monkeypatch):
    from core import rate_limit

    if hasattr(rate_limit, "_enabled"):
        monkeypatch.setattr(rate_limit, "_enabled", lambda: True)
    with TestClient(_app([])) as client:
        client.get("/alice/profile")
        assert store.names() == ["mget", "eval", "setex"]
        store.calls.clear()
        assert client.get("/alice/profile").headers["x-cache"] == "HIT"
        assert store.names() == ["mget"]


def test_response_is_sent_before_the_store_write_finishes_in_time(store):
    events = []
    write = store.setex

    async def slow_write(key, ttl, value):
        events.append("write started")
        await asyncio.sleep(0.02)
        await write(key, ttl, value)
        events.append("write finished")
        return True

    store.setex = slow_write

    async def call():
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.body" and not message.get("more_body"):
                events.append("sent")

        await _app([])({
            "type": "http", "method": "GET", "path": "/alice/profile", "raw_path": b"/alice/profile",
            "query_string": b"", "headers": [], "client": ("1.2.3.4", 1), "server": ("test", 80),
            "scheme": "http", "http_version": "1.1", "root_path": "",
        }, receive, send)
        events.append("app returned")

    asyncio.run(call())
    # Vercel may freeze the instance once the app returns.
    assert events == ["sent", "write started", "write finished", "app returned"]


def test_stalled_deferred_write_is_bounded(monkeypatch):
    monkeypatch.setattr(runtime, "DEFERRED_GRACE_SECONDS", 0.02)

    async def stalled():
        await asyncio.sleep(60)

    async def run():
        current = runtime.RequestState(0.0, None)
        current.deferred.append(stalled)
        await asyncio.wait_for(runtime.run_deferred(current), 1)
        assert current.deferred == []

    asyncio.run(run())


def _real_app_store(monkeypatch):
    """One Redis that runs the scripts, shared by consecutive requests to the real app."""
    from core import source

    server = fakeredis.FakeServer()
    monkeypatch.setattr(cache, "get_redis", lambda: fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    monkeypatch.setattr(cache, "_oracle_url", lambda: None)
    monkeypatch.setattr(middleware, "redis_enabled", lambda: True)
    monkeypatch.setattr(source, "redis_enabled", lambda: True)
    return fakeredis.FakeRedis(server=server, decode_responses=True)


YEARS = {2023: '{"1672531200": 2}', 2024: '{"1704067200": 4}'}
GOOD = {f"y{year}": {"submissionCalendar": value} for year, value in YEARS.items()}
ERROR_2023 = [{"message": "timeout", "path": ["matchedUser", "y2023"]}]


REAL_CLIENT = runtime.httpx.AsyncClient  # kept, so a test can swap the replies twice
VALID = object()  # None is a reply worth testing, so it cannot mean "default"


def _leetcode(monkeypatch, *, base=VALID, batch=None, single=None):
    """Answer LeetCode's three heatmap queries at the transport, and count them."""
    import json

    import httpx

    calls = {"base": 0, "batch": 0, "single": []}

    def handler(request):
        body = json.loads(request.content)
        if "getUserYearHeatmaps" in body["query"]:
            calls["batch"] += 1
            return batch or httpx.Response(200, json={"data": {"matchedUser": GOOD}})
        if "getUserYearHeatmap" in body["query"]:
            year = body["variables"]["year"]
            calls["single"].append(year)
            return single or httpx.Response(200, json={"data": {"matchedUser": {
                "userCalendar": {"submissionCalendar": YEARS[year]}}}})
        calls["base"] += 1
        calendar = {"submissionCalendar": "{}", "activeYears": [2023, 2024]} if base is VALID else base
        return httpx.Response(200, json={"data": {"matchedUser": {"username": "alice", "userCalendar": calendar}}})

    monkeypatch.setattr(
        runtime.httpx, "AsyncClient", lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(handler))
    )
    return calls


def _reply(status=200, user=None, errors=None):
    import httpx

    return httpx.Response(status, json={"data": {"matchedUser": user}, **({"errors": errors} if errors else {})})


def _heatmap_twice():
    from app import app

    with TestClient(app) as client:
        return client.get("/alice/heatmap"), client.get("/alice/heatmap")


@pytest.mark.parametrize("batch, singles", [
    (None, []),
    (_reply(500), [2023, 2024]),
    (_reply(user={**GOOD, "y2023": None}), [2023]),
    (_reply(user={"y2024": GOOD["y2024"]}), [2023]),
    (_reply(user={**GOOD, "y2023": {"submissionCalendar": "not json"}}), [2023]),
    (_reply(user={**GOOD, "y2023": {"submissionCalendar": '{"abc": 2}'}}), [2023]),
    (_reply(user={**GOOD, "y2023": {"submissionCalendar": '{"1672531200": -2}'}}), [2023]),
    # An error counts even beside a calendar that looks valid.
    (_reply(user={**GOOD, "y2023": {"submissionCalendar": "{}"}}, errors=ERROR_2023), [2023]),
    (_reply(user=GOOD, errors=[{"message": "timeout"}]), [2023, 2024]),
    # An error on one year must not throw away the other.
    (_reply(user={**GOOD, "y2023": None}, errors=ERROR_2023), [2023]),
])
def test_heatmap_asks_again_only_for_missing_years(monkeypatch, batch, singles):
    _real_app_store(monkeypatch)
    calls = _leetcode(monkeypatch, batch=batch)
    first, second = _heatmap_twice()
    assert first.status_code == 200
    assert first.json()["data"]["totalSubmissions"] == 6
    assert sorted(calls["single"]) == singles
    assert second.headers["x-cache"] == "HIT"


def test_heatmap_with_a_missing_year_is_never_stored(monkeypatch):
    redis = _real_app_store(monkeypatch)
    calls = _leetcode(
        monkeypatch,
        batch=_reply(user={**GOOD, "y2023": None}),
        single=_reply(user={"userCalendar": None}),
    )
    first, second = _heatmap_twice()
    for response in (first, second):
        assert response.headers["x-cache"] == "MISS"
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["meta"]["source"]["status"] == "partial"
    # The second request asked LeetCode again instead of reading a stored fault.
    assert calls["batch"] == 1 and calls["single"] == [2023, 2023]
    years = next(value for value in map(redis.get, _source_entries(redis)) if '"1704067200"' in value)
    assert '"2024":' in years and '"2023":' not in years


@pytest.mark.parametrize("batch", [
    _reply(401), _reply(403), _reply(429),
    _reply(errors=[{"message": "slow down", "extensions": {"code": "RATE_LIMITED"}}]),
    _reply(errors=[{"message": "Too many requests"}]),
])
def test_a_refused_batch_is_not_retried_year_by_year(monkeypatch, batch):
    _real_app_store(monkeypatch)
    calls = _leetcode(monkeypatch, batch=batch)
    first, _second = _heatmap_twice()
    assert first.headers["cache-control"] == "no-store"
    assert calls["single"] == []


@pytest.mark.parametrize("base", [
    None,
    {"submissionCalendar": None, "activeYears": [2023]},
    {"submissionCalendar": '{"abc": 2}', "activeYears": [2023]},
    {"submissionCalendar": "{}", "activeYears": None},
])
def test_a_missing_base_calendar_is_an_error(monkeypatch, base):
    _real_app_store(monkeypatch)
    calls = _leetcode(monkeypatch, base=base)
    first, second = _heatmap_twice()
    for response in (first, second):
        assert response.status_code == 502
        assert response.headers["cache-control"] == "no-store"
    assert calls["base"] == 2


PRIVATE = [{"message": "no permission to check the calendar."}]
MISSING = [{"message": "That user does not exist."}]


@pytest.mark.parametrize("errors, status", [(PRIVATE, 403), (MISSING, 404)])
@pytest.mark.parametrize("batch_knows", [True, False])
def test_a_definite_answer_for_the_years_ends_the_request(monkeypatch, errors, status, batch_knows):
    """The base calendar can still be stored from when the calendar was public."""
    redis = _real_app_store(monkeypatch)
    definite = _reply(errors=errors)
    calls = _leetcode(monkeypatch, batch=definite if batch_knows else _reply(500), single=definite)
    first, _second = _heatmap_twice()
    assert first.status_code == status
    assert first.headers["cache-control"] == "no-store"
    assert redis.keys("cache:*") == []
    if batch_knows:
        assert calls["single"] == []


def _source_entries(redis):
    """Entries that still hold data. A withdrawn one is kept empty."""
    keys = [key for key in redis.keys("source:v1:*") if not key.endswith(":lease")]
    return [key for key in keys if not redis.get(key).endswith('"data":null}')]


@pytest.mark.parametrize("errors, status", [(PRIVATE, 403), (MISSING, 404)])
def test_a_definite_answer_forgets_the_base_calendar(monkeypatch, errors, status):
    redis = _real_app_store(monkeypatch)
    _leetcode(monkeypatch)
    from app import app

    with TestClient(app) as client:
        assert client.get("/alice/heatmap?view=year&year=2023").status_code == 200
        assert len(_source_entries(redis)) == 2  # base and batch
    # Neither the stored base nor one fetched by the same request may stay.
    for _ in range(2):
        for key in redis.keys("source:v1:*"):
            if key.endswith(":lease"):
                redis.delete(key)
        batch = next((key for key in _source_entries(redis) if '"1672531200"' in redis.get(key)), None)
        if batch:
            redis.delete(batch)
        _leetcode(monkeypatch, batch=_reply(errors=errors))
        with TestClient(app) as client:
            assert client.get("/alice/heatmap").status_code == status
        assert _source_entries(redis) == []


def test_stored_years_are_not_reused_after_the_calendar_goes_private(monkeypatch):
    from app import app

    redis = _real_app_store(monkeypatch)

    def leases_expire():
        for key in redis.keys("*:lease"):
            redis.delete(key)

    with TestClient(app) as client:
        _leetcode(monkeypatch, batch=_reply(500))
        assert client.get("/alice/heatmap?view=year&year=2023").status_code == 200
        _age_all(redis)  # younger data is served without asking
        _leetcode(monkeypatch, batch=_reply(errors=PRIVATE))
        assert client.get("/alice/heatmap").status_code == 403
        leases_expire()
        calls = _leetcode(monkeypatch, batch=_reply(500), single=_reply(errors=PRIVATE))
        response = client.get("/alice/heatmap")
    assert response.status_code == 403
    assert calls["base"] == 1 and calls["single"] != []


FRESH = {f"y{year}": {"submissionCalendar": value} for year, value in
         {2023: '{"1672531200": 1}', 2024: '{"1704067200": 9}'}.items()}


@pytest.mark.parametrize("batch, single, total", [
    # 2023 fails and 2024 is new: old 2 plus new 9.
    (_reply(user={**FRESH, "y2023": None}), _reply(500), 11),
    # Everything fails or is refused: both old years, 2 plus 4.
    (_reply(500), _reply(500), 6),
    (_reply(429), None, 6),
])
def test_old_data_fills_only_the_years_that_fail(monkeypatch, batch, single, total):
    from app import app

    redis = _real_app_store(monkeypatch)
    with TestClient(app) as client:
        _leetcode(monkeypatch)
        assert client.get("/alice/heatmap?view=year&year=2023").status_code == 200
        _age_all(redis)
        _leetcode(monkeypatch, batch=batch, single=single)
        response = client.get("/alice/heatmap")
    assert response.json()["data"]["totalSubmissions"] == total
    assert response.json()["meta"]["source"]["status"] == "stale"
    assert response.headers["cache-control"] == "no-store"


def test_a_rate_limit_on_one_year_keeps_the_others(monkeypatch):
    _real_app_store(monkeypatch)
    limited = [{"message": "Too many requests", "path": ["matchedUser", "y2023"]}]
    calls = _leetcode(monkeypatch, batch=_reply(user={**GOOD, "y2023": None}, errors=limited))
    first, _second = _heatmap_twice()
    assert first.json()["data"]["totalSubmissions"] == 4
    assert first.headers["cache-control"] == "no-store"
    assert calls["batch"] == 1  # the second request asks for 2023 alone
    assert calls["single"] == [2023]


def test_only_the_limited_year_is_not_asked_for_again(monkeypatch):
    _real_app_store(monkeypatch)
    monkeypatch.setitem(YEARS, 2025, '{"1735689600": 8}')
    errors = [
        {"message": "Too many requests", "path": ["matchedUser", "y2023"]},
        {"message": "timeout", "path": ["matchedUser", "y2025"]},
    ]
    calls = _leetcode(
        monkeypatch,
        base={"submissionCalendar": "{}", "activeYears": [2023, 2024, 2025]},
        batch=_reply(user={"y2023": None, "y2024": GOOD["y2024"], "y2025": None}, errors=errors),
    )
    with TestClient(_leetcode_app()) as client:
        body = client.get("/alice/heatmap").json()
    assert calls["single"] == [2025]
    assert body["data"]["totalSubmissions"] == 4 + 8


def _leetcode_app():
    from app import app

    return app


def test_one_slow_year_does_not_hide_the_others(monkeypatch):
    """The batch waits for its slowest year, so it times out as a whole."""
    import json
    import time

    import httpx

    from services import client as leetcode

    _real_app_store(monkeypatch)
    monkeypatch.setattr(leetcode, "BATCH_SECONDS", 0.05)
    monkeypatch.setattr(leetcode, "RESPONSE_RESERVE", 0.3)
    monkeypatch.setattr(runtime, "REQUEST_BUDGET_SECONDS", 0.8)

    async def handler(request):
        body = json.loads(request.content)
        if "getUserYearHeatmaps" in body["query"] or body["variables"].get("year") == 2023:
            await asyncio.sleep(60)
        if "getUserYearHeatmap" in body["query"]:
            return _reply(user={"userCalendar": GOOD["y2024"]})
        return _reply(user={"username": "alice", "userCalendar": {"submissionCalendar": "{}", "activeYears": [2023, 2024]}})

    monkeypatch.setattr(runtime.httpx, "AsyncClient", lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(handler)))
    started = time.monotonic()
    with TestClient(_leetcode_app()) as client:
        response = client.get("/alice/heatmap")
    assert response.status_code == 200
    assert response.json()["data"]["totalSubmissions"] == 4
    assert response.headers["cache-control"] == "no-store"
    assert time.monotonic() - started < 2


def test_a_private_base_calendar_forgets_the_years(monkeypatch):
    import httpx

    from app import app

    redis = _real_app_store(monkeypatch)
    with TestClient(app) as client:
        _leetcode(monkeypatch)
        assert client.get("/alice/heatmap?view=year&year=2023").status_code == 200
        assert len(_source_entries(redis)) == 2
        _age_all(redis)
        private = httpx.MockTransport(lambda request: _reply(errors=PRIVATE))
        monkeypatch.setattr(runtime.httpx, "AsyncClient", lambda **kwargs: REAL_CLIENT(transport=private))
        assert client.get("/alice/heatmap").status_code == 403
    assert _source_entries(redis) == []


def test_good_years_are_kept_while_another_one_fails(monkeypatch):
    from app import app

    redis = _real_app_store(monkeypatch)
    with TestClient(app) as client:
        # 2023 fails now, 2024 fails later. Each falls back to its own last answer.
        _leetcode(monkeypatch, batch=_reply(user={**GOOD, "y2023": None}), single=_reply(500))
        assert client.get("/alice/heatmap").json()["data"]["totalSubmissions"] == 4
        _age_all(redis)
        _leetcode(monkeypatch, batch=_reply(user={**FRESH, "y2024": None}), single=_reply(500))
        response = client.get("/alice/heatmap")
        assert response.json()["data"]["totalSubmissions"] == 1 + 4
        assert response.headers["cache-control"] == "no-store"
        # Storing the new 2023 must not have dropped the old 2024.
        _age_all(redis, 400)
        _leetcode(monkeypatch, batch=_reply(500), single=_reply(500))
        assert client.get("/alice/heatmap").json()["data"]["totalSubmissions"] == 1 + 4


def test_a_new_active_year_keeps_the_stored_ones(monkeypatch):
    from app import app

    redis = _real_app_store(monkeypatch)
    monkeypatch.setitem(YEARS, 2025, '{"1735689600": 8}')
    with TestClient(app) as client:
        _leetcode(monkeypatch)
        assert client.get("/alice/heatmap?view=year&year=2023").status_code == 200
        _age_all(redis)
        base = {"submissionCalendar": "{}", "activeYears": [2023, 2024, 2025]}
        new_year = {"y2025": {"submissionCalendar": YEARS[2025]}}
        _leetcode(monkeypatch, base=base, batch=_reply(user=new_year), single=_reply(500))
        response = client.get("/alice/heatmap")
    assert response.json()["data"]["totalSubmissions"] == 2 + 4 + 8
    assert response.json()["meta"]["source"]["status"] == "stale"


def _aged(entry, seconds):
    entry["at"] -= seconds
    for part in entry["data"].values():
        if isinstance(part, dict) and "at" in part:
            part["at"] -= seconds
    return entry


def _age_all(redis, seconds=1000):
    import json

    for key in redis.keys("source:v1:*"):
        if key.endswith(":lease"):
            redis.delete(key)
        else:
            entry = _aged(json.loads(redis.get(key)), seconds)
            redis.set(key, json.dumps(entry, separators=(",", ":")))


async def _age(redis, seconds=1000):
    """Make the stored entry old enough to refresh, and let its lease run out."""
    keys = await redis.keys("source:v1:*")
    for lease in [key for key in keys if key.endswith(":lease")]:
        await redis.delete(lease)
    key = next(key for key in keys if not key.endswith(":lease"))
    entry = await cache.get_json(key)
    await redis.set(key, cache.json.dumps({**entry, "at": entry["at"] - seconds}, separators=(",", ":")))
    return key


async def _fail(source, status):
    async def fails():
        raise HTTPException(status, "no")

    current = _request_state()
    token = runtime.state.set(current)
    try:
        return await source.source("k", fails)
    finally:
        await runtime.run_deferred(current)
        runtime.state.reset(token)


@pytest.mark.parametrize("status", [403, 404])
def test_old_data_never_hides_a_definite_answer(monkeypatch, status):
    from core import source

    async def run():
        redis = _real_store(monkeypatch)
        monkeypatch.setattr(source, "redis_enabled", lambda: True)
        current = _request_state()
        await _fetch(source, "old", current)
        await _flush(current)
        key = await _age(redis)
        assert await _fail(source, 502) == "old"  # an outage may use old data
        with pytest.raises(HTTPException) as error:
            await _fail(source, status)
        assert error.value.status_code == status
        # A later outage must not bring it back.
        assert (await cache.get_json(key))["data"] is None
        with pytest.raises(HTTPException) as error:
            await _fail(source, 502)
        assert error.value.status_code == 502

    asyncio.run(run())


def test_a_slower_request_cannot_restore_withdrawn_data(monkeypatch):
    from core import source

    async def run():
        redis = _real_store(monkeypatch)
        monkeypatch.setattr(source, "redis_enabled", lambda: True)
        slow = _request_state()
        assert await _fetch(source, "private", slow) == "private"
        with pytest.raises(HTTPException):
            await _fail(source, 403)
        await _flush(slow)
        for lease in await redis.keys("*:lease"):
            await redis.delete(lease)
        with pytest.raises(HTTPException) as error:
            await _fail(source, 502)
        assert error.value.status_code == 502
        # Public again: a later fetch is stored and served as usual.
        later = _request_state()
        assert await _fetch(source, "public", later) == "public"
        await _flush(later)
        assert await _fetch(source, "unused", _request_state()) == "public"

    asyncio.run(run())


def test_an_answer_already_on_its_way_loses_to_a_refusal(monkeypatch):
    from core import source

    async def run():
        redis = _real_store(monkeypatch)
        monkeypatch.setattr(source, "redis_enabled", lambda: True)

        async def slow():
            with pytest.raises(HTTPException):
                await _fail(source, 403)
            await asyncio.sleep(0.01)
            return "private"

        current = _request_state()
        token = runtime.state.set(current)
        try:
            assert await source.source("k", slow) == "private"
        finally:
            await runtime.run_deferred(current)
            runtime.state.reset(token)
        key = next(key for key in await redis.keys("source:v1:*") if not key.endswith(":lease"))
        assert (await cache.get_json(key))["data"] is None

    asyncio.run(run())


def test_an_empty_calendar_is_a_valid_answer(monkeypatch):
    _real_app_store(monkeypatch)
    _leetcode(monkeypatch, base={"submissionCalendar": "{}", "activeYears": []})
    first, second = _heatmap_twice()
    assert first.status_code == 200 and first.json()["data"]["totalSubmissions"] == 0
    assert second.headers["x-cache"] == "HIT"


@pytest.mark.parametrize("path", ["/ghost", "/ghost/stats"])
def test_unknown_user_keeps_the_error_shape(store, monkeypatch, path):
    from app import app
    from services.client import LeetCodeAPI

    async def missing(query, variables, validate=None):
        return None, "user does not exist"

    monkeypatch.setattr(LeetCodeAPI, "_make_request_with_vars", staticmethod(missing))
    with TestClient(app) as client:
        response = client.get(path)
    assert response.status_code == 404
    assert "meta" not in response.json()


def test_large_envelopes_keep_the_same_json():
    import json

    from fastapi.encoders import jsonable_encoder

    from models.canonical import Heatmap, envelope_response, make_envelope
    from models.canonical.heatmap import HeatDay

    envelope = make_envelope("al\u00e9x", Heatmap(dailyContributions=[HeatDay(date="2024-01-01", count=3, level=1)]))
    expected = json.dumps(jsonable_encoder(envelope), ensure_ascii=False, separators=(",", ":")).encode()
    assert envelope_response(envelope).body == expected


def test_stored_bodies_are_compressed_and_round_trip():
    body = b'{"date":"2024-01-01","count":3,"level":1},' * 500
    stored = cache.encode_body(body)
    assert cache.decode_body(stored) == body
    assert len(stored) < len(body) / 10


def _real_store(monkeypatch):
    """A Redis that runs the Lua scripts."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(cache, "get_redis", lambda: redis)
    if hasattr(cache, "_oracle_url"):
        monkeypatch.setattr(cache, "_oracle_url", lambda: None)
    return redis


def test_rate_limit_script_on_redis(monkeypatch):
    from core import rate_limit

    if hasattr(rate_limit, "_enabled"):
        monkeypatch.setattr(rate_limit, "_enabled", lambda: True)

    async def run():
        redis = _real_store(monkeypatch)

        async def check():
            result = await rate_limit.check_rate_limits([("ip:x", 3, "ip"), ("handle:y", 2, "handle")], 60)
            return result.allowed, result.limited_by, result.limit

        assert await check() == (True, None, None)
        assert await check() == (True, None, None)
        assert 0 < await redis.ttl("rl:ip:x") <= 60
        assert await check() == (False, "handle", 2)
        # The handle backoff answers without charging the handle again.
        assert await check() == (False, "ip", 3)
        assert await redis.get("rl:handle:y") == "3"
        # A blocked IP charges nothing.
        assert await check() == (False, "ip", 3)
        assert await redis.get("rl:ip:x") == "4"
        first = await redis.ttl("backoff:ip:x")
        await redis.delete("backoff:ip:x")
        assert await check() == (False, "ip", 3)
        assert await redis.ttl("backoff:ip:x") > first
        # A new window clears the strikes.
        await redis.delete("backoff:ip:x", "rl:ip:x", "backoff:handle:y", "rl:handle:y")
        assert await check() == (True, None, None)
        assert await redis.get("violations:ip:x") is None

    asyncio.run(run())


def _request_state():
    import time

    return runtime.RequestState(time.monotonic() + 5, None)


async def _fetch(source, value, current):
    async def produce():
        return value

    token = runtime.state.set(current)
    try:
        return await source.source("k", produce)
    finally:
        runtime.state.reset(token)


async def _flush(current):
    token = runtime.state.set(current)
    try:
        await runtime.run_deferred(current)
    finally:
        runtime.state.reset(token)


def test_an_older_deferred_write_keeps_the_newer_entry(monkeypatch):
    from core import source

    monkeypatch.setattr(source, "redis_enabled", lambda: True)

    async def run():
        redis = _real_store(monkeypatch)
        first, second = _request_state(), _request_state()
        assert await _fetch(source, "old", first) == "old"
        # The second request finds the lease taken, stops waiting and fetches.
        assert await _fetch(source, "new", second) == "new"
        await _flush(second)
        await _flush(first)
        keys = [key for key in await redis.keys("source:v1:*") if not key.endswith(":lease")]
        assert len(keys) == 1
        assert (await cache.get_json(keys[0]))["data"] == "new"
        assert 0 < await redis.ttl(keys[0]) <= 3600

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["stalled", "refused"])
def test_a_failed_write_releases_the_lease(monkeypatch, failure):
    from core import source

    monkeypatch.setattr(source, "redis_enabled", lambda: True)
    monkeypatch.setattr(runtime, "DEFERRED_GRACE_SECONDS", 0.4)

    async def broken(*args):
        if failure == "stalled":
            await asyncio.sleep(60)

    monkeypatch.setattr(source, "set_json_if_newer", broken)

    async def run():
        redis = _real_store(monkeypatch)
        current = _request_state()
        await _fetch(source, "value", current)
        assert len(await redis.keys("*:lease")) == 1
        current.deadline = 0.0  # the request used its whole budget
        await asyncio.wait_for(_flush(current), 1)
        assert await redis.keys("*:lease") == []

    asyncio.run(run())


def test_telemetry_stays_inside_the_invocation_limit(monkeypatch):
    import time

    from core import analytics

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.test")
    monkeypatch.setattr(analytics, "INVOCATION_SECONDS", 0.1)
    sent = []

    async def stalled(self, payload):
        sent.append(payload)
        await asyncio.sleep(60)

    monkeypatch.setattr(analytics.AnalyticsMiddleware, "_send_now", stalled)

    async def call(delay):
        async def app(scope, receive, send):
            await asyncio.sleep(delay)

        scope = {"type": "http", "method": "GET", "path": "/alice", "query_string": b"", "headers": []}
        started = time.monotonic()
        await analytics.AnalyticsMiddleware(app, api="test", wait=True)(scope, None, None)
        return time.monotonic() - started

    assert asyncio.run(call(0)) < 1
    assert len(sent) == 1
    asyncio.run(call(0.15))  # nothing left, so no attempt
    assert len(sent) == 1
