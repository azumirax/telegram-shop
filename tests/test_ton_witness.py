import importlib
import json
import time
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.ton_witness import v5_account

attest = importlib.import_module("deploy.testnet.attest")


def test_state_init_matches_locked_ton_core_071_v5r1() -> None:
    # Public fixture bytes, WalletV5Data at seqno 0, network -3.
    assert (
        v5_account(bytes(range(32))).hex()
        == "00e1a4dc0a005ad6594ee7a1e69fbc06460458bdee230dabd744087f909fb272b8"
    )
    for bad in (bytes(32), b"short"):
        with pytest.raises(ValueError):
            v5_account(bad)


def test_offline_signer_only_accepts_the_canonical_role_network_and_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attest.reader, "raw_id", Mock())
    origin = "https://panel.example"
    request = {
        "network": -3,
        "version": "V5R1",
        "address": "fixture",
        "origin": origin,
        "expires": int(time.time()) + 120,
        "id": uuid4().hex,
        "revision": "0",
        "purpose": "starino-wallet-control/v1",
        "role": "receive",
    }
    raw = attest.wallet.encode(request).decode("ascii")
    assert attest.challenge(raw, origin, "receive") == request
    for edit in (
        {"role": "sale"},
        {"origin": "https://elsewhere.example"},
        {"network": -239},
        {"expires": int(time.time()) - 10},
        {"purpose": "send"},
        {"extra": 1},
    ):
        with pytest.raises(attest.wallet.Stop):
            attest.challenge(
                attest.wallet.encode({**request, **edit}).decode("ascii"),
                origin,
                "receive",
            )
    with pytest.raises(attest.wallet.Stop):
        attest.challenge(json.dumps(request), origin, "receive")
