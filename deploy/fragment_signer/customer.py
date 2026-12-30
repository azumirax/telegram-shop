"""کنترل مستقل خرید مشتری با شاهد قرارداد و پیام اصلی. بدون دسترسی به کلید و شبکه."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from ton_core import Cell, PublicKey

from app.fragment_fulfilment import Chain, Plan, Supplier
from app.fragment_sales import Offer
from app.fragment_source import Invoice, Product
from app.fragment_source.client import Payer
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    PaymentEvidence,
    inspect_payment,
)
from deploy.fragment_review import _amount, _payer, _wallet, payment_evidence

from . import Stop, chain
from .fee_policy import within_authorization
from .purchase import check, strict_body, strict_message, verified_body_hash


def _proof(
    invoice: Invoice,
    expected: InvoiceExpectation,
    payer: Payer,
    *,
    seqno: int,
    synced: int,
    balance: int,
) -> tuple[PaymentEvidence, Cell]:
    body = strict_body(invoice, expected, seqno)
    proof = payment_evidence(
        invoice, expected, payer, seqno=seqno, synced=synced, balance=balance
    )
    check(body.hash.hex() == proof.body_hash, "message")
    return proof, body


def preflight(
    invoice: Invoice,
    expected: InvoiceExpectation,
    payer: Payer,
    wallet: dict[str, object],
    fee: int,
    now: int,
    storage_fee: int | None = None,
) -> tuple[FeeEstimate, PaymentEvidence]:
    """ورودی کارگزار از استعلام مستقل حساب و تخمین همین پیام در همان نوبت."""
    current = _wallet(payer.address, wallet)
    check(current.payer == payer, "wallet_changed")
    proof, _ = _proof(
        invoice,
        expected,
        payer,
        seqno=current.seqno,
        synced=current.synced,
        balance=_amount(wallet.get("balance")),
    )
    expires = min(invoice.valid_until, current.synced + 60, now + 60)
    digest = proof.digest(
        invoice,
        expected,
        fee=fee,
        checked=now,
        expires=expires,
        storage_fee=storage_fee,
    )
    estimate = FeeEstimate(digest, fee, now, expires, storage_fee=storage_fee)
    inspect_payment(invoice, expected, estimate, proof, now=now)
    return estimate, proof


def _restore(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    evidence: PaymentEvidence,
) -> tuple[Payer, Cell]:
    # بازسازی تاریخی برای تطبیق. پیش از ارسال، کارگزار مهلت و شاهد تازه را هم می‌سنجد.
    inspect_payment(invoice, expected, estimate, evidence, now=estimate.checked_at)
    payer = _payer(evidence.sender, PublicKey(bytes.fromhex(evidence.public_key)))
    proof, body = _proof(
        invoice,
        expected,
        payer,
        seqno=evidence.seqno,
        synced=evidence.synced,
        balance=evidence.balance,
    )
    check(proof == evidence, "wallet_changed")
    return payer, body


def verify_packet(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    evidence: PaymentEvidence,
    packet: bytes,
) -> bytes:
    """کنترل بستهٔ دریافتی از امضاکننده با بدنهٔ دقیق سفارش و کلید عمومی کیف خرید."""
    try:
        payer, body = _restore(invoice, expected, estimate, evidence)
        return verified_body_hash(body, payer, packet)
    except Exception:  # noqa: BLE001 - متن خام بسته یا خطای SDK منتشر نشود.
        raise Stop("packet") from None


def verify_chain(
    invoice: Invoice,
    expected: InvoiceExpectation,
    estimate: FeeEstimate,
    evidence: PaymentEvidence,
    signed: bytes,
    source: dict[str, object],
    target: dict[str, object],
) -> chain.ChainPayment:
    """فقط تطبیق پس از ارسال با اثر ثبت‌شدهٔ بدنه و دو تراکنش نهایی، حتی پس از انقضا."""
    try:
        check(
            type(signed) is bytes and len(signed) == 32 and any(signed), "chain_signed"
        )
        _restore(invoice, expected, estimate, evidence)
        return chain._verify(
            invoice,
            signed,
            source,
            target,
            sender=expected.sender_address,
            checked=estimate.checked_at,
            balance=evidence.balance,
            fee_cap=expected.fee_limit_nanoton,
        )
    except Stop:
        raise
    except Exception:  # noqa: BLE001 - خطاهای پاسخ و مبدل‌های BOC خصوصی‌اند.
        raise Stop("chain_format") from None


type Transactions = tuple[dict[str, object], dict[str, object]]


class Provider(Protocol):
    """ورودی‌های مستقل کارگزار. برنامه یا نشست فروشگاه به کلید دسترسی ندارند."""

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]: ...
    async def estimate(
        self, invoice: Invoice, expected: InvoiceExpectation
    ) -> tuple[dict[str, object], int, int, int]:
        """وضعیت خام حساب، هزینهٔ همین پیام، سهم نگهداری و زمان شروع برآورد به ثانیه."""
        ...

    async def sign_once(self, plan: Plan) -> bytes: ...
    async def submit_once(self, packet: bytes) -> None: ...
    async def transactions(self, signed_body: bytes) -> Transactions | None: ...


@contextmanager
def _boundary() -> Iterator[None]:
    try:
        yield
    except Unavailable:
        raise
    except Stop:
        raise Unavailable("changed") from None
    except Exception:  # noqa: BLE001 - خطاهای خام مرز خصوصی به ربات نمی‌رسند.
        raise Unavailable("unknown") from None


@dataclass(frozen=True, repr=False)
class CustomerSupplier(Supplier):
    """تطبیق محلی کنترل‌های V5R1 و زنجیره با قرارداد موتور سفارش."""

    payer: Payer
    provider: Provider

    async def price(self, product: Product, nano: int) -> tuple[Offer, int]:
        with _boundary():
            return await self.provider.price(product, nano)

    async def preflight(
        self,
        invoice: Invoice,
        expected: InvoiceExpectation,
        *,
        previous: FeeEstimate | None = None,
    ) -> tuple[FeeEstimate, PaymentEvidence]:
        with _boundary():
            check(expected.sender_address == self.payer.address, "wallet_changed")
            strict_message(invoice, expected)
            wallet, fee, storage, checked = await self.provider.estimate(
                invoice, expected
            )
            if previous is not None:
                check(
                    within_authorization(
                        previous.fee_nanoton,
                        previous.storage_fee,
                        fee,
                        storage,
                        expected.fee_limit_nanoton,
                    ),
                    "fee_changed",
                )
            return preflight(
                invoice, expected, self.payer, wallet, fee, checked, storage
            )

    async def sign_once(self, plan: Plan) -> bytes:
        with _boundary():
            payer, _ = _restore(
                plan.invoice, plan.expected, plan.estimate, plan.evidence
            )
            check(payer == self.payer, "wallet_changed")
            plan.check(int(time.time()))
            return await self.provider.sign_once(plan)

    def verify_packet(self, plan: Plan, packet: bytes) -> bytes:
        with _boundary():
            check(plan.expected.sender_address == self.payer.address, "wallet_changed")
            return verify_packet(
                plan.invoice, plan.expected, plan.estimate, plan.evidence, packet
            )

    async def submit_once(self, packet: bytes) -> None:
        with _boundary():
            await self.provider.submit_once(packet)

    async def chain(self, plan: Plan, signed_body: bytes) -> Chain | None:
        with _boundary():
            pair = await self.provider.transactions(signed_body)
            if pair is None:
                return None
            result = verify_chain(
                plan.invoice,
                plan.expected,
                plan.estimate,
                plan.evidence,
                signed_body,
                *pair,
            )
            return Chain(
                result.transaction, result.delivery_tx, result.signed_body, result.fee
            )
