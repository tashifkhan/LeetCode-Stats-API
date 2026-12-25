import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Query

from core.runtime import clear_partial
from models.canonical import make_envelope
from models.stats import StatsResponse
from services import canonical_mapper
from services.stats import get_user_stats as fetch_user_stats
from services.stats_svg import error_svg_response, parse_exclude_list, stats_svg_response

router = APIRouter(tags=["Canonical"])


@router.get("/{username}/stats/svg", summary="Stats SVG card")
async def get_stats_svg(
    username: str,
    theme: str = Query("dark", description="Card theme: dark or light"),
    exclude: str | None = Query(
        None,
        description="Comma-separated topics to exclude from the topic bars",
    ),
):
    (stats_response, error), topics = await asyncio.gather(
        fetch_user_stats(username), canonical_mapper._topics(username)
    )
    if error:
        clear_partial()
        return error_svg_response(
            error,
            platform="leetcode",
            username=username,
            theme=theme,
        )
    data = canonical_mapper.stats_from(stats_response, topics)
    return stats_svg_response(
        "leetcode",
        username,
        data,
        theme=theme,
        exclude=parse_exclude_list(exclude),
    )


@router.get("/{username}/stats")
async def get_stats(username: str):
    (stats_response, error), topics = await asyncio.gather(
        fetch_user_stats(username), canonical_mapper._topics(username)
    )

    if error:
        clear_partial()
        error_response = StatsResponse.error("error", error)
        return make_envelope(
            username,
            None,
            legacy=asdict(error_response),
            status="error",
            message=error,
        )

    legacy = asdict(stats_response)
    data = canonical_mapper.stats_from(stats_response, topics)
    return make_envelope(username, data, legacy=legacy)
