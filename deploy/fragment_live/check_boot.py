"""آزمون سبک راه‌اندازی با مسیر موقت، بدون Docker و بدون اعتبارنامه واقعی."""

import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from deploy.fragment_live import manage


class BootTests(unittest.TestCase):
    def test_fresh_or_empty_mount(self) -> None:
        for mode in (None, 0o700, 0o750, 0o755):
            with self.subTest(mode=mode), TemporaryDirectory() as folder:
                root = Path(folder) / "monitor"
                if mode is not None:
                    root.mkdir()
                    root.chmod(mode)
                with patch.object(manage, "RUN", Path(folder)):
                    manage.materialize("monitor", os.geteuid(), {"sample": b"test"})
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                sample = root / "sample"
                self.assertEqual(stat.S_IMODE(sample.stat().st_mode), 0o400)
                self.assertEqual(sample.read_bytes(), b"test")
                with self.assertRaises(PermissionError):
                    manage.prepare_directory(root)
                self.assertEqual(sample.read_bytes(), b"test")

    def test_reject_wrong_owner_or_unsafe_mode(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("geteuid", "getegid"):
                with (
                    patch.object(os, name, return_value=-1),
                    self.assertRaises(PermissionError),
                ):
                    manage.prepare_directory(root)
            for mode in (0o777, 0o770, 0o707, 0o1755):
                root.chmod(mode)
                with self.assertRaises(PermissionError):
                    manage.prepare_directory(root)
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), mode)

    def test_reject_symlink_and_file(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "target"
            target.mkdir()
            target.chmod(0o755)
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            other = root / "file"
            other.touch()
            for path in (other, link):
                with self.assertRaises(OSError):
                    manage.prepare_directory(path)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
            self.assertEqual(list(target.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
