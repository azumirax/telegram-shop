"""بازبینی داده ساختگی، بدون درخواست به فرگمنت، تلگرام یا زنجیره."""

from dataclasses import replace
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from test_fragment_source import (
    DEST,
    DEST2,
    NOW,
    PACKAGE,
    REF,
    SOURCE,
    STARS,
    TOKEN,
    fixture,
    one,
)

from app.fragment_source import Invoice, Product
from app.fragment_source.client import ReviewError
from app.fragment_source.connection import Unavailable
from app.fragment_source.inspection import (
    FeeEstimate,
    InvoiceExpectation,
    MainnetEvidence,
    estimate_scope,
    inspect_invoice,
    invoice_digest,
    mainnet_estimate_digest,
)

TOTAL = 1_015_000_002
EXPECTED = InvoiceExpectation(
    payment=uuid4(),
    product=STARS,
    telegram_id=101,
    recipient=TOKEN,
    req_id=REF,
    sender_address=SOURCE,
    allowed_destinations=(DEST, DEST2),
    payment_nanoton=1_000_000_001,
    fee_limit_nanoton=50,
    total_limit_nanoton=TOTAL + 50,
)


def estimate(invoice: Invoice, expected: InvoiceExpectation = EXPECTED) -> FeeEstimate:
    return FeeEstimate(invoice_digest(invoice, expected), 27, NOW, NOW + 15)


@pytest.mark.parametrize(
    "item", [STARS, *(Product("premium", STARS.target, m) for m in (3, 6, 12))]
)
def test_report_preserves_message_order_and_one_fee(item: Product) -> None:
    raw = fixture()
    invoice = replace(one(raw, reserve=50), product=item)
    expected = replace(EXPECTED, product=item)
    fee = estimate(invoice, expected)
    review = inspect_invoice(invoice, expected, fee, now=NOW)
    assert invoice.raw == raw and invoice.fee_nanoton == 0
    assert review.product == item and review.telegram_id == expected.telegram_id
    assert review.payment_nanoton == 1_000_000_001
    assert [m.amount_nanoton for m in review.messages] == [1_000_000_001, 15_000_001]
    assert [m.address for m in review.messages] == [DEST, DEST2]
    assert review.messages[0].payload_hash == sha256(b"\x00\xff\x00").digest()
    assert review.messages[0].state_init_hash == sha256(b"a").digest()
    assert review.messages[1].state_init_hash is None
    assert review.messages_nanoton == TOTAL and review.fee_nanoton == 27
    assert review.maximum_total_nanoton == TOTAL + 50
    assert review.estimated_total_nanoton == TOTAL + 27
    assert review.invoice_expires == NOW + 30 and review.review_expires == NOW + 15
    assert (
        inspect_invoice(invoice, expected, fee, now=NOW + 14, previous=review) == review
    )
    visible = repr((review, *review.messages, fee, expected))
    for secret in (
        SOURCE,
        DEST,
        REF,
        TOKEN,
        item.target,
        str(expected.payment),
        "AP8A",
    ):
        assert secret not in visible


def test_recipient_id_is_compared_without_rewriting_invoice() -> None:
    raw = fixture() | {"telegram_id": "101", "recipient_id": 101}
    item = one(raw, reserve=50)
    assert invoice_digest(item, EXPECTED)
    assert item.raw == raw
    assert item.raw["telegram_id"] == "101"
    for invalid in ("102", "0101", "۱۰۱", False, None):
        with pytest.raises(Unavailable, match="^changed$"):
            invoice_digest(one(raw | {"recipient_id": invalid}, reserve=50), EXPECTED)


def test_mismatched_or_incomplete_evidence_is_rejected() -> None:
    invoice = one(fixture(), reserve=30)
    for expected in (
        replace(EXPECTED, payment=UUID(int=0)),
        replace(EXPECTED, product=Product("premium", STARS.target, 3)),
        replace(EXPECTED, sender_address=DEST),
        replace(EXPECTED, allowed_destinations=()),
        replace(EXPECTED, allowed_destinations=(DEST,)),
        replace(EXPECTED, allowed_destinations=("invalid",)),
        replace(EXPECTED, recipient=""),
        replace(EXPECTED, telegram_id=True),
        replace(EXPECTED, req_id="other"),
        replace(EXPECTED, payment_nanoton=TOTAL),
        replace(EXPECTED, fee_limit_nanoton=29),
        replace(EXPECTED, total_limit_nanoton=2**63),
    ):
        with pytest.raises(Unavailable, match="^changed$"):
            invoice_digest(invoice, expected)
    for product in (PACKAGE, Product("stars", STARS.target, 51)):
        with pytest.raises(Unavailable, match="changed"):
            invoice_digest(
                replace(invoice, product=product), replace(EXPECTED, product=product)
            )
    mismatches: tuple[dict[str, object], ...] = (
        {"telegram_id": 102},
        {"recipient_id": True},
        {"recipient": "other"},
        {"quantity": True},
        {"username": "other"},
        {"item_kind": "premium"},
        {"confirm_params": {"id": REF, "recipient": "other"}},
        {"confirm_params": {}},
    )
    for mismatch in mismatches:
        with pytest.raises(Unavailable, match="changed"):
            invoice_digest(one(fixture() | mismatch), EXPECTED)
    for key in ("from", "network", "unexpected"):
        raw = fixture()
        tx = raw["transaction"]
        assert isinstance(tx, dict)
        if key == "unexpected":
            tx[key] = True
        else:
            del tx[key]
        with pytest.raises(Unavailable, match="changed"):
            invoice_digest(one(raw), EXPECTED)


@pytest.mark.parametrize(
    ("issue", "code"),
    [
        ("network", "invoice_network"),
        ("from", "invoice_sender"),
        ("both", "invoice_network_sender"),
        ("extra", "invoice_fields"),
        ("destination", "invoice_destination"),
        ("reference", "invoice_reference"),
        ("recipient", "invoice_recipient"),
        ("echo", "invoice_echo"),
    ],
)
def test_invoice_diagnostic_keeps_evidence_checks(issue: str, code: str) -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    expected = EXPECTED
    if issue in ("network", "both"):
        del tx["network"]
    if issue in ("from", "both"):
        del tx["from"]
    if issue == "extra":
        tx["unexpected"] = "private"
    if issue == "destination":
        expected = replace(expected, allowed_destinations=(DEST,))
    if issue == "reference":
        raw["confirm_params"] = {}
    if issue == "recipient":
        raw["recipient_id"] = 102
    if issue == "echo":
        raw["username"] = "private"
    with pytest.raises(ReviewError) as error:
        invoice_digest(one(raw), expected)
    assert error.value.code == code and str(error.value) == "changed"


def test_unsigned_only_mainnet_evidence_is_required_and_bound() -> None:
    raw = fixture()
    tx = raw["transaction"]
    assert isinstance(tx, dict)
    del tx["network"]
    invoice = one(raw)
    evidence = MainnetEvidence(
        "-239", SOURCE, NOW, 37, estimate_scope(invoice, EXPECTED)
    )
    fee = FeeEstimate(
        mainnet_estimate_digest(evidence, NOW, NOW + 15), 27, NOW, NOW + 15, evidence
    )
    result = inspect_invoice(invoice, EXPECTED, fee, now=NOW, unsigned_mainnet=True)
    assert result.network_from_wallet and result.digest == fee.digest
    assert invoice.raw == raw and "network" not in tx
    with pytest.raises(ReviewError):
        invoice_digest(invoice, EXPECTED)
    with pytest.raises(ReviewError):
        inspect_invoice(invoice, EXPECTED, fee, now=NOW)
    with pytest.raises(ReviewError):
        inspect_invoice(one(fixture()), EXPECTED, fee, now=NOW, unsigned_mainnet=True)
    with pytest.raises(ReviewError):
        inspect_invoice(
            invoice,
            replace(EXPECTED, payment=uuid4()),
            fee,
            now=NOW,
            unsigned_mainnet=True,
        )
    for invalid in [
        None,
        replace(evidence, network="-3"),
        replace(evidence, sender=DEST),
        replace(evidence, seqno=True),
        replace(evidence, seqno=2**32 - 1),
        replace(evidence, synced_at=NOW - 61),
        replace(evidence, synced_at=NOW + 1),
        replace(evidence, scope=bytes(32)),
    ]:
        digest = (
            mainnet_estimate_digest(invalid, NOW, NOW + 15) if invalid else fee.digest
        )
        with pytest.raises(ReviewError):
            inspect_invoice(
                invoice,
                EXPECTED,
                replace(fee, mainnet=invalid, digest=digest),
                now=NOW,
                unsigned_mainnet=True,
            )
    with pytest.raises(ReviewError):
        inspect_invoice(
            invoice,
            EXPECTED,
            replace(fee, mainnet=replace(evidence, seqno=38)),
            now=NOW,
            unsigned_mainnet=True,
        )
    for bad in (
        raw | {"chain": "-3"},
        raw | {"network": None},
        raw | {"confirm_params": {"id": REF, "network": "-3"}},
        raw | {"confirm_params": {}},
    ):
        with pytest.raises(ReviewError):
            estimate_scope(one(bad), EXPECTED)
    del tx["from"]
    with pytest.raises(ReviewError):
        estimate_scope(one(raw), EXPECTED)


def test_fee_diagnostics_reject_changes() -> None:
    invoice = one(fixture())
    fee = estimate(invoice)
    small = replace(EXPECTED, total_limit_nanoton=TOTAL + 49)
    for report, expectation, code in [
        (replace(fee, digest=bytes(32)), EXPECTED, "estimate_digest"),
        (replace(fee, fee_nanoton=0), EXPECTED, "estimate_fee"),
        (replace(fee, fee_nanoton=51), EXPECTED, "estimate_limit"),
        (estimate(invoice, small), small, "invoice_total"),
    ]:
        with pytest.raises(ReviewError) as error:
            inspect_invoice(invoice, expectation, report, now=NOW)
        assert error.value.code == code and error.value.reason == "changed"


def test_changes_cancel_prior_review_even_after_new_estimate() -> None:
    original = one(fixture())
    fee = estimate(original)
    previous = inspect_invoice(original, EXPECTED, fee, now=NOW)
    for field, value in (
        ("amount", "1000000000"),
        ("address", DEST2),
        ("payload", "Yg=="),
        ("stateInit", "Yg=="),
        ("order", None),
        ("validUntil", NOW + 31),
    ):
        raw = fixture()
        tx = raw["transaction"]
        assert isinstance(tx, dict)
        if field == "order":
            tx["messages"].reverse()
        elif field == "validUntil":
            tx[field] = value
        else:
            tx["messages"][0][field] = value
        changed = one(raw)
        with pytest.raises(Unavailable, match="changed"):
            inspect_invoice(changed, EXPECTED, fee, now=NOW)
        with pytest.raises(Unavailable, match="changed"):
            inspect_invoice(
                changed, EXPECTED, estimate(changed), now=NOW, previous=previous
            )
    for updated in (
        replace(EXPECTED, payment=uuid4()),
        replace(EXPECTED, telegram_id=102),
        replace(EXPECTED, recipient="another"),
        replace(EXPECTED, fee_limit_nanoton=49),
    ):
        with pytest.raises(Unavailable, match="changed"):
            inspect_invoice(original, updated, fee, now=NOW)
    with pytest.raises(Unavailable, match="changed"):
        inspect_invoice(
            original, EXPECTED, replace(fee, fee_nanoton=28), now=NOW, previous=previous
        )


def test_fee_limits_and_clock() -> None:
    invoice = one(fixture())
    fee = estimate(invoice)
    previous = inspect_invoice(invoice, EXPECTED, fee, now=NOW)
    for amount in (0, True, -1, 51):
        with pytest.raises(Unavailable, match="changed"):
            inspect_invoice(
                invoice, EXPECTED, replace(fee, fee_nanoton=amount), now=NOW
            )
    small = replace(EXPECTED, total_limit_nanoton=TOTAL + 49)
    with pytest.raises(Unavailable, match="changed"):
        inspect_invoice(invoice, small, estimate(invoice, small), now=NOW)
    for now in (NOW - 1, NOW + 15, True):
        with pytest.raises(Unavailable, match="expired"):
            inspect_invoice(invoice, EXPECTED, fee, now=now)
    fresh = replace(fee, valid_until=NOW + 100)
    with pytest.raises(Unavailable, match="expired"):
        inspect_invoice(invoice, EXPECTED, fresh, now=NOW + 15, previous=previous)
    assert (
        inspect_invoice(invoice, EXPECTED, fresh, now=NOW + 15).review_expires
        == NOW + 30
    )
    with pytest.raises(Unavailable, match="expired"):
        inspect_invoice(invoice, EXPECTED, fresh, now=NOW + 30)


def test_customer_token_is_explicit_and_cannot_replace_owner_id() -> None:
    from app.fragment_source.inspection import payment_scope

    invoice = one(fixture(), reserve=50)
    by_token = replace(EXPECTED, telegram_id=None, customer_token=True)
    assert payment_scope(invoice, by_token) != payment_scope(invoice, EXPECTED)
    with pytest.raises(Unavailable, match="changed"):
        invoice_digest(invoice, by_token)
    for invalid in (
        replace(by_token, customer_token=False),
        replace(by_token, telegram_id=EXPECTED.telegram_id),
    ):
        with pytest.raises(Unavailable, match="changed"):
            payment_scope(invoice, invalid)
    for value in (101, None, False):
        with pytest.raises(Unavailable, match="changed"):
            payment_scope(one(fixture() | {"telegram_id": value}, reserve=50), by_token)
