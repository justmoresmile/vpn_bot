import hashlib
import hmac
import html
import json
import re
from urllib.parse import urlencode

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import HTMLResponse

from typing import Literal

from aiogram.exceptions import TelegramAPIError
from pydantic import BaseModel, Field

from app.api.dependencies.internal import (
    verify_internal_api_key,
)
from app.api.dependencies.auth import (
    get_current_user,
)
from app.api.schemas.auth import (
    EmailCodeRequest,
    EmailCodeRequestResponse,
    EmailCodeVerifyRequest,
    EmailCodeVerifyResponse,
)
from app.services.auth.auth_service import auth_service
from app.services.auth.email_auth_service import (
    email_auth_service,
)
from app.services.auth.jwt_service import jwt_service
from app.services.auth.telegram_webapp_auth import (
    telegram_webapp_auth,
)
from app.bot.bot_instance import bot
from app.config import settings
from app.services.auth.mobile_telegram import (
    LOGIN_TTL_SECONDS,
    START_PREFIX,
    LoginRateLimit,
    mobile_telegram_sessions,
)
from app.repositories.user_repository import users_repo
from app.services.user_service import user_service
from loguru import logger


router = APIRouter(
    prefix="/auth",
    tags=["Auth"],
)


class TokenRequest(BaseModel):
    api_key: str


class InternalTokenRequest(BaseModel):
    telegram_id: int


class TelegramWebAppRequest(BaseModel):
    init_data: str


class MobileTelegramLoginResponse(BaseModel):
    bot_url: str
    poll_token: str
    confirmation_code: str
    expires_in: int


class MobileTelegramPollRequest(BaseModel):
    poll_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class MobileTelegramPollResponse(BaseModel):
    status: Literal["pending", "expired", "approved"]
    access_token: str | None = None


@router.post("/telegram/mobile/request", response_model=MobileTelegramLoginResponse)
async def request_mobile_telegram_login(request: Request, response: Response):
    try:
        username = (await bot.me()).username
    except TelegramAPIError:
        raise HTTPException(503, "Telegram временно недоступен.") from None
    if not username:
        raise HTTPException(503, "Telegram временно недоступен.")
    try:
        origin = request.client.host if request.client else "unknown"
        origin_hash = hmac.new(settings.jwt_secret.encode(), origin.encode(), hashlib.sha256).hexdigest()
        start, poll = mobile_telegram_sessions.issue(origin_hash)
    except LoginRateLimit:
        raise HTTPException(429, "Слишком много попыток. Попробуйте позже.") from None
    response.headers["Cache-Control"] = "no-store"
    return MobileTelegramLoginResponse(
        bot_url=f"https://t.me/{username}?start={START_PREFIX}{start}",
        poll_token=poll,
        confirmation_code=start[:6],
        expires_in=LOGIN_TTL_SECONDS,
    )


@router.post("/telegram/mobile/poll", response_model=MobileTelegramPollResponse)
def poll_mobile_telegram_login(request: MobileTelegramPollRequest, response: Response):
    response.headers["Cache-Control"] = "no-store"
    status, user_id = mobile_telegram_sessions.redeem(request.poll_token)
    if user_id is None:
        return MobileTelegramPollResponse(status=status)
    user = users_repo.get_by_id(user_id)
    if user is None or user.is_blocked:
        raise HTTPException(403, "Вход в этот аккаунт недоступен.")
    return MobileTelegramPollResponse(status="approved", access_token=jwt_service.create_token(user_id))


class TelegramEmailLinkRequest(BaseModel):
    email: str
    code: str
    init_data: str


# ============================================================
# API KEY AUTH
# ============================================================

@router.post(
    "/token"
)
async def create_token(
    request: TokenRequest,
):

    token = auth_service.login_by_api_key(
        api_key=request.api_key,
    )

    if token is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials",
        )

    return {
        "access_token": token,
        "token_type": "bearer",
    }


# ============================================================
# INTERNAL TELEGRAM AUTH
# ============================================================

@router.post(
    "/internal/token",
)
async def create_internal_token(
    request: InternalTokenRequest,
    _: bool = Depends(
        verify_internal_api_key
    ),
):

    token = auth_service.login_by_telegram(
        telegram_id=request.telegram_id,
    )

    if token is None:
        raise HTTPException(
            status_code=404,
            detail="User not found",
        )

    return {
        "access_token": token,
        "token_type": "bearer",
    }


# ============================================================
# TELEGRAM WEB APP AUTH
# ============================================================

@router.post(
    "/telegram",
)
async def create_telegram_token(
    request: TelegramWebAppRequest,
):

    user_data = (
        telegram_webapp_auth.validate_init_data(
            request.init_data
        )
    )

    if user_data is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid Telegram init data",
        )

    _, user = user_service.sync_user(
        telegram_id=user_data["telegram_id"],
        username=user_data.get("username"),
        first_name=user_data.get("first_name"),
    )

    if user.is_blocked:
        raise HTTPException(
            status_code=403,
            detail="Account is blocked",
        )

    token = jwt_service.create_token(
        user.id
    )

    return {
        "access_token": token,
        "token_type": "bearer",
    }


# ============================================================
# LINK EXISTING EMAIL ACCOUNT WITH TELEGRAM
# ============================================================

@router.post(
    "/email/link-telegram",
)
async def link_email_account_to_telegram(
    request: TelegramEmailLinkRequest,
):

    user_data = (
        telegram_webapp_auth.validate_init_data(
            request.init_data
        )
    )

    if user_data is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid Telegram init data",
        )

    verified_email = (
        email_auth_service.verify_code_only(
            email=request.email,
            code=request.code,
        )
    )

    if verified_email is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired code",
        )

    existing_email_user = (
        user_service.get_by_email(
            verified_email
        )
    )

    if existing_email_user is None:
        raise HTTPException(
            status_code=404,
            detail="Email account not found",
        )

    try:

        user = user_service.attach_telegram(
            user_id=existing_email_user.id,
            telegram_id=user_data["telegram_id"],
            username=user_data.get("username"),
            first_name=user_data.get("first_name"),
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )

    token = jwt_service.create_token(
        user.id
    )

    return {
        "access_token": token,
        "token_type": "bearer",
    }



# ============================================================
# ATTACH EMAIL TO CURRENT USER
# ============================================================

@router.post(
    "/email/attach",
)
async def attach_email_to_current_user(
    request: EmailCodeVerifyRequest,
    current_user = Depends(
        get_current_user
    ),
):

    verified_email = (
        email_auth_service.verify_code_only(
            email=request.email,
            code=request.code,
        )
    )

    if verified_email is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired code",
        )

    try:

        user = user_service.attach_email(
            user_id=current_user.id,
            email=verified_email,
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )

    return {
        "success": True,
        "user_id": user.id,
        "email": user.email,
    }


# ============================================================
# EMAIL AUTH - REQUEST CODE
# ============================================================

@router.post(
    "/email/request-code",
    response_model=EmailCodeRequestResponse,
)
async def request_email_code(
    request: EmailCodeRequest,
):

    try:
        expires_in = (
            await email_auth_service.create_login_code(
                request.email
            )
        )

    except RuntimeError as exc:

        error = str(exc)

        if error.startswith("RATE_LIMIT:"):

            retry_after = int(
                error.split(
                    ":",
                    1,
                )[1]
            )

            raise HTTPException(
                status_code=429,
                detail={
                    "message": "Too many code requests",
                    "retry_after": retry_after,
                },
                headers={
                    "Retry-After": str(
                        retry_after
                    )
                },
            )

        logger.exception(
            "Failed to send email login code"
        )

        raise HTTPException(
            status_code=503,
            detail="Failed to send email code",
        )

    except Exception as exc:

        logger.exception(
            "Failed to send email login code"
        )

        raise HTTPException(
            status_code=503,
            detail="Failed to send email code",
        )

    return EmailCodeRequestResponse(
        success=True,
        expires_in=expires_in,
    )


# ============================================================
# EMAIL AUTH - VERIFY CODE
# ============================================================

@router.post(
    "/email/verify-code",
    response_model=EmailCodeVerifyResponse,
)
async def verify_email_code(
    request: EmailCodeVerifyRequest,
):

    token = (
        email_auth_service.verify_login_code(
            email=request.email,
            code=request.code,
        )
    )

    if token is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired code",
        )

    return EmailCodeVerifyResponse(
        access_token=token,
        token_type="bearer",
    )


# ============================================================
# EMAIL AUTH - MAGIC LINK REDIRECT PAGE
# ============================================================

@router.get(
    "/email/magic",
    response_class=HTMLResponse,
)
async def email_magic_redirect(
    email: str = Query(default="", max_length=254),
    code: str = Query(default="", max_length=16),
):
    clean_email = email.strip().lower()
    clean_code = code.strip()
    valid = (
        "@" in clean_email
        and bool(re.fullmatch(r"\d{6}", clean_code))
    )
    query = urlencode({"email": clean_email, "code": clean_code})
    deep_link = f"justvpn://app/auth/email?{query}"
    intent_link = (
        f"intent://app/auth/email?{query}"
        "#Intent;scheme=justvpn;package=com.justvpn.mobile;end"
    )
    safe_deep = html.escape(deep_link, quote=True)
    js_deep = json.dumps(deep_link)
    js_intent = json.dumps(intent_link)
    safe_code = html.escape(clean_code)

    if not valid:
        body = """
        <h2 style="margin:0 0 10px">Ссылка недействительна</h2>
        <p style="color:#94a3b8;margin:0">Запросите новый код входа в приложении JustVPN.</p>
        """
        auto_js = ""
    else:
        body = f"""
        <h2 style="margin:0 0 10px">Вход в JustVPN</h2>
        <p style="color:#94a3b8;margin:0 0 22px;font-size:14px">
            Открываем приложение для автоматического входа…
        </p>
        <a href="{safe_deep}" style="display:block;padding:15px 24px;border-radius:14px;background:linear-gradient(90deg,#00f0c8,#38bdf8);color:#05080f;font-weight:800;text-decoration:none;font-size:16px;margin-bottom:14px">
            Открыть в JustVPN
        </a>
        <div style="margin-top:18px;padding:14px;border-radius:14px;background:#0b1322;border:1px solid #1e293b">
            <div style="font-size:11px;color:#94a3b8;margin-bottom:6px;letter-spacing:0.8px">КОД ДЛЯ РУЧНОГО ВВОДА</div>
            <div style="font-size:28px;font-weight:900;letter-spacing:8px;color:#ffffff">{safe_code}</div>
        </div>
        """
        auto_js = f"""
        <script>
          (function() {{
            var ua = navigator.userAgent || "";
            var isAndroid = /Android/i.test(ua);
            window.location.href = isAndroid ? {js_intent} : {js_deep};
            setTimeout(function() {{
              window.location.href = {js_deep};
            }}, 600);
          }})();
        </script>
        """

    page = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Вход в JustVPN</title>
</head>
<body style="margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#05080f;color:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:20px;box-sizing:border-box">
  <div style="width:100%;max-width:380px;background:#0d1526;border:1px solid #1f2e47;border-radius:24px;padding:28px 24px;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,0.45)">
    <div style="font-size:22px;font-weight:900;margin-bottom:18px">Just<span style="color:#00f0c8">VPN</span></div>
    {body}
  </div>
  {auto_js}
</body>
</html>"""
    return HTMLResponse(
        content=page,
        headers={"Cache-Control": "no-store"},
    )