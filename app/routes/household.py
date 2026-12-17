"""夫婦世帯の共有機能のエンドポイント。詳細は app/household.py を参照。"""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app import household, security
from app.models import HouseholdJoinRequest, HouseholdRemoveRequest
from app.routes._shared import rate_limiter, FIREBASE_PROJECT_ID, require_auth as _require_auth_base

router = APIRouter()


def _require_auth(authorization: str | None) -> str:
    return _require_auth_base(authorization, FIREBASE_PROJECT_ID)


@router.post("/household/create")
async def household_create(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """世帯を作る。プレミアム会員のみ。"""
    rate_limiter.check(security.client_ip(request))
    uid = _require_auth(authorization)
    result = await household.create_household(uid)
    return JSONResponse(result)


@router.post("/household/invite")
async def household_invite(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """招待コードを発行する。世帯のオーナーのみ。"""
    rate_limiter.check(security.client_ip(request))
    uid = _require_auth(authorization)
    result = await household.invite(uid)
    return JSONResponse(result)


@router.post("/household/join")
async def household_join(
    request: Request,
    body: HouseholdJoinRequest,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """招待コードで世帯に加わる。"""
    rate_limiter.check(security.client_ip(request))
    uid = _require_auth(authorization)
    result = await household.join(uid, body.code)
    return JSONResponse(result)


@router.post("/household/leave")
async def household_leave(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """世帯から抜ける。オーナーは使えない（remove で外してもらう）。"""
    rate_limiter.check(security.client_ip(request))
    uid = _require_auth(authorization)
    result = await household.leave(uid)
    return JSONResponse(result)


@router.post("/household/remove")
async def household_remove(
    request: Request,
    body: HouseholdRemoveRequest,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """オーナーがパートナーを世帯から外す。"""
    rate_limiter.check(security.client_ip(request))
    uid = _require_auth(authorization)
    result = await household.remove_member(uid, body.target_uid)
    return JSONResponse(result)


@router.get("/household/status")
async def household_status(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """自分の世帯の状態（参加していなければ household: null）。"""
    rate_limiter.check(security.client_ip(request))
    uid = _require_auth(authorization)
    result = await household.status(uid)
    return JSONResponse(result)
