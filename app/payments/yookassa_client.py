import uuid

from yookassa import Configuration, Payment

from app.config import settings


class YooKassaClient:

    def __init__(self):

        Configuration.account_id = (
            settings.yookassa_shop_id
        )

        Configuration.secret_key = (
            settings.yookassa_secret_key
        )

    def create_payment(
        self,
        amount: float,
        description: str,
        payment_method: str = "sbp",
        return_url: str | None = None,
    ):

        if payment_method not in {
            "sbp",
            "bank_card",
        }:
            raise ValueError(
                "Unsupported payment method"
            )

        payment = Payment.create(
            {
                "amount": {
                    "value": str(amount),
                    "currency": "RUB",
                },
                "payment_method_data": {
                    "type": payment_method,
                },
                "confirmation": {
                    "type": "redirect",
                    "return_url": (
                        return_url or settings.payment_return_url
                    ),
                },
                "capture": True,
                "description": description,
            },
            uuid.uuid4().hex,
        )

        return payment

    def get_payment(
        self,
        payment_id: str,
    ):
        return Payment.find_one(
            payment_id
        )


yookassa_client = YooKassaClient()
