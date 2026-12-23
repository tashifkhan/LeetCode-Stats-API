from fastapi import APIRouter

from models.canonical import make_envelope
from services import canonical_mapper
from services.contests import get_contest_ranking as fetch_contest_ranking


router = APIRouter(tags=["Canonical"])


@router.get("/{username}/rating")
async def get_rating(username: str):
    contest_response, error = await fetch_contest_ranking(username)
    if not error and contest_response.status == "error":
        error = contest_response.message
    if error:
        return make_envelope(username, None, status="error", message=error)

    contests = canonical_mapper.contests_from(contest_response)
    return make_envelope(username, canonical_mapper.rating_from(contests))
