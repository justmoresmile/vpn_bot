from fastapi import (
    APIRouter,
    Request,
    HTTPException,
    Depends,
    Query,
)
from fastapi.responses import HTMLResponse

from pydantic import BaseModel, Field

from app.logger import logger

from app.services.payment_service import (
    payment_service,
    PaymentProviderError,
)

from app.api.dependencies.auth import (
    get_current_user,
)

from app.domain.user import User

from app.repositories.wallet_repository import (
    wallet_repo,
)

from app.repositories.subscription_repository import (
    subscription_repo,
)
from app.services.pricing_service import (
    get_daily_price_kopecks,
    MAX_DEVICE_LIMIT,
    TRIAL_DEVICE_LIMIT,
)


router = APIRouter(
    prefix="/payment",
    tags=["Payment"],
)


class BalanceTopupRequest(BaseModel):
    amount: int = Field(
        ge=25,
        le=10000,
    )

    payment_method: str = Field(
        default="sbp",
        pattern="^(sbp|bank_card)$",
    )

    client: str | None = Field(
        default=None,
        pattern="^(windows|android|ios|telegram)$",
    )




@router.get(
    "/wallet"
)
async def get_wallet(
    user: User = Depends(
        get_current_user
    ),
):
    balance_kopecks = (
        wallet_repo.get_balance(
            user.id
        )
    )

    subscriptions = (
        subscription_repo.get_by_user(
            user.id
        )
    )

    balance_subscription = next(
        (
            subscription
            for subscription
            in subscriptions
            if (
                subscription.billing_mode
                == "balance"
                and subscription.status.value
                != "deleted"
            )
        ),
        None,
    )

    device_limit = (
        balance_subscription.device_limit
        if balance_subscription
        else TRIAL_DEVICE_LIMIT
    )

    daily_price_kopecks = (
        get_daily_price_kopecks(
            device_limit
        )
    )

    return {
        "balance_kopecks": (
            balance_kopecks
        ),
        "balance_rubles": (
            balance_kopecks / 100
        ),
        "device_limit": (
            device_limit
        ),
        "daily_price_kopecks": (
            daily_price_kopecks
        ),
        "daily_price_rubles": (
            daily_price_kopecks / 100
        ),
        "days_available": (
            balance_kopecks
            // daily_price_kopecks
        ),
        "max_devices": (
            MAX_DEVICE_LIMIT
        ),
    }


@router.get(
    "/history"
)
async def get_wallet_history(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(
        get_current_user
    ),
):
    transactions = (
        wallet_repo.get_transactions(
            user_id=user.id,
            limit=limit,
            offset=offset,
        )
    )

    return {
        "items": transactions,
        "limit": limit,
        "offset": offset,
    }


@router.get("/return", response_class=HTMLResponse)
async def payment_return_page():
    deep_link = "justvpn://app/payment/return"
    return HTMLResponse(
        content=f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>JustVPN — Оплата завершена</title>
  <style>
    body {{
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: radial-gradient(circle at 50% -10%, rgba(16,229,165,0.18), #080A0E 65%);
      color: #F3F6FA; font-family: system-ui, -apple-system, Segoe UI, sans-serif;
    }}
    .card {{
      width: min(92vw, 420px); background: #12161F; border: 1px solid rgba(16,229,165,0.35);
      border-radius: 22px; padding: 28px 24px; text-align: center;
      box-shadow: 0 24px 60px rgba(0,0,0,0.55);
    }}
    .icon {{
      width: 58px; height: 58px; margin: 0 auto 16px; border-radius: 50%;
      background: rgba(16,229,165,0.14); border: 1px solid rgba(16,229,165,0.45);
      display: flex; align-items: center; justify-content: center;
      color: #10E5A5; font-size: 28px; font-weight: 800;
    }}
    h1 {{ margin: 0 0 8px; font-size: 20px; font-weight: 800; }}
    p {{ margin: 0 0 20px; color: #8D99AE; font-size: 14px; line-height: 1.5; }}
    .btn {{
      display: block; text-decoration: none; background: #10E5A5; color: #05140E;
      font-weight: 800; font-size: 14px; padding: 13px 18px; border-radius: 14px;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">✓</div>
    <h1>Оплата завершена</h1>
    <p>Возвращаем вас в приложение JustVPN и обновляем баланс...</p>
    <a class="btn" href="{deep_link}">Открыть JustVPN</a>
  </div>
  <script>
    setTimeout(function () {{ window.location.href = "{deep_link}"; }}, 250);
  </script>
</body>
</html>""",
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/topup"
)
async def create_balance_topup(
    request: BalanceTopupRequest,
    user: User = Depends(
        get_current_user
    ),
):
    return_url = (
        "https://app.just-cdn.com/api/v1/payment/return"
        if request.client in ("windows", "android")
        else None
    )
    try:
        payment = await payment_service.create_balance_topup(
            user_id=user.id,
            amount_rubles=request.amount,
            payment_method=request.payment_method,
            return_url=return_url,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )

    except PaymentProviderError:
        raise HTTPException(
            status_code=502,
            detail=(
                "Платёжный сервис временно недоступен. "
                "Попробуйте ещё раз позже."
            ),
        )

    return {
        "payment_id": payment.id,
        "provider_payment_id": (
            payment.provider_payment_id
        ),
        "confirmation_url": (
            payment.confirmation_url
        ),
        "amount": payment.amount,
        "amount_kopecks": (
            payment.amount_kopecks
        ),
        "currency": payment.currency,
        "status": (
            payment.status.value
            if hasattr(
                payment.status,
                "value",
            )
            else payment.status
        ),
    }


@router.post(
    "/webhook"
)
async def webhook(
    request: Request,
):

    try:

        data = await request.json()

    except Exception:

        raise HTTPException(
            status_code=400,
            detail="Invalid JSON",
        )


    logger.info(
        "YooKassa webhook received"
    )


    event = data.get(
        "event"
    )


    if event != "payment.succeeded":

        logger.info(
            f"Ignore YooKassa event: {event}"
        )

        return {
            "status": "ignored"
        }


    payment_object = data.get(
        "object",
        {}
    )


    provider_payment_id = payment_object.get(
        "id"
    )


    if provider_payment_id is None:

        logger.warning(
            "YooKassa payment id missing"
        )

        return {
            "status": "error"
        }



    payment = await payment_service.process_successful_payment(
        provider_payment_id
    )


    if payment is None:

        logger.warning(
            f"Payment not found: {provider_payment_id}"
        )

        return {
            "status": "not_found"
        }



    logger.success(
        f"Payment completed: {provider_payment_id}"
    )


    return {
        "status": "ok"
    }