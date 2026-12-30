"""احراز غیرمالی سرویس مستقل. این ماژول هیچ کلید کیف، شماره تلفن یا کد ورود نمی‌گیرد."""

import asyncio
import base64
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from app.fragment_source import Product, decode_response
from app.fragment_source.client import _FLOWS, Payer
from app.fragment_source.connection import Connection, Readiness, Unavailable
from app.fragment_source.oauth import OAuthError
from app.fragment_source.ownership import WalletError, proof_timestamp, verify_v2
from app.fragment_source.prices import display_price
from app.fragment_source.transport import ROOT, Storage, Wire, wallet_challenge
from app.fragment_source.vault import COOKIE_KEYS


@dataclass(frozen=True, slots=True, repr=False)
class Identity:
    telegram_id: int
    payer: Payer

    def __post_init__(self) -> None:
        if (
            type(self.telegram_id) is not int
            or self.telegram_id <= 0
            or not self.payer.state_init
            or not re.fullmatch(r"0:[a-f0-9]{64}", self.payer.address)
        ):
            raise Unavailable("session")


@dataclass(frozen=True, slots=True, repr=False)
class Challenge:
    payload: str
    issued: int
    expires: int
    address: str
    domain: str = "fragment.com"


@dataclass(frozen=True, slots=True, repr=False)
class Answer:
    """فقط حساب و آیتم ton_proof از مسیر خصوصی کیف، بدون پارامتر مالی."""

    account: bytes
    item: bytes
    device: Mapping[str, object] | None = None


def _wallet_proof(
    answer: Answer, payer: Payer, challenge: Challenge
) -> dict[str, object]:
    try:
        account = decode_response(answer.account)
        item = decode_response(answer.item)
    except (ValueError, TypeError):
        raise WalletError("proof_format") from None
    if account != json.loads(payer.account()) or payer.address != challenge.address:
        raise WalletError("account_format")
    proof = item.get("proof")
    if (
        item.keys() != {"name", "proof"}
        or item["name"] != "ton_proof"
        or not isinstance(proof, dict)
        or proof.keys() != {"domain", "signature", "payload", "timestamp"}
    ):
        raise WalletError("proof_format")
    if proof["domain"] != {
        "value": challenge.domain,
        "lengthBytes": len(challenge.domain.encode()),
    }:
        raise WalletError("proof_domain")
    proof["timestamp"] = proof_timestamp(proof["timestamp"])
    encoded = proof["signature"]
    if not isinstance(encoded, str) or len(encoded) != 88:
        raise WalletError("proof_signature")
    try:
        signature = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise WalletError("proof_signature") from None
    if base64.b64encode(signature).decode() != encoded:
        raise WalletError("proof_signature")
    verify_v2(
        address=payer.address,
        public_key=bytes.fromhex(payer.public_key),
        domain=challenge.domain,
        payload=proof["payload"],
        expected_payload=challenge.payload,
        issued=challenge.issued,
        expires=challenge.expires,
        timestamp=proof["timestamp"],
        signature=signature,
        now=int(time.time()),
    )
    return proof


type ProofApproval = Callable[[Challenge], Awaitable[Answer]]
type TelegramApproval = Callable[[], Awaitable[str]]
type Identify = Callable[[bytes], tuple[int, str] | None]


def _check_json(raw: bytes) -> dict[str, object]:
    data = decode_response(raw)
    if data.get("challenge"):
        raise Unavailable("blocked")
    if any(
        data.get(k) for k in ("need_login", "need_ton", "need_verify", "unauthorized")
    ):
        raise Unavailable("session")
    return data


class ServerSession:
    """یک نمونه برای یک حساب تاییدشده و یک نویسنده در سرویس جدا از ربات."""

    def __init__(
        self,
        wire: Wire,
        identity: Identity,
        *,
        identify: Identify,
        device: Mapping[str, object] | None,
        lifetime: int,
        approval_timeout: int,
    ) -> None:
        if (
            type(approval_timeout) is not int
            or type(lifetime) is not int
            or not 0 < approval_timeout < lifetime < 2**63
        ):
            raise Unavailable("session")
        self._wire = wire
        self._expected = identity
        self._identify = identify
        self._device = self._encode_device(device) if device is not None else ""
        self._lifetime = lifetime
        self._timeout = approval_timeout
        self._ready = False
        self._generation = 0

    @property
    def identity(self) -> Identity:
        return self._expected

    @staticmethod
    def _encode_device(device: Mapping[str, object]) -> str:
        if (
            set(device)
            != {"platform", "appName", "appVersion", "maxProtocolVersion", "features"}
            or any(
                not isinstance(device[k], str) or not device[k]
                for k in ("platform", "appName", "appVersion")
            )
            or device["maxProtocolVersion"] != 2
            or not isinstance(device["features"], list)
        ):
            raise WalletError("wallet_device")
        return json.dumps(dict(device), allow_nan=False, separators=(",", ":"))

    @property
    def payer(self) -> Payer:
        return self._expected.payer

    @property
    def storage(self) -> Storage:
        return self._wire.vault

    @property
    def connection(self) -> Connection:
        return self._wire.connection

    async def close(self) -> None:
        """پایان کار فرایند، بدون حذف نشست معتبر قابل بازیابی."""
        self._generation += 1
        self._ready = False
        self.connection.close()
        await self._wire.aclose()

    async def revoke(self) -> None:
        self._generation += 1
        self._ready = False
        self._wire.clear()
        try:
            self._wire.connection.revoke()
        finally:
            await self._wire.vault.revoke()

    async def _stop(self, error: Unavailable) -> None:
        self._ready = False
        self._wire.clear()
        if error.reason == "blocked":
            await self._wire.vault.pause(0)
        if error.reason in {"session", "changed", "blocked", "expired", "response"}:
            await self._wire.vault.revoke()

    async def _login_post(self, method: str, html: bytes, **fields: str) -> None:
        body = await self._wire.request(
            ROOT, login=True, method=method, fields=fields, html=html
        )
        try:
            data = _check_json(body)
        except Unavailable:
            raise
        except ValueError:
            if method == "logIn":
                raise OAuthError("fragment_login_format") from None
            raise
        if (
            data.get("error")
            or data.get("pending")
            or data.get("ok", True) is not True
            or data.get("verified", True) is not True
            or not (data.get("ok") is True or data.get("verified") is True)
        ):
            if method == "checkTonProofAuth":
                raise WalletError(
                    "fragment_proof_pending"
                    if data.get("pending")
                    else "fragment_proof_rejected"
                )
            if not (
                data.get("error")
                or data.get("pending")
                or "ok" in data
                or "verified" in data
            ):
                raise OAuthError("fragment_login_ack")
            raise OAuthError(
                "fragment_login_pending"
                if data.get("pending")
                else "fragment_login_rejected"
            )

    async def _wallet(self, approve: ProofApproval, *, refresh: bool = False) -> None:
        wire = self._wire
        payer = self._expected.payer
        html = await wire.request(ROOT, login=True)
        if refresh:
            # پیش از نمایش چالش برای تمدید باید هر دو هویت هنوز معتبر باشند.
            self._identity(html)
        now = int(time.time())
        challenge = Challenge(
            wallet_challenge(html),
            now,
            min(now + self._timeout, wire.expires),
            payer.address,
        )
        if not wire.cookies.get("stel_ssid") or now >= challenge.expires:
            raise Unavailable("session")
        await wire.vault.consume(challenge.payload)
        wire.connection.check_establishing()
        async with asyncio.timeout(challenge.expires - time.time()):
            answer = await approve(challenge)
            proof = _wallet_proof(answer, payer, challenge)
            if answer.device is not None:
                self._device = self._encode_device(answer.device)
            if not self._device:
                raise WalletError("wallet_device")
            wire.cookies.pop("stel_ton_token", None)
            await self._login_post(
                "checkTonProofAuth",
                html,
                account=payer.account(),
                device=self._device,
                proof=json.dumps(proof),
            )
        if not wire.cookies.get("stel_ton_token"):
            raise WalletError("fragment_wallet_cookie")

    async def _telegram(self, approve: TelegramApproval) -> None:
        # فقط نتیجه تاییدشده OAuth مخصوص Fragment از مرز خصوصی صاحب حساب.
        html = await self._wire.request(ROOT, login=True)
        async with asyncio.timeout(self._timeout):
            token = await approve()
            if not isinstance(token, str) or not re.fullmatch(
                r"[A-Za-z0-9_+/\-]{1,16384}={0,2}", token
            ):
                raise OAuthError("fragment_login_format")
            try:
                await self._login_post("logIn", html, auth=token)
            except OAuthError:
                raise
            except Unavailable as exc:
                if exc.reason == "session":
                    raise OAuthError("fragment_login_rejected") from None
                raise
            if not self._wire.cookies.get("stel_token"):
                raise OAuthError("fragment_login_cookie")

    def _identity(self, html: bytes) -> None:
        expected = self._expected
        subject = self._identify(html)
        if (
            not self._device
            or self._wire.cookies.keys() != COOKIE_KEYS
            or subject is None
            or type(subject[0]) is not int
            or subject != (expected.telegram_id, expected.payer.address)
        ):
            raise OAuthError("fragment_identity")

    async def connect(
        self,
        mode: Literal["login", "restore", "refresh"],
        *,
        wallet: ProofApproval | None = None,
        telegram: TelegramApproval | None = None,
    ) -> None:
        """تمدید فقط برای کیف در نشست تلگرام معتبر و با اثبات تازه است."""
        wire = self._wire
        generation = self._generation
        async with wire.connection.establishing():
            self._ready = False
            established = False
            wire.clear()
            try:
                if generation != self._generation:
                    raise Unavailable("session")
                if await wire.vault.paused():
                    raise Unavailable("limited")
                wire.expires = int(time.time()) + self._lifetime
                if mode == "login" and wallet and telegram:
                    await wire.vault.revoke()
                    wire.cookies["stel_dt"] = str(time.timezone // 60)
                    await self._wallet(wallet)
                    if "stel_token" not in wire.cookies:
                        await self._telegram(telegram)
                elif mode in ("restore", "refresh") and telegram is None:
                    stored = await wire.vault.load()
                    if not stored:
                        raise Unavailable("session")
                    cookies, expires = stored
                    wire.cookies.update(cookies)
                    wire.expires = min(wire.expires, expires)
                    if mode == "refresh" and wallet:
                        if not wire.cookies.get("stel_token"):
                            raise Unavailable("session")
                        await self._wallet(wallet, refresh=True)
                    elif mode != "restore" or wallet is not None:
                        raise Unavailable("changed")
                else:
                    raise Unavailable("session")
                self._identity(await wire.request(ROOT, login=True))
                wire.connection.check_establishing()
                await wire.vault.save(wire.cookies, wire.expires)
                wire.connection.check_establishing()
                if generation != self._generation:
                    raise Unavailable("session")
                if wire.expires <= time.time():
                    raise Unavailable("expired")
                established = True
            except TimeoutError:
                await self._stop(Unavailable("expired"))
                raise Unavailable("expired") from None
            except Unavailable as exc:
                await self._stop(exc)
                raise
            finally:
                if not established:
                    wire.clear()
        wire.connection.authorize(expires_at=wire.expires)
        self._ready = True

    async def _persist_rotation(self, before: tuple[dict[str, str], int]) -> None:
        wire = self._wire
        wire.connection.shorten(wire.expires)
        if before != (wire.cookies, wire.expires):
            await wire.vault.save(wire.cookies, wire.expires)

    async def price(self, product: Product) -> int:
        if product.kind not in ("stars", "premium"):
            raise Unavailable("changed")
        async with self.connection.operation():
            return await self._price_locked(product)

    async def _price_locked(self, product: Product, *, customer: bool = False) -> int:
        """خواندن قیمت در عملیات جاری، بدون گرفتن دوباره قفل اتصال."""
        return await self._option_locked(
            product.kind, product.amount, customer=customer
        )

    async def _option_locked(self, kind: str, amount: int, *, customer: bool) -> int:
        if kind not in {"premium", "stars"}:
            raise Unavailable("changed")
        wire = self._wire
        try:
            if not self._ready:
                raise Unavailable("session")
            before = wire.cookies.copy(), wire.expires
            await wire.connection.before_request(retry=False)
            html = await wire.request(ROOT + _FLOWS[kind][0][1:], login=False)
            self._identity(html)
            await self._persist_rotation(before)
            try:
                return display_price(html, kind, amount)
            except Unavailable:
                # نبود قیمت این گزینه پس از احراز هویت دلیل ابطال کل نشست نیست.
                if customer:
                    raise Unavailable("price_changed") from None
                raise
        except Unavailable as exc:
            if exc.reason != "price_changed":
                await self._stop(exc)
            raise

    async def heartbeat(self) -> None:
        """فقط خواندن هویت جاری، حتی وقتی سفارشی ثبت نشده است."""
        wire = self._wire
        async with wire.connection.operation():
            try:
                if not self._ready:
                    raise Unavailable("session")
                before = wire.cookies.copy(), wire.expires
                html = await wire.request(ROOT, login=False)
                wire.connection.check()
                self._identity(html)
                await self._persist_rotation(before)
            except Unavailable as exc:
                await self._stop(exc)
                raise

    async def discard_expired(self) -> None:
        """مهلت اتصال محلی بر محتوای خزانه مقدم است."""
        if self.connection.state == Readiness.EXPIRED:
            await self._stop(Unavailable("expired"))

    async def call(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        if method == "confirmReq" or "boc" in fields:
            raise Unavailable("changed")
        return await self._post_page(page, method, fields)

    async def _report_purchase(
        self, product: Product, fields: Mapping[str, str | int]
    ) -> bytes:
        """فقط پس از کنترل پیوند پرداخت در confirmation و زیر قفل نشست."""
        if product.kind not in ("stars", "premium"):
            raise Unavailable("changed")
        _, body = await self._post_page(
            ROOT + _FLOWS[product.kind][0][1:], "confirmReq", fields
        )
        return body

    async def _post_page(
        self, page: str, method: str, fields: Mapping[str, str | int]
    ) -> tuple[int, bytes]:
        wire = self._wire
        wire.connection.check()
        if not self._ready:
            raise Unavailable("session")
        data = dict(fields)
        if "account" in data:
            if data["account"] != self._expected.payer.account():
                raise Unavailable("changed")
            data["device"] = self._device
        if data.get("payment_method", "ton") != "ton":
            raise Unavailable("changed")
        try:
            before = wire.cookies.copy(), wire.expires
            html = await wire.request(page, login=False)
            self._identity(html)
            await self._persist_rotation(before)
            before = wire.cookies.copy(), wire.expires
            if method == "confirmReq":
                raw = await wire._report_purchase(page, data, html)
            else:
                raw = await wire.request(
                    page, login=False, method=method, fields=data, html=html
                )
            _check_json(raw)
            if self._ready:
                await self._persist_rotation(before)
            return 200, raw
        except Unavailable as exc:
            if exc.reason != "offline":
                await self._stop(exc)
            raise
