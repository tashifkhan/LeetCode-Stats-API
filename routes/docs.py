"""Docs page settings for the LeetCode service.

Only values that differ per service belong here. Rendering and routes live in
``routes/docs_shared.py``, which is byte-identical in every stats API repository.
"""

from core.cache_control import BROWSER_MAX_AGE_SECONDS, CDN_MAX_AGE_SECONDS
from core.config import cache_rate_limit_settings as limits
from routes.docs_shared import (
    Endpoint,
    Limits,
    Site,
    build_docs_router,
    heatmap_params,
    svg_params,
)
from services.stats_svg import SVG_CACHE_SECONDS

# Real responses from 26 December 2026, with long lists cut short.
EXAMPLES = {
    "/{username}": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "totalSolved": 253,
            "totalActiveDays": 89,
            "totalContests": 51,
            "currentRating": 3686.191,
            "maxRating": 3686.191,
            "rank": "Guardian",
            "badgesCount": 1,
        },
    },
    "/{username}/profile": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "displayName": "Neal Wu",
            "username": "neal_wu",
            "avatar": "https://assets.leetcode.com/users/neal_wu/avatar_1737814509.png",
            "country": "United States",
            "countryFlag": None,
            "institution": None,
            "company": None,
            "bio": None,
            "websites": ["https://www.youtube.com/@NealWuProgramming"],
            "social": {"github": None, "twitter": "https://twitter.com/WuNeal", "linkedin": None},
            "verified": False,
        },
    },
    "/{username}/stats": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "totalSolved": 253,
            "totalQuestions": 4152,
            "acceptanceRate": 81.33,
            "byDifficulty": {"easy": 60, "medium": 141, "hard": 52},
            "topicAnalysis": [
                {"topic": "Array", "count": 158},
                {"topic": "String", "count": 62},
                {"topic": "Hash Table", "count": 61},
            ],
        },
    },
    "/{username}/topics": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": [
            {"topic": "Array", "count": 158},
            {"topic": "String", "count": 62},
            {"topic": "Hash Table", "count": 61},
        ],
    },
    "/{username}/contests": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "count": 51,
            "rating": 3686.191,
            "maxRating": 3686.191,
            "rank": "Guardian",
            "globalRanking": 2,
            "topPercentage": None,
            "history": [
                {
                    "name": "Weekly Contest 111",
                    "date": "2018-11-18",
                    "timestamp": 1542508200,
                    "rating": 1879.549,
                    "ranking": 11,
                    "problemsSolved": 4,
                    "totalProblems": 4,
                },
            ],
        },
    },
    "/{username}/rating": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "current": 3686.191,
            "max": 3686.191,
            "history": [{"timestamp": 1542508200, "rating": 1879.549, "contestName": "Weekly Contest 111"}],
        },
    },
    "/{username}/heatmap": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "totalSubmissions": 541,
            "totalActiveDays": 89,
            "currentStreak": 0,
            "longestStreak": 6,
            "maxDailySubmissions": 22,
            "firstActiveDate": "2018-11-17",
            "lastActiveDate": "2021-12-06",
            "dailyContributions": [{"date": "2018-11-17", "count": 5, "level": 1}],
            "yearlyContributions": [{"year": 2018, "totalSubmissions": 40, "activeDays": 8}],
            "availableYears": [2026, 2025, 2024],
            "view": "all",
            "year": None,
            "startDate": "2018-01-01",
            "endDate": "2026-12-25",
        },
    },
    "/{username}/badges": {
        "status": "success",
        "message": "retrieved",
        "platform": "leetcode",
        "username": "neal_wu",
        "cached": False,
        "data": {
            "count": 1,
            "active": None,
            "list": [
                {
                    "id": "10262589",
                    "name": "Guardian",
                    "icon": "/static/images/badges/guardian.png",
                    "level": None,
                },
            ],
        },
    },
}

SITE = Site(
    key="leetcode",
    name="LeetCode",
    accent="#ffa116",
    origin="https://leetcode-stats.tashif.codes",
    repo="tashifkhan/LeetCodeStatsAPI",
    param="username",
    handle="username",
    sample="neal_wu",
    title="LeetCode Stats API: profiles, contests and heatmaps",
    description=(
        "Free REST API for public LeetCode profiles. Get solved counts, contest rating, topics, "
        "badges and submission heatmaps as JSON, or an SVG card for a README."
    ),
    lede=(
        "Look up any public LeetCode profile over REST. You get solved problems by difficulty, "
        "contest rating history, topic counts, badges and a daily submission heatmap."
    ),
    about=(
        "LeetCode has no documented public API, so this service sends the same GraphQL queries as "
        "LeetCode's profile page. A user who hides the submission calendar gets an empty heatmap."
    ),
    quickstart="/{username}/stats",
    platform_owner="LeetCode",
    card_shows="the total solved count, a bar for each difficulty and the top topics",
    exclude_what="topics",
    examples_date="26 December 2026",
    limits=Limits(
        ip_requests=limits.rate_limit_ip_requests,
        handle_requests=limits.rate_limit_handle_requests,
        window_seconds=limits.rate_limit_window_seconds,
        unknown_ttl=limits.invalid_user_cache_ttl_seconds,
        unknown_ip_requests=limits.invalid_rate_limit_ip_requests,
        unknown_handle_requests=limits.invalid_rate_limit_handle_requests,
        unknown_window_seconds=limits.invalid_rate_limit_window_seconds,
        backoff_base=limits.rate_limit_backoff_base_seconds,
        backoff_max=limits.rate_limit_backoff_max_seconds,
        store_ttl=limits.cache_ttl_seconds,
        svg_store_ttl=SVG_CACHE_SECONDS,
        browser_ttl=BROWSER_MAX_AGE_SECONDS,
        cdn_ttl=CDN_MAX_AGE_SECONDS,
    ),
    legacy_fields=True,
    endpoints=(
        Endpoint(
            "/{username}",
            "Summary",
            (
                "Solved count, active days, contests attended, current and highest rating, rank and "
                "badge count in one response."
            ),
            example=EXAMPLES["/{username}"],
        ),
        Endpoint(
            "/{username}/profile",
            "Profile",
            "Display name, avatar, country, school, company, bio, websites and social links.",
            example=EXAMPLES["/{username}/profile"],
        ),
        Endpoint(
            "/{username}/stats",
            "Solved problems",
            (
                "Problems solved in total and by easy, medium and hard, the acceptance rate, and "
                "solved counts per topic."
            ),
            example=EXAMPLES["/{username}/stats"],
        ),
        Endpoint(
            "/{username}/stats/svg",
            "SVG stats card",
            "The solved counts and top topics drawn as an image for a README.",
            query=svg_params("topics"),
        ),
        Endpoint(
            "/{username}/topics",
            "Topic counts",
            "Solved problems for each LeetCode topic tag, highest first.",
            example=EXAMPLES["/{username}/topics"],
        ),
        Endpoint(
            "/{username}/contests",
            "Contest history",
            (
                "Every rated contest with its date, rating, ranking and problems solved, plus the "
                "global ranking."
            ),
            example=EXAMPLES["/{username}/contests"],
        ),
        Endpoint(
            "/{username}/rating",
            "Contest rating history",
            "Current and highest contest rating with one point per contest.",
            example=EXAMPLES["/{username}/rating"],
        ),
        Endpoint(
            "/{username}/heatmap",
            "Submission heatmap",
            (
                "Submissions per day with a level from 0 to 4, streaks, active days and yearly "
                "totals."
            ),
            query=heatmap_params(),
            example=EXAMPLES["/{username}/heatmap"],
        ),
        Endpoint(
            "/{username}/badges",
            "Badges",
            "Earned badges and the active one.",
            example=EXAMPLES["/{username}/badges"],
        ),
    ),
)

router = build_docs_router(SITE)
docs_router = router
