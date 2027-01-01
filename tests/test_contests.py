import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import app
from core import middleware, runtime
from core.rate_limit import RateLimitResult
from models.stats import StatsResponse
from services import canonical_mapper
from services.decoders.common import ResponseDecoder


class ContestDecoderTests(unittest.TestCase):
    def test_decode_contest_ranking_keeps_attended_history(self):
        response = ResponseDecoder.decode_contest_ranking(
            {
                "data": {
                    "userContestRanking": {
                        "attendedContestsCount": 2,
                        "rating": 1510.4,
                        "globalRanking": 12345,
                        "totalParticipants": 100000,
                        "topPercentage": 12.35,
                        "badge": {"name": "Knight"},
                    },
                    "userContestRankingHistory": [
                        {
                            "attended": False,
                            "rating": 1400,
                            "ranking": 0,
                            "trendDirection": "SAME",
                            "problemsSolved": 0,
                            "totalProblems": 4,
                            "finishTimeInSeconds": 0,
                            "contest": {"title": "Weekly Contest 1", "startTime": 1700000000},
                        },
                        {
                            "attended": True,
                            "rating": 1450.5,
                            "ranking": 1000,
                            "trendDirection": "UP",
                            "problemsSolved": 3,
                            "totalProblems": 4,
                            "finishTimeInSeconds": 3600,
                            "contest": {"title": "Weekly Contest 2", "startTime": 1700600000},
                        },
                        {
                            "attended": True,
                            "rating": 1510.4,
                            "ranking": 800,
                            "trendDirection": "UP",
                            "problemsSolved": 4,
                            "totalProblems": 4,
                            "finishTimeInSeconds": 3600,
                            "contest": {"title": "Biweekly Contest 1", "startTime": 1701200000},
                        },
                    ],
                }
            }
        )

        contests = canonical_mapper.contests_from(response)

        self.assertEqual(response.status, "success")
        self.assertEqual(contests.count, 2)
        self.assertEqual(len(contests.history), 2)
        self.assertEqual(contests.history[0].name, "Weekly Contest 2")
        self.assertEqual(contests.history[0].problemsSolved, 3)
        self.assertEqual(contests.history[1].rating, 1510.4)
        self.assertEqual(contests.rank, "Knight")

    def test_decode_contest_ranking_tolerates_missing_history(self):
        response = ResponseDecoder.decode_contest_ranking(
            {
                "data": {
                    "userContestRanking": {
                        "attendedContestsCount": 0,
                        "rating": 0,
                        "globalRanking": 0,
                        "totalParticipants": 0,
                        "badge": None,
                    },
                    "userContestRankingHistory": None,
                }
            }
        )

        self.assertEqual(response.status, "success")
        self.assertEqual(response.contestHistory, [])

    def test_unrated_contest_does_not_affect_a_rated_user(self):
        response = ResponseDecoder.decode_contest_ranking(
            {
                "data": {
                    "userContestRanking": {
                        "attendedContestsCount": 1,
                        "rating": 1450.0,
                        "globalRanking": 500,
                        "totalParticipants": 1000,
                        "badge": None,
                    },
                    "userContestRankingHistory": [
                        history_entry("Weekly Contest 1", rating=1500.0, ranking=0),
                        history_entry("Weekly Contest 2", rating=1450.0, ranking=900),
                    ],
                }
            }
        )

        contests = canonical_mapper.contests_from(response)
        rating = canonical_mapper.rating_from(contests)

        self.assertEqual(contests.count, 1)
        self.assertEqual(contests.maxRating, 1450.0)
        self.assertEqual([h.rating for h in contests.history], [None, 1450.0])
        self.assertEqual([p.contestName for p in rating.history], ["Weekly Contest 2"])


def history_entry(title, rating, ranking):
    return {
        "attended": True,
        "rating": rating,
        "ranking": ranking,
        "trendDirection": "NONE",
        "problemsSolved": 0,
        "totalProblems": 4,
        "finishTimeInSeconds": 0,
        "contest": {"title": title, "startTime": 1797129000},
    }


class ContestEndpointTests(unittest.IsolatedAsyncioTestCase):
    """Run the real route, client, decoder and status middleware on LeetCode payloads."""

    async def get(self, path, upstream):
        """``upstream`` maps the request's query text to an httpx.Response."""
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: upstream(json.loads(request.content)["query"]))

        async def nothing(*args, **kwargs):
            return None

        async def allowed(*args, **kwargs):
            return RateLimitResult(True)

        with (
            patch.object(runtime.httpx, "AsyncClient", lambda **kwargs: real_client(transport=transport)),
            patch("core.middleware.redis_enabled", return_value=True),
            patch("core.middleware.get_json_many", AsyncMock(return_value=[None, None])),
            patch("core.middleware.set_json", nothing),
            patch("core.middleware.CacheRateLimitMiddleware._check_limits", allowed),
            patch("core.source.redis_enabled", return_value=False),
            patch("core.source.get_json", nothing),
            patch("core.source.set_json_if_newer", nothing),
        ):
            async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                return await http.get(path)

    @staticmethod
    def unrated(history):
        return lambda query: httpx.Response(200, json={"data": {
            "matchedUser": {"username": "alice"},
            "userContestRanking": None,
            "userContestRankingHistory": history,
        }})

    async def test_attended_but_unrated_user(self):
        upstream = self.unrated([history_entry("Weekly Contest 532", rating=1500.0, ranking=0)])

        response = await self.get("/alice/contests", upstream)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["attendedContestsCount"], 1)
        self.assertEqual(body["data"]["count"], 1)
        self.assertIsNone(body["data"]["rating"])
        self.assertIsNone(body["data"]["maxRating"])
        self.assertIsNone(body["data"]["topPercentage"])
        self.assertEqual(body["data"]["history"][0]["name"], "Weekly Contest 532")
        self.assertIsNone(body["data"]["history"][0]["ranking"])
        self.assertIsNone(body["data"]["history"][0]["problemsSolved"])

        response = await self.get("/alice/rating", upstream)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"], {"current": None, "max": None, "history": []})

    def provisional(self, base_response):
        contests = self.unrated([history_entry("Weekly Contest 532", rating=1500.0, ranking=0)])
        return lambda query: base_response if "userContestBaseRating" in query else contests(query)

    async def test_new_contestant_gets_the_provisional_rating(self):
        upstream = self.provisional(httpx.Response(200, json={"data": {
            "userContestBaseRating": {"rating": 1480.0, "attendedContestsCount": 1}}}))

        body = (await self.get("/alice/contests", upstream)).json()
        self.assertEqual(body["rating"], 1480.0)
        self.assertEqual((body["data"]["rating"], body["data"]["maxRating"], body["data"]["count"]), (1480.0, 1480.0, 1))
        self.assertIsNone(body["data"]["history"][0]["rating"])
        self.assertNotIn("meta", body)
        body = (await self.get("/alice/rating", upstream)).json()
        self.assertEqual(body["data"], {"current": 1480.0, "max": 1480.0, "history": []})

    async def test_failed_provisional_rating_keeps_contests_and_is_not_cached(self):
        response = await self.get("/alice/contests", self.provisional(httpx.Response(400, json={"errors": []})))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["count"], 1)
        self.assertIsNone(response.json()["data"]["rating"])
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_topics_and_summary_do_not_hide_failures(self):
        profile = {"data": {"allQuestionsCount": [], "matchedUser": {
            "username": "alice", "profile": {}, "submitStats": {"totalSubmissionNum": [], "acSubmissionNum": []}}}}

        def upstream(query):
            if "getUserProfile" in query:
                return httpx.Response(200, json=profile)
            return httpx.Response(500, text="down")

        self.assertEqual((await self.get("/alice/topics", upstream)).status_code, 502)
        with patch("routes.summary.fetch_user_stats", return_value=(StatsResponse.error("success", "retrieved"), None)):
            response = await self.get("/alice", upstream)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["meta"]["source"]["status"], "partial")
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_user_without_contests(self):
        response = await self.get("/alice/contests", self.unrated([]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["count"], 0)
        self.assertEqual(response.json()["data"]["history"], [])

    async def test_missing_user_is_404(self):
        def upstream(query):
            # LeetCode only reports a missing user when the query asks for matchedUser.
            data = {"userContestRanking": None, "userContestRankingHistory": []}
            if "matchedUser" not in query:
                return httpx.Response(200, json={"data": data})
            return httpx.Response(200, json={
                "errors": [{"message": "That user does not exist."}],
                "data": {"matchedUser": None, **data},
            })

        for path in ("/nobody/contests", "/nobody/rating", "/nobody/topics"):
            with self.subTest(path=path):
                self.assertEqual((await self.get(path, upstream)).status_code, 404)

    async def test_private_calendar_is_403_and_not_a_missing_user(self):
        def upstream(query):
            return httpx.Response(200, json={
                "errors": [{"message": "no permission to check the calendar."}],
                "data": {"matchedUser": None},
            })

        with patch("core.middleware._is_invalid_user", wraps=middleware._is_invalid_user) as invalid:
            response = await self.get("/alice/heatmap", upstream)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["message"], "submission calendar is private")
        self.assertEqual(response.headers["cache-control"], "no-store")
        # A positive result would block every endpoint for this user.
        self.assertFalse(invalid(*invalid.call_args.args))

    async def test_upstream_failure_is_502(self):
        for path in ("/alice/contests", "/alice/rating"):
            with self.subTest(path=path):
                response = await self.get(path, lambda query: httpx.Response(500, text="down"))
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.headers["cache-control"], "no-store")


if __name__ == "__main__":
    unittest.main()
