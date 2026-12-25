"""چرخهٔ محلی W19، فقط روی نسخه‌های موقت همین فروشگاه و دادهٔ ساختگی."""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, build_opener

SITE = Path(__file__).resolve().parents[1]


class Lab:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.releases: list[Path] = []
        self.proc: subprocess.Popen[str] | None = None
        self.runtime: Path | None = None
        self.log = root / "events.log"
        self.active = -1
        self.index = 0
        self.restore_args: list[str] = []
        (root / "keys").mkdir(mode=0o700)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def install(self) -> None:
        self.index += 1
        release = self.root / ("release-" + str(self.index))
        backend = release / "backend"
        backend.mkdir(parents=True)
        for file in ("pyproject.toml", "uv.lock"):
            shutil.copyfile(SITE / "backend" / file, backend / file)
        shutil.copytree(
            SITE / "backend/starino",
            backend / "starino",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        dist = release / "frontend/dist"
        dist.mkdir(parents=True)
        for file in ("index.html", "pages.json"):
            shutil.copyfile(SITE / "frontend/dist" / file, dist / file)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(
                ("UV_PROJECT", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME")
            )
        }
        env["UV_PROJECT_ENVIRONMENT"] = str(backend / ".venv")
        subprocess.run(
            ["uv", "sync", "--frozen", "--no-dev", "--python", sys.executable],
            check=True,
            cwd=backend,
            env=env,
        )
        self.releases.append(release)
        self.active = len(self.releases) - 1
        print("نصب شد", release)

    def running(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def status(self) -> bool:
        if not self.running():
            return False
        client = build_opener(ProxyHandler({}))
        try:
            with client.open(self.url + "/health", timeout=1) as response:
                return bool(json.load(response).get("demo"))
        except OSError:
            return False

    def start(self) -> None:
        if self.running() or self.active < 0:
            raise RuntimeError("وضعیت نصب یا اجرای قبلی را بررسی کنید.")
        work = self.releases[self.active] / "backend"
        with self.log.open("a") as log:
            self.proc = subprocess.Popen(
                [
                    str(work / ".venv/bin/python"),
                    "-m",
                    "starino.demo",
                    "--port",
                    str(self.port),
                    *self.restore_args,
                ],
                cwd=work,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                env={
                    "PATH": os.environ["PATH"],
                    "TMPDIR": str(self.root),
                    "PYTHONUTF8": "1",
                },
            )
        assert self.proc.stdout
        line = self.proc.stdout.readline().strip()
        if not line:
            raise RuntimeError("شروع ناموفق بود. گزارش را بررسی کنید.")
        runtime = Path(line.split("خصوصی ", 1)[-1])
        if (
            runtime.parent != self.root
            or not runtime.name.startswith("starino-demo-")
            or runtime.is_symlink()
        ):
            raise RuntimeError("مسیر اجرا معتبر نیست.")
        self.runtime = runtime
        for _ in range(80):
            if self.status() and self.running():
                print("سالم", self.url)
                return
            time.sleep(0.1)
        raise RuntimeError("بررسی سلامت ناموفق بود.")

    def backup(self) -> None:
        if not self.runtime or not self.status():
            raise RuntimeError("ابتدا نمونه را اجرا کنید.")
        tag = str(time.time_ns())
        dest = self.root / (tag + ".backup")
        recovery = self.root / "keys" / tag
        work = self.releases[self.active] / "backend"
        subprocess.run(
            [
                str(work / ".venv/bin/python"),
                "-m",
                "starino.archive",
                str(self.runtime),
                str(dest),
                str(recovery),
            ],
            cwd=work,
            check=True,
        )
        self.restore_args = ["--restore", str(dest), str(recovery)]

    def stop(self) -> None:
        if self.proc:
            if self.running():
                self.proc.terminate()
            self.proc.wait(timeout=15)
            if self.proc.stdout:
                self.proc.stdout.close()
            self.proc = None
            self.runtime = None

    def command(self, name: str) -> None:
        if name == "status":
            print("فعال" if self.status() else "متوقف")
        elif name == "logs":
            print(self.log.read_text()[-2000:] if self.log.exists() else "")
        elif name == "install" and self.active < 0:
            self.install()
        elif name == "start":
            self.start()
        elif name == "backup":
            self.backup()
        elif name == "restore" and self.restore_args:
            self.stop()
            self.start()
        elif name == "stop":
            self.stop()
        elif name in {"update", "restart", "rollback"} and self.running():
            if name == "rollback" and self.active < 1:
                raise RuntimeError("نسخهٔ پیشین موجود نیست.")
            self.backup()
            self.stop()
            if name == "update":
                self.install()
            if name == "rollback":
                self.active -= 1
            self.start()
        elif name in {"remove", "remove-demo"}:
            print(
                "دامنهٔ حذف",
                self.releases,
                "برای نگهداری داده ابتدا backup را اجرا کنید. پشتیبان تا پایان تمرین باقی می‌ماند.",
            )
            if name == "remove-demo":
                self.stop()
                for path in self.releases:
                    if (
                        path.parent != self.root
                        or path.is_symlink()
                        or not path.name.startswith("release-")
                    ):
                        raise RuntimeError("مالکیت مسیر نامشخص است.")
                    shutil.rmtree(path)
                self.releases.clear()
                self.active = -1
        else:
            raise ValueError("فرمان در وضعیت فعلی معتبر نیست.")


def main() -> None:
    with TemporaryDirectory(prefix="starino-lab-") as directory:
        lab = Lab(Path(directory).resolve())
        print("فقط دادهٔ ساختگی. با خروج تمام تمرین از جمله پشتیبان موقت پایان می‌یابد.")
        print(
            "install start status logs backup stop restore restart update rollback remove remove-demo exit"
        )
        try:
            for line in sys.stdin:
                command = line.strip()
                if command == "exit":
                    break
                lab.command(command)
        finally:
            lab.stop()


if __name__ == "__main__":
    main()
