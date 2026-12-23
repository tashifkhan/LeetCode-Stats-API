from fastapi import APIRouter

from models.canonical import make_envelope
from services import canonical_mapper
from services.stats import get_skill_stats as fetch_skill_stats


router = APIRouter(tags=["Canonical"])


@router.get("/{username}/topics")
async def get_topics(username: str):
    skill_data, error = await fetch_skill_stats(username)
    if error:
        return make_envelope(username, None, status="error", message=error)
    return make_envelope(username, canonical_mapper.topics_from(skill_data))
