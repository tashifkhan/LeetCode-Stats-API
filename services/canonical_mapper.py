"""Builds the canonical cross-platform card for LeetCode by reusing the existing
``LeetCodeService`` fetchers and the new skill-stats topic aggregation.

Each section has a pure ``*_from`` converter (takes an already-decoded legacy
response) and a ``build_*`` fetcher (decoded response -> canonical). Legacy routes
call the converters on the response they already fetched to avoid a second
network round-trip; clients compose full cards by calling the section endpoints.

See ../CANONICAL_SCHEMA.md for the wire format.
"""

import asyncio
from datetime import datetime, timezone
from typing import List, Optional

from models.canonical.badges import BadgeItem, Badges
from models.canonical.card import Card
from models.canonical.contests import ContestHistoryItem, Contests
from models.canonical.heatmap import HeatDay, Heatmap, YearContribution
from models.canonical.profile import Profile, Social
from models.canonical.rating import RatingPoint, Rating
from models.canonical.stats import TopicCount, Stats
from models.canonical.summary import Summary
from core.runtime import mark_partial
from services.client import PRIVATE_CALENDAR
from services.leetcode_service import LeetCodeService
from services.heatmap_window import window_heatmap


def _ts_to_date(timestamp) -> Optional[str]:
    if not timestamp:
        return None
    try:
        return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).date().isoformat()
    except (ValueError, OSError, OverflowError):
        return None


# --- pure converters (decoded legacy response -> canonical section) -----------

def profile_from(profile_response, username: str) -> Profile:
    if profile_response is None:
        return Profile(username=username)
    p = profile_response.profile
    return Profile(
        displayName=p.realName or None,
        username=profile_response.username or username,
        avatar=p.userAvatar or None,
        country=p.countryName or None,
        countryFlag=None,
        institution=p.school or None,
        company=p.company or None,
        bio=p.aboutMe or None,
        websites=list(p.websites or []),
        social=Social(
            github=profile_response.githubUrl,
            twitter=profile_response.twitterUrl,
            linkedin=profile_response.linkedinUrl,
        ),
        verified=False,
    )


def stats_from(stats_response, topics: List[TopicCount]) -> Stats:
    if stats_response is None:
        return Stats(topicAnalysis=topics)
    return Stats(
        totalSolved=stats_response.totalSolved,
        totalQuestions=stats_response.totalQuestions,
        acceptanceRate=stats_response.acceptanceRate,
        byDifficulty={
            "easy": stats_response.easySolved,
            "medium": stats_response.mediumSolved,
            "hard": stats_response.hardSolved,
        },
        topicAnalysis=topics,
    )


def topics_from(skill_data) -> List[TopicCount]:
    return [TopicCount(topic=t["topic"], count=t["count"]) for t in skill_data or []]


def contests_from(contest_response) -> Contests:
    if contest_response is None:
        return Contests()
    # LeetCode gives an attended contest ranking 0 when it did not rate the user.
    # Its rating (1500 or the previous rating) and solved count (0) are placeholders.
    history = [
        ContestHistoryItem(
            name=entry.contest.title,
            date=_ts_to_date(entry.contest.startTime),
            timestamp=entry.contest.startTime,
            rating=entry.rating if entry.ranking else None,
            ranking=entry.ranking or None,
            problemsSolved=entry.problemsSolved if entry.ranking else None,
            totalProblems=entry.totalProblems,
        )
        for entry in contest_response.contestHistory
        if entry.attended
    ]
    # A provisional rating has no rated history behind it, so it is also the max.
    max_rating = max((h.rating for h in history if h.rating is not None), default=contest_response.rating or None)
    return Contests(
        count=contest_response.attendedContestsCount,
        rating=contest_response.rating or None,
        maxRating=max_rating,
        rank=contest_response.badge.name if contest_response.badge else None,
        globalRanking=contest_response.globalRanking or None,
        topPercentage=contest_response.topPercentage or None,
        history=history,
    )


def rating_from(contests: Contests) -> Rating:
    history = [
        RatingPoint(timestamp=h.timestamp, rating=h.rating, contestName=h.name)
        for h in contests.history
        if h.rating is not None
    ]
    return Rating(current=contests.rating, max=contests.maxRating, history=history)


def heatmap_from(heatmap_response) -> Heatmap:
    if heatmap_response is None:
        return Heatmap()
    return Heatmap(
        totalSubmissions=heatmap_response.totalSubmissions,
        totalActiveDays=heatmap_response.activeDays,
        currentStreak=heatmap_response.currentStreak,
        longestStreak=heatmap_response.longestStreak,
        maxDailySubmissions=heatmap_response.maxDailySubmissions,
        firstActiveDate=heatmap_response.firstActiveDate or None,
        lastActiveDate=heatmap_response.lastActiveDate or None,
        dailyContributions=[
            HeatDay(date=d.date, count=d.count, level=d.level)
            for d in heatmap_response.dailyContributions
        ],
        yearlyContributions=[
            YearContribution(
                year=y.year,
                totalSubmissions=y.totalSubmissions,
                activeDays=y.activeDays,
            )
            for y in heatmap_response.yearlyContributions
        ],
    )


def badges_from(badges_response) -> Badges:
    if badges_response is None:
        return Badges()
    items = [
        BadgeItem(id=b.id, name=b.displayName, icon=b.icon, level=None)
        for b in badges_response.badges
    ]
    active = None
    if badges_response.activeBadge:
        ab = badges_response.activeBadge
        active = BadgeItem(id=ab.id, name=ab.displayName, icon=ab.icon, level=None)
    return Badges(count=len(items), active=active, list=items)


# --- fetchers (network -> canonical section) ----------------------------------

def _loaded(result):
    """The response from a ``(response, error)`` pair, flagging a failed section.

    A card still renders without the section, but its zeros must not be cached.
    A private calendar is a permanent answer rather than a failure.
    """
    response, error = result
    if error and error != PRIVATE_CALENDAR:
        mark_partial()
    return response


async def _topics(username: str) -> List[TopicCount]:
    return topics_from(_loaded(await LeetCodeService.get_skill_stats(username)))


async def build_profile(username: str) -> Profile:
    return profile_from(_loaded(await LeetCodeService.get_user_profile(username)), username)


async def _no_topics() -> List[TopicCount]:
    return []


async def build_stats(username: str, include_topics: bool = True) -> Stats:
    result, topics = await asyncio.gather(
        LeetCodeService.get_user_stats(username),
        _topics(username) if include_topics else _no_topics(),
    )
    return stats_from(_loaded(result), topics)


async def build_contests(username: str) -> Contests:
    return contests_from(_loaded(await LeetCodeService.get_contest_ranking(username)))


async def build_heatmap(username: str) -> Heatmap:
    response = _loaded(await LeetCodeService.get_user_heatmap(username))
    return window_heatmap(heatmap_from(response), "all", None)


async def build_badges(username: str) -> Badges:
    return badges_from(_loaded(await LeetCodeService.get_user_badges(username)))


def summary_from(card: Card) -> Summary:
    return Summary(
        totalSolved=card.stats.totalSolved,
        totalActiveDays=card.heatmap.totalActiveDays,
        totalContests=card.contests.count,
        currentRating=card.contests.rating,
        maxRating=card.contests.maxRating,
        rank=card.contests.rank,
        badgesCount=card.badges.count,
    )


async def build_card(username: str, include_topics: bool = True) -> Card:
    """Fetch every section and compose the full canonical card."""
    profile, stats, contests, heatmap, badges = await asyncio.gather(
        build_profile(username), build_stats(username, include_topics), build_contests(username), build_heatmap(username), build_badges(username))
    return Card(username=username, profile=profile, stats=stats, contests=contests,
                rating=rating_from(contests), heatmap=heatmap, badges=badges)
