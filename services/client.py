import json
import time

import httpx
import asyncio
from fastapi import HTTPException

from core.runtime import http_client, mark_partial, mark_stale, remaining
from core.source import FRESH_SECONDS, forget, read_parts, source, write_parts

from config import Config

PRIVATE_CALENDAR = "submission calendar is private"
UNKNOWN_USER = "user does not exist"
# Answers that settle the request. Asking again cannot change them.
DEFINITE = {403: PRIVATE_CALENDAR, 404: UNKNOWN_USER}
YEAR_RETRY_CONCURRENCY = 4
BATCH_SECONDS = 2.5
RESPONSE_RESERVE = 1.0  # kept back from year retries to build the answer
MAX_TIMESTAMP = 4102444800  # the year 2100
REFUSED = ("rate_limited", "rate limit", "throttled", "too many requests")


class LeetCodeAPI:
    @staticmethod
    async def fetch_user_stats(username):
        return await LeetCodeAPI.fetch_user_profile(username)
    
    @staticmethod
    async def fetch_contest_ranking(username):
        query = """
        query getUserContestRanking($username: String!) {
            matchedUser(username: $username) {
                username
            }
            userContestRanking(username: $username) {
                attendedContestsCount
                rating
                globalRanking
                totalParticipants
                topPercentage
                badge {
                    name
                }
            }
            userContestRankingHistory(username: $username) {
                attended
                rating
                ranking
                trendDirection
                problemsSolved
                totalProblems
                finishTimeInSeconds
                contest {
                    title
                    startTime
                }
            }
        }
        """
        
        json_data, error = await LeetCodeAPI._make_request(query, username)
        if error:
            return None, error

        data = json_data.get("data") or {}
        history = data.get("userContestRankingHistory") or []
        if data.get("userContestRanking") or not any(h.get("attended") for h in history if h):
            return json_data, None

        # New contestants have a provisional rating before they get a ranking.
        # It is a separate request so that losing this field cannot break contests.
        base_query = """
        query getUserContestBaseRating($username: String!) {
            userContestBaseRating(username: $username) {
                rating
                attendedContestsCount
            }
        }
        """
        base_data, base_error = await LeetCodeAPI._make_request(base_query, username)
        if base_error:
            mark_partial()
            return json_data, None
        base = (base_data.get("data") or {}).get("userContestBaseRating")
        return {**json_data, "data": {**data, "userContestBaseRating": base}}, None
    
    @staticmethod
    async def fetch_user_profile(username):
        query = """
        query getUserProfile($username: String!) {
            allQuestionsCount {
                difficulty
                count
            }
            matchedUser(username: $username) {
                username
                githubUrl
                twitterUrl
                linkedinUrl
                contributions {
                    points
                    questionCount
                    testcaseCount
                }
                profile {
                    realName
                    userAvatar
                    birthday
                    ranking
                    reputation
                    websites
                    countryName
                    company
                    school
                    skillTags
                    aboutMe
                    starRating
                }
                badges {
                    id
                    displayName
                    icon
                    creationDate
                }
                upcomingBadges {
                    name
                    icon
                }
                activeBadge {
                    id
                    displayName
                    icon
                    creationDate
                }
                submitStats {
                    totalSubmissionNum {
                        difficulty
                        count
                        submissions
                    }
                    acSubmissionNum {
                        difficulty
                        count
                        submissions
                    }
                }
                submissionCalendar
            }
            recentSubmissionList(username: $username, limit: 20) {
                title
                titleSlug
                timestamp
                statusDisplay
                lang
            }
        }
        """
        
        return await LeetCodeAPI._make_request(query, username)
    
    @staticmethod
    async def fetch_user_badges(username):
        return await LeetCodeAPI.fetch_user_profile(username)
    
    @staticmethod
    async def fetch_user_heatmap(username):
        """Fetch the full submission calendar across every active year.

        LeetCode's flat ``matchedUser.submissionCalendar`` only returns the
        trailing ~12 months (empty for users inactive recently). The current
        field is ``userCalendar(year:)``; ``userCalendar.activeYears`` lists the
        years with activity. We fetch each active year and merge them into a
        single timestamp->count calendar that ``decode_heatmap`` consumes.
        """
        base_query = """
        query getUserHeatmap($username: String!) {
            matchedUser(username: $username) {
                username
                userCalendar {
                    activeYears
                    submissionCalendar
                }
            }
        }
        """

        json_data, error = await LeetCodeAPI._make_request(
            base_query, username, validate=LeetCodeAPI._has_base_calendar
        )
        if error:
            if error == PRIVATE_CALENDAR:
                await forget(LeetCodeAPI._source_key("years", {"username": username}))
            return None, error

        matched = json_data["data"]["matchedUser"]
        user_calendar = matched["userCalendar"]
        merged = LeetCodeAPI._year_calendar(user_calendar)
        years = [int(year) for year in user_calendar["activeYears"]]
        try:
            calendars = await LeetCodeAPI._fetch_years(username, years) if years else {}
        except HTTPException as exc:
            # The calendar went private, or the user went away, since the base was
            # stored. Every lookup starts from the base, so without it the next one
            # has to ask LeetCode again.
            await forget(LeetCodeAPI._source_key(base_query, {"username": username}))
            return None, str(exc.detail)
        if any(calendar is None for calendar in calendars.values()):
            # Do not let a short calendar be cached.
            mark_partial()
        for calendar in calendars.values():
            merged.update(calendar or {})

        return {
            "data": {
                "matchedUser": {
                    "username": matched.get("username") or username,
                    "submissionCalendar": merged,
                }
            }
        }, None

    @staticmethod
    def _year_calendar(user_calendar):
        """One year as ``{timestamp: count}``, or None when it is missing or malformed."""
        try:
            calendar = json.loads(user_calendar["submissionCalendar"])
            valid = all(
                0 <= int(timestamp) < MAX_TIMESTAMP and type(count) is int and count >= 0
                for timestamp, count in calendar.items()
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return calendar if valid else None

    @staticmethod
    def _matched_user(data):
        user = (data.get("data") or {}).get("matchedUser")
        return user if isinstance(user, dict) else {}

    @staticmethod
    def _has_base_calendar(data):
        calendar = LeetCodeAPI._matched_user(data).get("userCalendar")
        if LeetCodeAPI._year_calendar(calendar) is None:
            return False
        years = calendar.get("activeYears")
        return isinstance(years, list) and all(isinstance(year, int) for year in years)

    @staticmethod
    async def _fetch_years(username, years):
        """``{year: calendar}``, with None for a year that is missing everywhere.

        Every year is stored with its own age, so one that fails falls back to its
        last good answer and the others stay current. A private calendar or a
        missing user raises.
        """
        key = LeetCodeAPI._source_key("years", {"username": username})
        parts = await read_parts(key)
        started = time.time()
        due = [
            year for year in years
            if str(year) not in parts or started - parts[str(year)]["at"] >= FRESH_SECONDS
        ]
        found = {}
        if due:
            try:
                found = await LeetCodeAPI._ask_for_years(username, due)
            except HTTPException:
                await forget(key)
                raise
        new = {
            str(year): {"at": started, "data": calendar}
            for year, calendar in found.items() if calendar is not None
        }
        if new:
            await write_parts(key, {**parts, **new}, started)
        for year in due:
            if str(year) not in new and str(year) in parts:
                mark_stale(parts[str(year)]["at"])
        parts.update(new)
        return {year: parts.get(str(year), {}).get("data") for year in years}

    @staticmethod
    async def _ask_for_years(username, years):
        """One aliased query, then only the years it lacks. None marks a missing year."""
        if len(years) == 1:
            return await LeetCodeAPI._fetch_years_separately(username, years)
        fields = "\n".join(f"y{year}: userCalendar(year: {year}) {{ submissionCalendar }}" for year in years)
        query = (
            "query getUserYearHeatmaps($username: String!) {\n"
            f"matchedUser(username: $username) {{\n{fields}\n}}\n}}"
        )
        found = dict.fromkeys(years)
        limited = set()  # asking again for these would only add load
        try:
            # One slow year holds up the whole batch, so leave time to ask for the others.
            data = await asyncio.wait_for(
                LeetCodeAPI._post(query, {"username": username}), min(BATCH_SECONDS, remaining())
            )
        except (HTTPException, asyncio.TimeoutError) as exc:
            data = {}
            if isinstance(exc, HTTPException) and exc.status_code == 503:
                limited.add("*")
        try:
            LeetCodeAPI._raise_definite_errors(data)
        except HTTPException as exc:
            if exc.status_code in DEFINITE:
                raise
            limited |= LeetCodeAPI._failed_fields(data, REFUSED)
        # An error on one year, a rate limit too, still leaves the others usable.
        user, failed = LeetCodeAPI._matched_user(data), LeetCodeAPI._failed_fields(data)
        for year in years:
            if "*" not in failed and f"y{year}" not in failed:
                found[year] = LeetCodeAPI._year_calendar(user.get(f"y{year}"))
        missing = [
            year for year, calendar in found.items()
            if calendar is None and not limited & {"*", f"y{year}"}
        ]
        if missing:
            found.update(await LeetCodeAPI._fetch_years_separately(username, missing))
        return found

    @staticmethod
    async def _fetch_years_separately(username, years):
        query = """
        query getUserYearHeatmap($username: String!, $year: Int!) {
            matchedUser(username: $username) {
                userCalendar(year: $year) {
                    submissionCalendar
                }
            }
        }
        """
        semaphore = asyncio.Semaphore(YEAR_RETRY_CONCURRENCY)
        settled = []

        def decode(data):
            return LeetCodeAPI._year_calendar(LeetCodeAPI._matched_user(data).get("userCalendar"))

        async def fetch(year):
            async with semaphore:
                left = remaining() - RESPONSE_RESERVE
                if settled or left <= 0:
                    return None
                try:
                    data, error = await asyncio.wait_for(LeetCodeAPI._make_request_with_vars(
                        query, {"username": username, "year": year},
                        validate=lambda reply: decode(reply) is not None,
                        # _fetch_years stores the years together.
                        store=False,
                    ), left)
                except asyncio.TimeoutError:
                    return None
            if error in DEFINITE.values():
                settled.append(error)
            return None if error else decode(data)

        calendars = await asyncio.gather(*(fetch(year) for year in years))
        for status, message in DEFINITE.items():
            if message in settled:
                raise HTTPException(status, message)
        return dict(zip(years, calendars))

    @staticmethod
    async def fetch_skill_stats(username):
        """Fetch per-tag solved counts used to build the DSA topic analysis."""
        query = """
        query skillStats($username: String!) {
            matchedUser(username: $username) {
                tagProblemCounts {
                    advanced { tagName tagSlug problemsSolved }
                    intermediate { tagName tagSlug problemsSolved }
                    fundamental { tagName tagSlug problemsSolved }
                }
            }
        }
        """

        return await LeetCodeAPI._make_request(query, username)
    
    @staticmethod
    async def _make_request(query, username, validate=None):
        return await LeetCodeAPI._make_request_with_vars(query, {"username": username}, validate)

    @staticmethod
    def _source_key(query, variables):
        # v2 replies are checked before they are stored.
        return "lc:v2:" + query + json.dumps(variables, sort_keys=True)

    @staticmethod
    async def _post(query, variables):
        """The decoded reply, which may still carry GraphQL errors."""
        try:
            async with http_client() as client:
                response = await client.post(
                    Config.LEETCODE_API_URL,
                    json={"query": query, "variables": variables},
                    headers=Config.get_headers(variables.get("username", "")),
                    timeout=min(4, remaining()),
                )
            if response.status_code != 200:
                refused = response.status_code in (401, 403, 429)
                raise HTTPException(503 if refused else 502, "LeetCode upstream unavailable")
            data = response.json()
        except httpx.TimeoutException as exc:
            raise HTTPException(504, "LeetCode upstream timed out") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, "Invalid LeetCode upstream response") from exc
        if not isinstance(data, dict):
            raise HTTPException(502, "Invalid LeetCode upstream response")
        return data

    @staticmethod
    def _raise_definite_errors(data):
        """Raise for GraphQL errors that settle the whole request."""
        errors = [error for error in data.get("errors") or [] if isinstance(error, dict)]
        text = " ".join(map(LeetCodeAPI._error_text, errors))
        if "does not exist" in text:
            raise HTTPException(404, UNKNOWN_USER)
        # LeetCode also nulls matchedUser here, but the user is real.
        if "no permission to check the calendar" in text:
            raise HTTPException(403, PRIVATE_CALENDAR)
        if any(marker in text for marker in REFUSED):
            raise HTTPException(503, "LeetCode upstream unavailable")

    @staticmethod
    def _error_text(error):
        return f"{error.get('message')} {error.get('type')} {error.get('extensions')}".lower()

    @staticmethod
    def _failed_fields(data, markers=("",)):
        """Fields of matchedUser that errors with one of ``markers`` name.

        "*" stands for an error that covers everything.
        """
        failed = set()
        for error in data.get("errors") or []:
            error = error if isinstance(error, dict) else {}
            if any(marker in LeetCodeAPI._error_text(error) for marker in markers):
                path = error.get("path") or []
                failed.add(path[1] if len(path) > 1 else "*")
        return failed

    @staticmethod
    async def _make_request_with_vars(query, variables, validate=None, store=True):
        """Return ``(json, None)`` or ``(None, message)``, the contract every caller uses.

        Failures raise inside the producer so ``source`` can fall back to stale
        data; anything still failing becomes the error string callers expect.
        ``validate`` rejects a reply before it can be stored.
        """
        async def fetch():
            data = await LeetCodeAPI._post(query, variables)
            LeetCodeAPI._raise_definite_errors(data)
            if data.get("errors"):
                raise HTTPException(502, "LeetCode GraphQL request failed")
            if "matchedUser" in (data.get("data") or {}) and data["data"]["matchedUser"] is None:
                raise HTTPException(404, UNKNOWN_USER)
            if validate and not validate(data):
                raise HTTPException(502, "Invalid LeetCode upstream response")
            return data

        try:
            data = await (source(LeetCodeAPI._source_key(query, variables), fetch) if store else fetch())
        except HTTPException as exc:
            return None, str(exc.detail)
        return data, None
