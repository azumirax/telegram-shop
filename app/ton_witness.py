"""بررسی شاهد عمومی از بازخوان مستقل، بدون دسترسی شبکه یا امضاکننده."""

import json
import time
from hashlib import sha256
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field
from sqlalchemy import RowMapping, text

from app.rules import RuleModel, owner_only
from app.shop import ConflictError, Shop
from app.ton_address import account_id
from app.ton_wallets import lock_wallets

# Same pinned contract as deploy/testnet/wallet.py. No SDK in the web or bot image.
V5_CODE = "20834b7b72b112147e1b2fb457b84e74d1a30f04f737d4f62a668e9552d2b72f"


def v5_account(public_key: bytes) -> bytes:
    """Canonical V5R1 StateInit for Testnet workchain 0, subwallet 0."""
    if len(public_key) != 32 or not any(public_key):
        raise ValueError("Invalid public key")
    # Leaf: allowed bit, seqno=0, wallet id, public key, empty extensions,
    # terminating bit then zero padding. 322 bits, 0 refs, d2=40+41.
    prefix = (1 << 64) | 0x7FFFFFFD
    bits = ((prefix << 256) | int.from_bytes(public_key, "big")) << 7 | 0x20
    leaf = sha256(b"\x00\x51" + bits.to_bytes(41, "big")).digest()
    # StateInit: 2 refs with depths 6 (pinned contract) and 0 (data).
    root = bytes.fromhex("02013400060000" + V5_CODE) + leaf
    return b"\x00" + sha256(root).digest()


class Witness(RuleModel):
    network: Literal[-3]
    code: str = Field(pattern=r"^[a-f0-9]{64}$")
    id: UUID
    public_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    signature: str = Field(pattern=r"^[a-f0-9]{128}$", repr=False)
    source: Literal["offline", "signer"]
    observed: int = Field(gt=0)
    block: int = Field(gt=0)
    legacy_sender: str = Field(min_length=48, max_length=48)
    balance: int = Field(ge=0)
    position: int = Field(gt=0)
    tx: str = Field(pattern=r"^[a-f0-9]{64}$")

    def verify(self, row: RowMapping, origin: str) -> None:
        payload = json.loads(row["challenge"])
        expected = {
            "purpose": "starino-wallet-control/v1",
            "network": -3,
            "version": "V5R1",
            "origin": origin,
            "id": self.id.hex,
            "role": row["role"],
            "address": row["address"],
            "revision": str(row["revision"]),
            "expires": int(row["expires_at"].timestamp()),
        }
        key = bytes.fromhex(self.public_key)
        sender = account_id(self.legacy_sender, testnet=True)
        account = account_id(row["address"], testnet=True)
        if (
            row["id"] != self.id
            or payload != expected
            or self.code != V5_CODE
            or not -5 <= time.time() - self.observed <= 120
            or expected["expires"] <= time.time()
            or self.source != ("offline" if row["role"] == "receive" else "signer")
            or (row["role"] == "receive" and account == sender)
            or account != v5_account(key)
            or not any(bytes.fromhex(self.tx))
        ):
            raise ConflictError
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(
                bytes.fromhex(self.signature), row["challenge"].encode("ascii")
            )
        except InvalidSignature as exc:
            raise ConflictError from exc


async def accept_witness(shop: Shop, origin: str, witness: Witness) -> None:
    """Private stdin only. A web client cannot supply observer output or keys."""
    actor = shop.trial_owner_id
    if not actor:
        raise PermissionError
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        await lock_wallets(db, write=True)
        row = (
            (
                await db.execute(
                    text("""
            SELECT * FROM shop.ton_proposals WHERE id=:id AND actor=:actor AND expires_at>clock_timestamp()
              AND evidence IS NULL AND revision=(SELECT coalesce(max(revision),0) FROM shop.ton_wallet_changes)
        """),
                    {"id": witness.id, "actor": actor},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise ConflictError
        witness.verify(row, origin)
        await db.execute(
            text(
                "UPDATE shop.ton_proposals SET evidence=CAST(:proof AS jsonb) WHERE id=:id"
            ),
            {"id": witness.id, "proof": witness.model_dump_json()},
        )
