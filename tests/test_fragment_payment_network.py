"""مرز اعتماد برآورد و خرید بدون هیچ ارتباط واقعی یا ساخت کلید."""

from dataclasses import replace
from uuid import uuid4

import pytest
from test_fragment_inspection import EXPECTED, TOTAL
from test_fragment_source import NOW, SOURCE, fixture, one

from app.fragment_source import Invoice
from app.fragment_source.client import ReviewError
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    MainnetEvidence,
    PaymentEvidence,
    estimate_scope,
    inspect_invoice,
    inspect_payment,
    mainnet_estimate_digest,
    network_source,
    payment_scope,
)

EVIDENCE = PaymentEvidence(
    "-239", SOURCE, "ba" * 32, "31" * 32, 2147483409, 37, NOW, TOTAL + 50, "aa" * 32
)


def payment(invoice: Invoice) -> FeeEstimate:
    return FeeEstimate(
        EVIDENCE.digest(invoice, EXPECTED, fee=8, checked=NOW, expires=NOW + 15),
        8,
        NOW,
        NOW + 15,
    )


@pytest.mark.parametrize("implicit", [True, False])
def test_payment_bound_to_original_network_and_every_message(implicit: bool) -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    if implicit:
        del tx["network"]
    invoice = one(raw)
    fee = payment(invoice)
    expected_source = "connected_v5r1_mainnet" if implicit else "transaction_mainnet"
    assert network_source(invoice) == expected_source
    assert payment_scope(invoice, EXPECTED) != estimate_scope(invoice, EXPECTED)
    report = inspect_payment(invoice, EXPECTED, fee, EVIDENCE, now=NOW)
    assert report.network_from_wallet is implicit
    assert invoice.raw == raw and report.digest == fee.digest
    assert len(report.messages) == 2 and report.maximum_total_nanoton == TOTAL + 50
    for altered in (
        replace(EVIDENCE, network="-3"),
        replace(EVIDENCE, sender="0:" + "ba" * 32),
        replace(EVIDENCE, public_key="d1" * 32),
        replace(EVIDENCE, wallet_id=0),
        replace(EVIDENCE, seqno=True),
        replace(EVIDENCE, seqno=38),
        replace(EVIDENCE, code_hash="fc" * 32),
        replace(EVIDENCE, body_hash="fb" * 32),
        replace(EVIDENCE, synced=NOW - 50),
        replace(EVIDENCE, balance=EVIDENCE.balance + 1),
    ):
        with pytest.raises(ReviewError):
            inspect_payment(invoice, EXPECTED, fee, altered, now=NOW)
    for changed in (
        replace(fee, fee_nanoton=7),
        replace(fee, checked_at=NOW - 1),
        replace(fee, valid_until=NOW + 20),
    ):
        with pytest.raises(ReviewError):
            inspect_payment(invoice, EXPECTED, changed, EVIDENCE, now=NOW)
    with pytest.raises(ReviewError):
        inspect_payment(
            invoice, replace(EXPECTED, payment=uuid4()), fee, EVIDENCE, now=NOW
        )
    for now in (NOW + 15, NOW + 16):
        with pytest.raises(Unavailable, match="expired"):
            inspect_payment(invoice, EXPECTED, fee, EVIDENCE, now=now)
    assert inspect_payment(invoice, EXPECTED, fee, EVIDENCE, now=NOW + 14) == report
    tx["messages"].reverse()
    with pytest.raises(ReviewError):
        inspect_payment(one(raw), EXPECTED, fee, EVIDENCE, now=NOW)
    tx["messages"].reverse()
    if implicit:
        tx["network"] = "-239"
    else:
        del tx["network"]
    with pytest.raises(ReviewError):
        inspect_payment(one(raw), EXPECTED, fee, EVIDENCE, now=NOW)


@pytest.mark.parametrize("implicit", [True, False])
def test_financial_and_unsigned_scopes_cannot_be_exchanged(implicit: bool) -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    if implicit:
        del tx["network"]
    invoice = one(raw)
    digest = estimate_scope(invoice, EXPECTED)
    evidence = None
    if implicit:
        evidence = MainnetEvidence("-239", SOURCE, NOW, 37, digest)
        digest = mainnet_estimate_digest(evidence, NOW, NOW + 15)
    quote = FeeEstimate(digest, 8, NOW, NOW + 15, evidence)
    assert inspect_invoice(invoice, EXPECTED, quote, now=NOW, unsigned_mainnet=implicit)
    with pytest.raises(ReviewError):
        inspect_payment(invoice, EXPECTED, quote, EVIDENCE, now=NOW)
    with pytest.raises(ReviewError):
        inspect_invoice(
            invoice, EXPECTED, payment(invoice), now=NOW, unsigned_mainnet=implicit
        )


@pytest.mark.parametrize("value", ["-3", "-239 ", None, "", -239, False, {}, []])
def test_absent_is_not_empty_and_conflicts_are_rejected(value: object) -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    tx["network"] = value
    with pytest.raises(ValueError):
        one(raw)
    del tx["network"]
    for field in ("network", "chain", "global_id", "network_id"):
        with pytest.raises(ReviewError):
            payment_scope(one(raw | {field: value}), EXPECTED)
        confirm = raw["confirm_params"]
        assert isinstance(confirm, dict)
        with pytest.raises(ReviewError):
            payment_scope(
                one(raw | {"confirm_params": confirm | {field: value}}), EXPECTED
            )
    del tx["from"]
    with pytest.raises(ReviewError):
        payment_scope(one(raw), EXPECTED)
