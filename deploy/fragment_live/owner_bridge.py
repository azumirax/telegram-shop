"""ارتباط داخلی پایش با کارگزار خصوصی. نشست و اعتبارنامه‌ها در همان فرایند می‌مانند."""

import base64
import json
import os
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text

from app.fragment_intents import Intents
from app.fragment_review import ReviewOrders
from app.fragment_source import account_id, decode_response
from app.fragment_source.confirmation import report, status
from app.fragment_source.service import Service
from app.fragment_source.session import ServerSession
from deploy.fragment_review import _amount, _post, _wallet, destinations
from deploy.fragment_signer.owner_store import packed, unpacked
from deploy.fragment_signer.purchase import WALLET, Scope, capture, check, digest

from .console import Console


async def serve(console: Console, session: ServerSession, intents: Intents) -> None:
    request = decode_response(await console.reader.readline())
    action = request["action"]
    service = Service(session, intents, recheck_price=True)
    identity = session.identity
    products = await ReviewOrders(service, intents, identity).saved_products()
    product = products[0]
    check(product.kind == "stars" and product.amount == 50, "product")
    session.connection.check()
    actor = intents.actor
    answer: dict[str, object]
    if action == "check":
        await session.heartbeat()
        answer = {"ready": True}
    else:
        key = UUID(str(request["order"]))
        payment = UUID(str(request["payment"]))
        if action == "quote":
            await session.heartbeat()
            address = identity.payer.address
            price = await session.price(product)
            info = await _post("getAddressInformation", address, 6)
            wallet = _wallet(address, info)
            check(wallet.payer == identity.payer, "wallet_changed")
            limit = request["fee_cap"]
            check(type(limit) is int and limit > 0, "limit")
            fee = min(int(str(limit)), _amount(info.get("balance")) - price)
            check(fee > 0, "balance")
            scope = Scope(
                actor,
                key,
                payment,
                WALLET,
                sha256(account_id(address)).digest(),
                digest([identity.telegram_id, product.target]),
                sha256(account_id(destinations()[1])).digest(),
                price + fee,
                fee,
            )
            plan = await capture(
                scope,
                session,
                intents,
                product,
                ttl=min(60, int(os.environ["FEE_TTL"])),
                interval=float(os.environ["FEE_INTERVAL"]),
                rpc_timeout=float(os.environ["FEE_TIMEOUT"]),
            )
            answer = {"plan": packed(plan)}
        else:
            plan = unpacked(str(request["plan"]), actor, key, payment)
            check(
                plan.identity == identity and plan.invoice.product == product,
                "recipient",
            )
            result: str
            if action == "report":
                async with intents.engine.connect() as db:
                    check(
                        bool(
                            await db.scalar(
                                text("""
                        SELECT true FROM shop.orders o JOIN shop.fragment_audit c ON c.order_id=o.id
                        JOIN shop.fragment_audit t ON t.order_id=o.id
                        WHERE o.user_id=:actor AND o.id=:key AND o.payment_id=:payment
                        AND o.service='fragment_owner_50' AND o.state IN ('unknown','delivered')
                        AND c.reason='owner_chain' AND t.reason='owner_submit'
                        AND c.detail->>'signed'=t.detail->>'signed'
                        AND c.detail->>'decision'=:decision AND t.detail->>'hash'=:hash
                    """),
                                {
                                    "actor": actor,
                                    "key": key,
                                    "payment": payment,
                                    "decision": plan.commitment(0, 0, 0),
                                    "hash": str(request["hash"]),
                                },
                            )
                        ),
                        "awaiting_chain",
                    )
                result = await report(
                    session,
                    intents,
                    payment,
                    identity,
                    plan.invoice,
                    base64.b64decode(str(request["packet"]), validate=True),
                    bytes.fromhex(str(request["hash"])),
                )
            elif action == "lookup":
                result = await status(
                    session, intents, payment, identity, plan.invoice, polls=2
                )
            else:
                raise ValueError
            answer = {"status": result}
    await console.send(json.dumps(answer, separators=(",", ":")), "ok")
