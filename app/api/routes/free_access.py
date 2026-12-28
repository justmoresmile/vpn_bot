import os
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.api.dependencies.auth import get_current_user
from app.database.database import db
from app.domain.user import User
from app.repositories.free_access_repository import (
    FreeAccessRepository,
    InvalidRewardSession,
    RewardLimit,
)
from app.services.admob_ssv import (
    AdMobKeysUnavailable,
    InvalidAdMobCallback,
    admob_verifier,
)

from app.services.free_remnawave import (
    FreeAccessExpired,
    FreeProvisioningUnavailable,
    provisioning_enabled,
    subscription_link,
)


router = APIRouter(prefix="/free", tags=["Free access"])
free_access = FreeAccessRepository(db)
REWARD_SECONDS = 3600
DAILY_REWARDS = 3
MAX_REMAINING_SECONDS = 10800


class FreeStatus(BaseModel):
    access_type: str = "FREE"
    expires_at: int | None
    seconds_remaining: int
    rewards_enabled: bool
    vpn_available: bool


class FreeRewardSession(BaseModel):
    custom_data: str
    expires_at: int


class FreeReward(BaseModel):
    seconds: int
    credited_at: int
    expires_at: int


class FreeCallbackResult(BaseModel):
    credited: bool


def configured_ad_units():
    units = os.getenv("FREE_ADMOB_SSV_AD_UNITS", "")
    return {unit.strip().rsplit("/", 1)[-1] for unit in units.split(",") if unit.strip()}


@router.get("/status", response_model=FreeStatus)
def status(user: User = Depends(get_current_user)):
    expiry = free_access.expiry(user.id)
    return FreeStatus(
        expires_at=expiry,
        seconds_remaining=max(0, (expiry or 0) - int(time.time())),
        rewards_enabled=bool(configured_ad_units()),
        vpn_available=provisioning_enabled(),
    )


@router.get("/rewards", response_model=list[FreeReward])
def history(user: User = Depends(get_current_user)):
    return [dict(row) for row in free_access.history(user.id)]


@router.post("/reward-session", response_model=FreeRewardSession)
def reward_session(response: Response, user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    if not configured_ad_units():
        raise HTTPException(503, "Free rewards are disabled")
    try:
        token, expiry = free_access.issue(user.id, int(time.time()), DAILY_REWARDS)
    except RewardLimit:
        raise HTTPException(429, "Reward limit reached") from None
    return FreeRewardSession(custom_data=token, expires_at=expiry)


@router.get("/admob/ssv", response_model=FreeCallbackResult)
async def reward_callback(request: Request):
    allowed_units = configured_ad_units()
    if not allowed_units:
        raise HTTPException(503, "Free rewards are disabled")
    try:
        data = await admob_verifier.verify(request.scope["query_string"])
        token = data.get("custom_data", "")
        transaction_id = data.get("transaction_id", "")
        timestamp = data.get("timestamp", "")
        if not (
            data.get("ad_unit") in allowed_units
            and re.fullmatch(r"[A-Za-z0-9_-]{32}", token)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", transaction_id)
            and re.fullmatch(r"(?:[0-9]{13}|[0-9]{16})", timestamp)
        ):
            raise InvalidAdMobCallback()
        event_at = int(timestamp) // (1000 if len(timestamp) == 13 else 1000000)
        now = int(time.time())
        if not now - 86400 <= event_at <= now + 60:
            raise InvalidAdMobCallback()
        credited = free_access.credit(
            token, transaction_id, event_at, now,
            REWARD_SECONDS, DAILY_REWARDS, MAX_REMAINING_SECONDS,
        )
    except AdMobKeysUnavailable:
        raise HTTPException(503, "AdMob keys are temporarily unavailable") from None
    except (InvalidAdMobCallback, InvalidRewardSession):
        raise HTTPException(400, "Invalid reward verification") from None
    except RewardLimit:
        return FreeCallbackResult(credited=False)
    return FreeCallbackResult(credited=credited)


class FreeLink(BaseModel):
    config: str


@router.get("/link", response_model=FreeLink)
def link(response: Response, user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    try:
        return FreeLink(config=subscription_link(free_access, user.id))
    except FreeAccessExpired:
        raise HTTPException(403, "Free access has expired") from None
    except FreeProvisioningUnavailable:
        raise HTTPException(503, "Free VPN provisioning unavailable") from None
