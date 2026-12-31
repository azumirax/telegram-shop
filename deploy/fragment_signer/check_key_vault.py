"""آزمون مستقل خزانه روی لینوکس مجزای بدون شبکه، فقط با داده تصادفی همان اجرا."""

import errno
import io
import os
import pty
import secrets
import select
import signal
import stat
import sys
import termios
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nacl.exceptions import CryptoError
from ton_core import NetworkGlobalID, ton_mnemonic_new
from tonutils.contracts.wallet import WalletV5R1

from . import Stop, _Offline
from . import key_vault as vault


class _PublicNetwork:
    network = NetworkGlobalID.MAINNET


class KeyVaultTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "signer"
        self.creds = Path(folder.name) / "credentials"
        self.state.mkdir(0o700)
        self.creds.mkdir(0o700)
        self.words = ton_mnemonic_new()
        wallet, _, key, _ = WalletV5R1.from_mnemonic(_PublicNetwork(), self.words)
        self.seed = key.as_bytes
        self.address = wallet.address.to_str(is_user_friendly=False).encode()
        self.blob = self.state / "purchase.v1"
        self.credential("purchase.key", secrets.token_bytes(32))
        self.credential("purchase.address", self.address)

    def credential(self, name: str, data: bytes) -> None:
        file = self.creds / name
        file.unlink(missing_ok=True)
        file.write_bytes(data)
        file.chmod(0o400)

    def action(self, name: str) -> None:
        vault._run(name, self.state, self.creds)

    def enroll(self) -> None:
        with patch.object(vault, "_prompt", return_value=self.words):
            self.action("enroll")

    def test_reopen_and_revoke(self) -> None:
        self.enroll()
        self.assertEqual(stat.S_IMODE(self.blob.stat().st_mode), 0o400)
        blob = self.blob.read_bytes()
        self.assertTrue(
            self.seed not in blob and " ".join(self.words).encode() not in blob
        )
        self.action("check")
        with patch.object(vault, "_prompt") as prompt, self.assertRaises(Stop):
            self.action("enroll")
        prompt.assert_not_called()
        self.assertTrue(self.blob.read_bytes() == blob)
        self.action("revoke")
        self.action("revoke")
        for action in ("check", "enroll"):
            with self.assertRaises(Stop):
                self.action(action)

    def test_wrong_account_network_and_invalid_words_never_written(self) -> None:
        test, *_ = WalletV5R1.from_mnemonic(_Offline(), self.words)
        for wrong in (
            test.address.to_str(is_user_friendly=False).encode(),
            b"0:" + b"bf" * 32,
        ):
            self.credential("purchase.address", wrong)
            with self.assertRaises(Stop):
                self.enroll()
        self.credential("purchase.address", self.address)
        self.words = ["invalid_word"] * 24
        with self.assertRaises(Stop):
            self.enroll()
        self.assertEqual(os.listdir(self.state), [])

    def test_changed_ciphertext_wrong_key_or_address(self) -> None:
        self.enroll()
        blob = self.blob.read_bytes()
        self.blob.unlink()
        self.blob.write_bytes(bytes([blob[0] ^ 1]) + blob[1:])
        self.blob.chmod(0o400)
        with self.assertRaises(CryptoError):
            self.action("check")
        self.blob.unlink()
        self.blob.write_bytes(blob)
        self.blob.chmod(0o400)
        self.credential("purchase.address", b"0:" + b"aa" * 32)
        with self.assertRaises(CryptoError):
            self.action("check")
        self.credential("purchase.address", self.address)
        self.credential("purchase.key", secrets.token_bytes(32))
        with self.assertRaises(CryptoError):
            self.action("check")

    def test_private_files_and_single_writer(self) -> None:
        with vault._open_dir(self.state), self.assertRaises(BlockingIOError):
            self.enroll()
        self.state.chmod(0o755)
        with self.assertRaises(Stop):
            self.enroll()
        self.state.chmod(0o700)
        key = self.creds / "purchase.key"
        key.chmod(0o440)
        with self.assertRaises(Stop):
            self.enroll()
        key.chmod(0o400)
        self.enroll()
        copy = self.creds / "copy"
        copy.hardlink_to(self.blob)
        with self.assertRaises(Stop):
            self.action("check")
        self.blob.unlink()
        self.blob.symlink_to(copy)
        with self.assertRaises(OSError):
            self.action("check")

    def test_interrupted_commit_never_overwrites(self) -> None:
        with (
            patch.object(os, "link", side_effect=OSError),
            self.assertRaises(vault._EnrollmentStop) as rejected,
        ):
            self.enroll()
        self.assertEqual(rejected.exception.reason.value, "storage")
        self.assertFalse(self.blob.exists())
        for action in ("check", "enroll"):
            with self.assertRaises(Stop):
                self.action(action)

    def test_systemd_acl_cannot_grant_group_access(self) -> None:
        info = os.stat_result((stat.S_IFREG | 0o440, 0, 0, 1, 0, 0, 32, 0, 0, 0))
        raw = bytes.fromhex(
            "02000000 01000400ffffffff 02000400e8030000 "
            "04000000ffffffff 10000400ffffffff 20000000ffffffff"
        )
        with (
            patch.object(os, "geteuid", return_value=1000),
            patch.object(os, "getxattr", return_value=raw) as attr,
        ):
            self.assertTrue(vault._service_acl(0, info, directory=False))
            for changed in (16, 22, 38):
                data = bytearray(raw)
                data[changed] ^= 4
                attr.return_value = bytes(data)
                self.assertFalse(vault._service_acl(0, info, directory=False))

    def test_rejected_input_never_echoes_error(self) -> None:
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["vault", "enroll"]),
            patch.object(vault, "_private_console"),
            patch.object(vault, "_STATE", self.state),
            patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.creds)),
            patch.object(vault, "_prompt", side_effect=ValueError("private-data")),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            self.assertEqual(vault.main(), 1)
        self.assertEqual(output.getvalue(), "vault_rejected terminal\n")
        with (
            patch.object(os, "geteuid", return_value=1000),
            patch.object(os, "isatty", return_value=False),
            self.assertRaises(Stop),
        ):
            vault._private_console()

    def test_private_enrollment_reasons_and_retry(self) -> None:
        other = b"0:" + b"bf" * 32
        for reason, words in (
            ("word_count", self.words[:-1]),
            ("input_format", ["invalid_word", *self.words[1:]]),
            ("ton_phrase", self.words),
            ("wallet_mismatch", self.words),
        ):
            self.credential(
                "purchase.address",
                other if reason == "wallet_mismatch" else self.address,
            )
            output = io.StringIO()
            with (
                self.subTest(reason=reason),
                patch.object(sys, "argv", ["vault", "enroll"]),
                patch.object(vault, "_private_console"),
                patch.object(vault, "_STATE", self.state),
                patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.creds)),
                patch.object(vault, "_prompt", return_value=words),
                patch.object(
                    vault, "ton_mnemonic_is_valid", return_value=reason != "ton_phrase"
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                self.assertEqual(vault.main(), 1)
                self.assertEqual(output.getvalue(), f"vault_rejected {reason}\n")
                self.assertEqual(os.listdir(self.state), [])
        self.credential("purchase.address", self.address)
        self.enroll()
        self.action("check")

    def test_file_formats_keep_word_order(self) -> None:
        for value in [
            " ".join(self.words),
            "\ufeff"
            + "\r\n".join(f"{i:02}. {w.upper()}" for i, w in enumerate(self.words, 1)),
            "، ".join(self.words),
            "\t".join(f"{i}){w}" for i, w in enumerate(self.words, 1)).translate(
                str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
            ),
            "\n".join(f"{i} {w}" for i, w in enumerate(self.words, 1)),
        ]:
            self.assertTrue(vault._file_words(value.encode()) == self.words)
        path = self.creds / "purchase.words"
        for invalid in [
            b"2. alpha 1. beta",
            b"1)alpha 1)beta",
            b"alpha 2 beta",
            b"1 alpha beta",
            b"alpha!beta",
            b"\x00",
            b"\xff",
            b"a" * 4097,
        ]:
            with self.assertRaises(Stop):
                vault._file_words(invalid)
        self.credential(path.name, " ".join(self.words[:-1]).encode())
        with self.assertRaises(Stop):
            self.action("enroll-file")
        self.assertFalse(self.blob.exists())
        self.credential(path.name, value.encode())
        self.action("enroll-file")
        self.action("check")
        with self.assertRaises(Stop):
            self.action("enroll-file")

    def test_verification_failure_never_invites_overwrite(self) -> None:
        with (
            patch.object(
                vault,
                "_read",
                side_effect=[secrets.token_bytes(32), self.address, b"bad"],
            ),
            self.assertRaises(vault._EnrollmentStop) as rejected,
        ):
            self.enroll()
        self.assertEqual(rejected.exception.reason.value, "verify_saved")
        self.assertTrue(self.blob.is_file())
        with self.assertRaises(Stop):
            self.enroll()

    def test_hidden_tty_and_restore(self) -> None:
        token = secrets.token_hex(24)
        pid, master = pty.fork()
        if pid == 0:
            try:
                signal.alarm(5)
                before = termios.tcgetattr(0)
                correct = vault._prompt() == [token]
                restored = termios.tcgetattr(0) == before
                os._exit(0 if correct and restored else 1)
            finally:
                os._exit(2)
        try:
            ready = bool(select.select([master], [], [], 5)[0])
            if ready:
                os.read(master, 1024)
                hidden = not termios.tcgetattr(master)[3] & termios.ECHO
                os.write(master, (token + "\n").encode())
            _, status = os.waitpid(pid, 0)
            self.assertTrue(ready and hidden and status == 0)
            try:
                leftover = os.read(master, 1024)
            except OSError as exc:
                self.assertEqual(exc.errno, errno.EIO)
            else:
                self.assertTrue(token.encode() not in leftover)
        finally:
            os.close(master)
