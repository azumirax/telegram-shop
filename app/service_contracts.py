"""قراردادهای آفلاین شبیه‌ساز دوم. هیچ توکن، کلاینت شبکه یا پرداختی ندارند."""

import json
from datetime import UTC, datetime
from decimal import Decimal

from aiogram.methods import GiftPremiumSubscription, SendGift
from aiogram.types import StarTransactions, TransactionPartnerUser

from app.service_dispatch import Offer
from app.service_sales import Selection

_PREMIUM = {3: 1000, 6: 1500, 12: 2500}
# فهرست ساختگی، مستقل از قیمت فروش تومانی. نرخ یا موجودی واقعی نیست.
_GIFTS = {1: 15, 2: 25, 3: 50}
_DEMO_TOMAN_PER_TON = 100_000


def telegram_request(item: Selection) -> GiftPremiumSubscription | SendGift:
    if item.service == "premium" and item.units in _PREMIUM:
        return GiftPremiumSubscription(
            user_id=item.peer,
            month_count=item.units,
            star_count=_PREMIUM[item.units],
        )
    if item.service == "gift" and item.gift in _GIFTS:
        return SendGift(
            user_id=item.peer, gift_id=str(item.gift), pay_for_upgrade=False
        )
    raise ValueError("Invalid demo product")


def telegram_match(item: Selection, history: StarTransactions) -> str | None:
    """فقط پنجره مستقل همان ارسال. پاسخ مثبت متد یا چند تطبیق کافی نیست."""
    request = telegram_request(item)
    matches: list[str] = []
    for entry in history.transactions:
        partner = entry.receiver
        if (
            not isinstance(partner, TransactionPartnerUser)
            or partner.user.id != item.peer
            or entry.source is not None
            or entry.nanostar_amount
            or not entry.id
        ):
            continue
        if isinstance(request, GiftPremiumSubscription):
            if (
                partner.transaction_type == "premium_purchase"
                and partner.premium_subscription_duration == request.month_count
                and entry.amount == request.star_count
            ):
                matches.append(entry.id)
        elif (
            partner.transaction_type == "gift_purchase"
            and partner.gift is not None
            and partner.gift.id == request.gift_id
            and entry.amount == partner.gift.star_count == _GIFTS[int(request.gift_id)]
        ):
            matches.append(entry.id)
    if len(matches) != 1:
        return None
    # برگشت هم می‌تواند همان شناسه را داشته باشد.
    return (
        matches[0]
        if sum(t.id == matches[0] for t in history.transactions) == 1
        else None
    )


def samaritan_request(offer: Offer, actor: int) -> dict[str, str | int]:
    """بدنه محلی /fragment با سقف هزینه ساختگی، بدون شناسه یا نام واقعی."""
    item = offer.ticket.item
    total = Decimal(offer.cost + offer.fee) / _DEMO_TOMAN_PER_TON
    if (
        item.service != "stars"
        or not 50 <= item.units <= 10_000_000
        or not 0 < total <= 100_000
    ):
        raise ValueError("Outside demo contract")
    return {
        "type": "stars",
        "username": "demo_self" if item.peer == actor else "demo_friend",
        "amount": item.units,
        "max_cost_ton": format(total, "f"),
        "idempotency_key": offer.ticket.payment.hex,
    }


def samaritan_match(offer: Offer, actor: int, response: str) -> str | None:
    """نتیجه ساختگی /transactions/search/key. demo_delivered وضعیت قراردادی فروشنده نیست."""
    expected = samaritan_request(offer, actor)
    result = json.loads(response, parse_float=Decimal)
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or result.get("error_code")
        or result.get("error")
    ):
        return None
    tx = result.get("transaction")
    if not isinstance(tx, dict):
        return None
    ref = tx.get("transaction_id")
    if (
        not isinstance(ref, str)
        or not ref
        or tx.get("status") != "demo_delivered"
        or tx.get("error_message")
        or tx.get("product_type") != expected["type"]
        or tx.get("recipient") != expected["username"]
        or type(tx.get("item_quantity")) is not int
        or tx["item_quantity"] != expected["amount"]
        or tx.get("idempotency_key") != expected["idempotency_key"]
        or tx.get("transfer_fee_ton", 0) != 0
    ):
        return None
    for key, amount in (
        ("price_ton", offer.cost),
        ("gas_fee_ton", offer.fee),
        ("total_ton", offer.cost + offer.fee),
    ):
        if (
            type(tx.get(key)) not in (int, Decimal)
            or tx[key] != Decimal(amount) / _DEMO_TOMAN_PER_TON
        ):
            return None
    return ref


def sample_response(offer: Offer, actor: int, receipt: bytes) -> str | None:
    """ایجاد پاسخ محلی در زمان ارسال. استعلام بعدی فقط داده ذخیره‌شده را می‌خواند."""
    item = offer.ticket.item
    if offer.ticket.provider != "trial-b" or item.service in {"boost", "reaction"}:
        return None
    if item.service == "stars":
        order = samaritan_request(offer, actor)
        now = datetime.now(UTC).isoformat()
        tx = {
            "idempotency_key": order["idempotency_key"],
            "recipient": order["username"],
            "item_quantity": order["amount"],
            "product_type": order["type"],
            "transaction_id": receipt.hex(),
            "status": "demo_delivered",
            "created_at": now,
            "updated_at": now,
        }
        # اعداد اعشاری دقیق در JSON، بدون عبور از float.
        cost = Decimal(offer.cost) / _DEMO_TOMAN_PER_TON
        fee = Decimal(offer.fee) / _DEMO_TOMAN_PER_TON
        return (
            '{"ok":true,"transaction":'
            + json.dumps(tx)[:-1]
            + f',"price_ton":{cost},"gas_fee_ton":{fee},"total_ton":{order["max_cost_ton"]}'
            + "}}"
        )
    request = telegram_request(item)
    partner: dict[str, object] = {
        "type": "user",
        "user": {"id": request.user_id, "is_bot": False, "first_name": "نمونه"},
    }
    if isinstance(request, GiftPremiumSubscription):
        stars = request.star_count
        partner.update(
            transaction_type="premium_purchase",
            premium_subscription_duration=request.month_count,
        )
    else:
        stars = _GIFTS[int(request.gift_id)]
        partner.update(
            transaction_type="gift_purchase",
            gift={
                "id": request.gift_id,
                "star_count": stars,
                "sticker": {
                    "file_id": "demo",
                    "file_unique_id": "demo",
                    "type": "regular",
                    "width": 128,
                    "height": 128,
                    "is_animated": False,
                    "is_video": False,
                },
            },
        )
    return json.dumps(
        {
            "transactions": [
                {
                    "id": receipt.hex(),
                    "amount": stars,
                    "date": int(datetime.now(UTC).timestamp()),
                    "receiver": partner,
                }
            ]
        }
    )


def verified(offer: Offer, actor: int, receipt: bytes, response: str | None) -> bool:
    item = offer.ticket.item
    if offer.ticket.provider == "trial-a" or item.service in {"boost", "reaction"}:
        return response is None
    if not response:
        return False
    if item.service == "stars":
        ref = samaritan_match(offer, actor, response)
    else:
        ref = telegram_match(item, StarTransactions.model_validate_json(response))
    return ref == receipt.hex()
