import asyncio
from dataclasses import asdict

from fastapi import APIRouter

from core.runtime import clear_partial
from models.stats import StatsResponse
from models.canonical import make_envelope
from services import canonical_mapper
from services.stats import get_user_stats as fetch_user_stats


router = APIRouter(tags=["Canonical"])


@router.get("/{username}")
async def get_summary(username: str):
    # The card reuses this stats call, and the summary shows no topics.
    (stats_response, error), card = await asyncio.gather(
        fetch_user_stats(username),
        canonical_mapper.build_card(username, include_topics=False),
    )
    if error:
        clear_partial()
        error_response = StatsResponse.error("error", error)
        return make_envelope(username, None, legacy=asdict(error_response), status="error", message=error)

    return make_envelope(username, canonical_mapper.summary_from(card), legacy=asdict(stats_response))
