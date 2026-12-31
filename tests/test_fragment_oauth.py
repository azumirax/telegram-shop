"""داده‌های گذرای امضاشده طبق Telegram Login و مسیر QR منبع ۱۴٫۷٫۰."""

import asyncio
import base64
import gzip
import json
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, quote, unquote

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from test_fragment_session import Provider

from app.fragment_source.connection import Readiness, Unavailable
from app.fragment_source.live import LiveIdentity
from app.fragment_source.oauth import OAuthError, _result, telegram
from app.fragment_source.vault import COOKIE_KEYS

ISSUER = "https://oauth.telegram.org"
CLIENT = "5444323279"
NOW = 1800000000


def url64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def dump(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


class Signed:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = self.key.public_key().public_numbers()
        self.jwk: dict[str, object] = {
            "kid": "test",
            "kty": "RSA",
            "alg": "RS256",
            "key_ops": ["verify"],
            "ext": True,
            "e": url64(public.e.to_bytes(3)),
            "n": url64(public.n.to_bytes(256)),
        }
        self.keys = dump(
            {"keys": [{"kid": "other", "kty": "EC", "alg": "ES256"}, self.jwk]}
        )

    def jwt(self, claims: dict[str, object], **meta: object) -> str:
        header = url64(dump({"alg": "RS256", "kid": "test", **meta}))
        pair = header + "." + url64(dump(claims))
        return (
            pair
            + "."
            + url64(self.key.sign(pair.encode(), padding.PKCS1v15(), hashes.SHA256()))
        )


@pytest.fixture(scope="module")
def signed() -> Signed:
    return Signed()


def profile(now: int = NOW) -> dict[str, object]:
    return {
        "iss": ISSUER,
        "aud": CLIENT,
        "sub": "999001",
        "id": 100,
        "iat": now,
        "exp": now + 180,
        "name": "آزمون + %2F 😃",
        "preferred_username": "sample",
    }


def push(data: object) -> bytes:
    return b"#tgAuthResult=" + url64(dump(data)).encode()


@pytest.mark.parametrize("encoding", ["url", "base64", "uri", "escaped"])
def test_original_result_kept(signed: Signed, encoding: str) -> None:
    claims = profile()
    data = dump({"user": claims, "id_token": signed.jwt(claims)})
    if encoding == "uri":
        data = quote(data, safe="~()*!.'-_").encode()
    encoded = url64(data) if encoding == "url" else base64.b64encode(data).decode()
    value = quote(encoded, safe="") if encoding == "escaped" else encoded
    body = f'<script>location.href="https://fragment.com/#tgAuthResult={value}"</script>'.encode()
    with patch("time.time", return_value=NOW):
        assert _result(body, signed.keys, 100, NOW) == encoded


@pytest.mark.parametrize("shape", ["message", "escaped", "script", "callback"])
def test_official_callback(signed: Signed, shape: str) -> None:
    claims = profile()
    jwt = signed.jwt(claims)
    event = dump({"event": "auth_result", "result": jwt})
    callback = {"id_token": jwt, "user": claims}
    if shape == "escaped":
        event = dump(event.decode())
    if shape == "script":
        event = ("{event:'auth_result',result:'" + jwt + "'}").encode()
    body = (
        b"window.opener.postMessage(" + event + b",origin);"
        if shape != "callback"
        else dump(callback)
    )
    with patch("time.time", return_value=NOW):
        result = _result(body, signed.keys, 100, NOW)
    assert (
        json.loads(unquote(base64.b64decode(result, validate=True).decode()))
        == callback
    )


@pytest.mark.parametrize("wrapper", ["compact", "string", "quoted_json", "uri_string"])
def test_signed_value_inside_envelope(signed: Signed, wrapper: str) -> None:
    token = signed.jwt(profile())
    raw = token.encode()
    if wrapper == "quoted_json":
        raw = dump(dump({"id_token": token}).decode())
    if wrapper == "string":
        raw = dump(token)
    if wrapper == "uri_string":
        raw = quote(dump(token), safe="").encode()
    original = url64(raw)
    with patch("time.time", return_value=NOW):
        assert (
            _result(b"#tgAuthResult=" + original.encode(), signed.keys, 100, NOW)
            == original
        )
    stopped(
        b"#tgAuthResult="
        + url64(signed.jwt({**profile(), "id": 101}).encode()).encode(),
        signed.keys,
        "oauth_account",
    )


def post_message(jwt: str, origin: str = "https://fragment.com") -> bytes:
    # قالب عمومی push تلگرام با توکن گذرای آزمون به جای نتیجه منفی.
    return (
        "<script>window.opener.postMessage(JSON.stringify({event: 'auth_result', "
        f"result: {json.dumps(jwt)}, origin: '{origin}'"
        "}), 'https://fragment.com');</script>"
    ).encode()


@pytest.mark.parametrize("shape", ["script", "json", "escaped_slashes", "envelope"])
def test_message_origin_matches_fragment(signed: Signed, shape: str) -> None:
    claims = profile()
    token = signed.jwt(claims)
    data = {"event": "auth_result", "result": token, "origin": "https://fragment.com"}
    body = post_message(token)
    if shape == "json":
        body = dump(data)
    elif shape == "escaped_slashes":
        body = body.replace(b"/", rb"\/")
    elif shape == "envelope":
        body = push(data)
    with patch("time.time", return_value=NOW):
        result = _result(body, signed.keys, 100, NOW)
    if shape == "envelope":
        assert result.encode() == body.partition(b"=")[2]
    else:
        assert json.loads(
            unquote(base64.b64decode(result, validate=True).decode())
        ) == {"id_token": token, "user": claims}


@pytest.mark.parametrize(
    "origin",
    [
        "https://fragment.com.evil.example",
        "http://fragment.com",
        "https://fragment.com/",
        "https://oauth.telegram.org",
        "https://fragment.com:443",
        "",
        "https://fragment.com@evil.example",
    ],
)
def test_wrong_origin_stops_even_for_valid_signature(
    signed: Signed, origin: str
) -> None:
    token = signed.jwt(profile())
    data = {"event": "auth_result", "result": token, "origin": origin}
    for body in (post_message(token, origin), dump(data), push(data)):
        stopped(body, signed.keys, "oauth_message_origin")


def test_push_with_two_representations(signed: Signed) -> None:
    token = signed.jwt(profile())
    original = push({"id_token": token})
    page = post_message(token) + original
    with patch("time.time", return_value=NOW):
        assert (
            _result(page, signed.keys, 100, NOW) == original.partition(b"=")[2].decode()
        )
    other = signed.jwt({**profile(), "id": 101})
    stopped(post_message(other) + original, signed.keys, "oauth_result_ambiguous")
    stopped(
        post_message(token, "https://wrong.example") + original,
        signed.keys,
        "oauth_message_origin",
    )
    negative = post_message(token).replace(dump(token), b"false")
    stopped(negative + original, signed.keys, "oauth_result_error")
    stopped(negative + push(False), signed.keys, "oauth_result_error")


def test_message_origin_never_replaces_token_checks(signed: Signed) -> None:
    claims = profile()
    token = signed.jwt(claims)
    stopped(
        post_message(signed.jwt({**claims, "id": 101})), signed.keys, "oauth_account"
    )
    stopped(
        post_message(signed.jwt({**claims, "aud": "other"})),
        signed.keys,
        "oauth_audience",
    )
    stopped(
        post_message(signed.jwt({**claims, "iat": NOW - 2, "exp": NOW})),
        signed.keys,
        "oauth_token_expired",
    )
    tampered = (
        token.split(".")[0]
        + "."
        + url64(dump({**claims, "sub": "x"}))
        + "."
        + token.split(".")[2]
    )
    stopped(post_message(tampered), signed.keys, "oauth_signature")
    stopped(
        post_message(token).replace(dump(token), b"false"),
        signed.keys,
        "oauth_result_error",
    )
    stopped(
        post_message(token).replace(
            b"origin:", b"origin: 'https://fragment.com',origin:"
        ),
        signed.keys,
        "oauth_message_fields",
    )
    stopped(
        post_message(token).replace(
            b"origin: 'https://fragment.com'", b"origin: location.origin"
        ),
        signed.keys,
        "oauth_message_format",
    )
    stopped(
        post_message(token).replace(b"origin:", b"other:"),
        signed.keys,
        "oauth_message_fields",
    )
    stopped(post_message(token) * 2, signed.keys, "oauth_result_ambiguous")


def test_js_message_uses_only_literal_event_and_result(signed: Signed) -> None:
    token = signed.jwt(profile())
    event = ("{'result':'" + token + "',\"event\":'auth_result',}").encode()
    with patch("time.time", return_value=NOW):
        result = _result(b"postMessage(" + event + b",origin)", signed.keys, 100, NOW)
    assert json.loads(unquote(base64.b64decode(result).decode()))["id_token"] == token


def stopped(body: bytes, keys: bytes, code: str, issued: int = NOW - 10) -> None:
    with (
        patch("time.time", return_value=NOW),
        pytest.raises(OAuthError, match="^session$") as exc,
    ):
        _result(body, keys, 100, issued)
    assert exc.value.code == code


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"iss": ISSUER + "/"}, "oauth_issuer"),
        ({"aud": "other"}, "oauth_audience"),
        ({"aud": [CLIENT, "other"]}, "oauth_audience"),
        ({"azp": "other"}, "oauth_audience"),
        ({"id": True}, "oauth_id_type"),
        ({"id": None}, "oauth_id_null"),
        ({"id": {"id": 100}}, "oauth_id_type"),
        ({"id": "0100"}, "oauth_id_format"),
        ({"id": "101", "sub": "100"}, "oauth_account"),
        ({"id": "0"}, "oauth_id_format"),
        ({"id": 0}, "oauth_id_range"),
        ({"id": 2**52}, "oauth_id_range"),
        ({"id": str(2**52)}, "oauth_id_format"),
        ({"id": 101, "sub": "100"}, "oauth_account"),
        ({"iat": NOW - 11}, "oauth_before_login"),
        ({"iat": NOW + 1}, "oauth_future"),
        ({"iat": NOW - 1, "exp": NOW}, "oauth_token_expired"),
        ({"nbf": NOW + 1}, "oauth_not_yet_valid"),
        ({"iat": True}, "oauth_time_format"),
        ({"exp": str(NOW + 5)}, "oauth_time_format"),
    ],
)
def test_claims(signed: Signed, change: dict[str, object], code: str) -> None:
    stopped(push({"id_token": signed.jwt({**profile(), **change})}), signed.keys, code)


@pytest.mark.parametrize("user_id", [100, 2**32 + 5, 2**52 - 1])
@pytest.mark.parametrize("as_text", [True, False])
def test_exact_signed_id_preserves_original(
    signed: Signed, user_id: int, as_text: bool
) -> None:
    claims = {**profile(), "id": str(user_id) if as_text else user_id}
    jwt = signed.jwt(claims)
    data = {"id_token": jwt, "user": claims}
    original = push(data)
    with patch("time.time", return_value=NOW):
        assert (
            _result(original, signed.keys, user_id, NOW)
            == original.partition(b"=")[2].decode()
        )
        result = _result(post_message(jwt), signed.keys, user_id, NOW)
        assert (
            json.loads(unquote(base64.b64decode(result, validate=True).decode()))
            == data
        )
        with pytest.raises(OAuthError) as exc:
            _result(original, signed.keys, user_id - 1, NOW)
        assert exc.value.code == "oauth_account"


@pytest.mark.parametrize(
    "value",
    [
        "+100",
        "100 ",
        " 100",
        "-100",
        "1e2",
        "100.0",
        "1_00",
        "۱۰۰",
        "１００",
        "100\n",
        "",
        "1" * 60,
    ],
)
def test_noncanonical_id_never_matches(signed: Signed, value: str) -> None:
    stopped(
        post_message(signed.jwt({**profile(), "id": value, "sub": "100"})),
        signed.keys,
        "oauth_id_format",
    )


def test_id_never_inferred_and_unsigned_user_not_trusted(signed: Signed) -> None:
    claims = profile()
    del claims["id"]
    claims["sub"] = "100"
    stopped(
        push({"id_token": signed.jwt(claims), "user": {"id": 100}}),
        signed.keys,
        "oauth_id_missing",
    )
    jwt = signed.jwt(profile())
    stopped(
        push({"id_token": jwt, "user": {**profile(), "id": 101}}),
        signed.keys,
        "oauth_user_mismatch",
    )
    stopped(push({"id_token": jwt}), signed.keys, "oauth_clock", NOW + 1)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"kid": None}, "oauth_key_id"),
        ({"kid": "unknown"}, "oauth_key_unknown"),
        ({"alg": "none"}, "oauth_algorithm"),
        ({"alg": "ES256"}, "oauth_algorithm"),
        ({"jku": "untrusted"}, "oauth_algorithm"),
        ({"crit": []}, "oauth_algorithm"),
    ],
)
def test_header(signed: Signed, change: dict[str, object], code: str) -> None:
    stopped(push({"id_token": signed.jwt(profile(), **change)}), signed.keys, code)


def test_keys_and_signature(signed: Signed) -> None:
    jwt = signed.jwt(profile())
    body = push({"id_token": jwt})
    stopped(body, b"[]", "oauth_keys_format")
    stopped(body, dump({"keys": [signed.jwk, signed.jwk]}), "oauth_key_ambiguous")
    changes: list[dict[str, object]] = [
        {"kty": "EC"},
        {"alg": "HS256"},
        {"use": "enc"},
        {"key_ops": ["sign"]},
        {"n": "AA"},
        {"e": None},
    ]
    for change in changes:
        stopped(body, dump({"keys": [{**signed.jwk, **change}]}), "oauth_key_invalid")
    header, _, sig = jwt.split(".")
    stopped(
        push(
            {
                "id_token": header
                + "."
                + url64(dump({**profile(), "id": 101}))
                + "."
                + sig
            }
        ),
        signed.keys,
        "oauth_signature",
    )


def test_corrupt_result_no_search_for_arbitrary_jwt(signed: Signed) -> None:
    jwt = signed.jwt(profile())
    good = push({"id_token": jwt})
    for value, code in [
        (b'"' + jwt.encode() + b'"', "oauth_result_missing"),
        (b"tgAuthResult=" + url64(b"opaque").encode(), "oauth_envelope_type"),
        (b"tgAuthResult=" + url64(b'"unterminated').encode(), "oauth_envelope_string"),
        (
            b"tgAuthResult=" + url64(dump(dump(jwt).decode())).encode(),
            "oauth_envelope_type",
        ),
        (b'{"id_token":', "oauth_push_json"),
        (b"postMessage({event:'auth_result',result:variable})", "oauth_message_format"),
        (
            b"postMessage({event:'auth_result',result:'abc',other:'x'})",
            "oauth_message_fields",
        ),
        (
            b"postMessage({event:'auth_result',event:'auth_result'})",
            "oauth_message_format",
        ),
        (b"tgAuthResult=bad!!", "oauth_result_encoding"),
        (b"tgAuthResult=e30===", "oauth_result_encoding"),
        (
            b"tgAuthResult=" + url64(b'{"id_token":1,"id_token":2}').encode(),
            "oauth_envelope_json",
        ),
        (good + b"&" + good, "oauth_result_ambiguous"),
        (good + b"&" + push({"id_token": "other"}), "oauth_result_ambiguous"),
        (push({"error": "private", "id_token": jwt}), "oauth_result_error"),
        (push({"id": 100, "hash": "private"}), "oauth_token_missing"),
        (push({"id_token": jwt, "id": 101}), "oauth_result_format"),
        (push({"id_token": "not.jwt"}), "oauth_token_format"),
    ]:
        stopped(value, signed.keys, code)


class Flow(Provider):
    live: LiveIdentity

    def __init__(self, signed: Signed, mode: str) -> None:
        super().__init__()
        self.signed = signed
        self.mode = mode
        self.steps = ["waiting", "pending", "refresh", "consumed", "confirmed"]
        self.paths: list[str] = []
        self.display = AsyncMock()
        self.original = ""

    def restart(self) -> None:
        binding = self.live.binding if hasattr(self, "live") else ""
        super().restart()
        self.live = LiveIdentity(self.session.identity, self.wire, binding)

    def identify(self, html: bytes) -> tuple[int, str] | None:
        return self.live(html)

    def oauth(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "oauth.telegram.org" and req.url.scheme == "https"
        path = req.url.path
        self.paths.append(path)
        if path == "/.well-known/jwks.json":
            assert req.method == "GET"
            return httpx.Response(
                200,
                stream=httpx.ByteStream(gzip.compress(self.signed.keys)),
                headers={"Content-Encoding": "gzip"},
            )
        args = req.url.params
        assert args["client_id"] == CLIENT and args["response_type"] == "post_message"
        assert (
            args["origin"] == "https://fragment.com"
            and args["redirect_uri"] == args["return_to"] == "https://fragment.com/"
        )
        assert args["scope"] == "openid profile telegram:bot_access"
        if path == "/auth/auth":
            assert args["quick_auth"] == "new" and "cookie" not in req.headers
            return httpx.Response(
                200,
                content=b"setToken('first')",
                headers={"set-cookie": "only_oauth=demo; Secure; Path=/auth"},
            )
        assert req.headers["cookie"] == "only_oauth=demo"
        if path == "/auth/login":
            assert req.method == "POST" and not req.content
            assert args["qtoken"] == ("first" if len(self.steps) > 2 else "second")
            if self.mode.startswith("status:"):
                return httpx.Response(
                    200, json={"status": self.mode.partition(":")[2], "qtoken": "?"}
                )
            if self.mode == "bad":
                return httpx.Response(200, content=b"[]")
            if self.mode == "unauthorized":
                return httpx.Response(401)
            if self.mode == "limited":
                return httpx.Response(429, headers={"retry-after": "30"})
            return httpx.Response(
                200, json={"status": self.steps.pop(0), "qtoken": "second"}
            )
        assert path == "/auth/push" and req.method == "GET" and not self.steps
        claims = profile(int(time.time()))
        if self.mode == "wrong":
            claims["id"] = 101
        if self.mode in ("text_id", "wrong_page", "no_ack"):
            claims["id"] = str(self.owner)
        if self.mode in (
            "post_message",
            "wrong_origin",
            "text_id",
            "wrong_page",
            "no_ack",
        ):
            token = self.signed.jwt(claims)
            self.original = base64.b64encode(
                quote(
                    dump({"id_token": token, "user": claims}), safe="~()*!.'-_"
                ).encode()
            ).decode()
            origin = (
                "https://other.example"
                if self.mode == "wrong_origin"
                else "https://fragment.com"
            )
            return httpx.Response(200, content=post_message(token, origin))
        self.original = url64(dump({"id_token": self.signed.jwt(claims)}))
        return httpx.Response(200, content=b"#tgAuthResult=" + self.original.encode())

    async def telegram(self) -> str:
        result = await telegram(
            self.wire, self.owner, self.display, backend=httpx.MockTransport(self.oauth)
        )
        self.live.oauth_verified = True
        return result

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert "only_oauth" not in request.headers.get("cookie", "")
        if request.method == "POST" and b"method=logIn" in request.content:
            self.posts.append("logIn")
            assert request.url.host == "fragment.com" and self.original
            assert parse_qs(request.content.decode())["auth"] == [self.original]
            if self.mode == "pending":
                return httpx.Response(200, json={"pending": True})
            if self.mode == "denied":
                return httpx.Response(200, json={"need_login": True})
            if self.mode == "blocked":
                return httpx.Response(200, json={"challenge": True})
            if self.mode == "no_ack":
                return httpx.Response(
                    200,
                    json={"other": True},
                    headers={"set-cookie": "stel_token=test; Secure; Path=/"},
                )
            if self.mode == "cookie":
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(
                200,
                json={"ok": True},
                headers={"set-cookie": "stel_token=test; Secure; Path=/"},
            )
        if request.method == "GET" and "stel_token=test" in request.headers.get(
            "cookie", ""
        ):
            wallet: dict[str, object] = {
                "logged_in": True,
                "version": 2,
                "address": self.payer.address,
            }
            if not self.live.binding:
                wallet["user_id"] = "101" if self.mode == "wrong_page" else "100"
            return httpx.Response(200, content=b"Wallet.init(" + dump(wallet) + b");")
        return super().handle(request)


@pytest.mark.parametrize("mode", ["success", "post_message", "text_id"])
def test_full_login_restore_no_oauth_material(signed: Signed, mode: str) -> None:
    async def run() -> None:
        flow = Flow(signed, mode)
        await flow.login()
        assert flow.display.await_count == 2
        assert flow.paths == ["/auth/auth"] + ["/auth/login"] * 5 + [
            "/auth/push",
            "/.well-known/jwks.json",
        ]
        assert flow.posts == ["checkTonProofAuth", "logIn"]
        assert flow.connection.state == Readiness.READY
        assert flow.store.saved and flow.store.saved[0].keys() == COOKIE_KEYS
        assert flow.original not in repr(flow.store.saved)
        await flow.session.close()
        flow.restart()
        await flow.session.connect("restore")
        await flow.session.heartbeat()
        assert flow.connection.state == Readiness.READY
        assert flow.posts.count("logIn") == 1
        await flow.session.close()

    with patch("app.fragment_source.oauth.asyncio.sleep", new_callable=AsyncMock):
        asyncio.run(run())


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("bad", "oauth_status_format"),
        ("unauthorized", "oauth_unauthorized"),
        ("status:declined", "oauth_declined"),
        ("status:expired", "oauth_expired"),
        ("status:cancelled", "oauth_cancelled"),
        ("status:refresh", "oauth_refresh"),
        ("status:unknown", "oauth_status_unknown"),
        ("wrong", "oauth_account"),
        ("wrong_origin", "oauth_message_origin"),
        ("wrong_page", "fragment_page_account"),
        ("no_ack", "fragment_login_ack"),
        ("cookie", "fragment_login_cookie"),
        ("pending", "fragment_login_pending"),
        ("denied", "fragment_login_rejected"),
        ("limited", "limited"),
        ("blocked", "blocked"),
    ],
)
def test_stop_without_replay(signed: Signed, mode: str, code: str) -> None:
    async def run() -> None:
        flow = Flow(signed, mode)
        with pytest.raises(Unavailable) as exc:
            await flow.login()
        error = exc.value
        assert (error.code if isinstance(error, OAuthError) else error.reason) == code
        assert flow.store.saved is None and not flow.wire.cookies
        assert flow.posts.count("logIn") == int(
            mode in {"cookie", "pending", "denied", "blocked", "wrong_page", "no_ack"}
        )
        assert flow.connection.state != Readiness.READY
        if mode in {"limited", "blocked"}:
            assert await flow.store.paused()
        await flow.session.close()

    with patch("app.fragment_source.oauth.asyncio.sleep", new_callable=AsyncMock):
        asyncio.run(run())
