"""ساخت بستهٔ انتشار از فهرست صریح، بدون داده و تنظیمات محیطی."""

import hashlib
import json
import sys
import tarfile
from pathlib import Path

site = Path(__file__).resolve().parents[1]
dist = site / "frontend/dist-live"
release = Path(sys.argv[1])
brand = Path(sys.argv[2])
files = {
    f: site / "deploy" / f
    for f in ("Dockerfile", "compose.yaml", "site.caddy", "redirect.caddy")
}
files.update({f: site / "backend" / f for f in ("uv.lock", "pyproject.toml")})
modules = (
    "__init__",
    "archive",
    "auth",
    "controls",
    "errors",
    "live",
    "management",
    "market",
    "orders",
    "pricing",
    "public",
    "quotes",
    "runtime",
    "storage",
)
for module in modules:
    key = f"starino/{module}.py"
    files[key] = site / "backend" / key
files["dist/index.html"] = dist / "index.html"
files["dist/pages.json"] = dist / "pages.json"
files["dist/share.png"] = brand / "share.png"
verification = site / "deploy/56689577.txt"
if verification.stat().st_size != 0:
    raise SystemExit("فایل احراز مالکیت اینماد باید خالی باشد.")
files["dist/" + verification.name] = verification
files["dist/console.html"] = site / "console/index.html"
files["dist/font.woff2"] = (
    site
    / "frontend/node_modules/@fontsource-variable/vazirmatn/files/vazirmatn-arabic-wght-normal.woff2"
)
files["dist/OFL.txt"] = (
    site / "frontend/node_modules/@fontsource-variable/vazirmatn/LICENSE"
)
html = files["dist/index.html"].read_text()
if (
    "starino.demo" in html
    or "فعلاً سامانه احراز هویت شماره تلفن فعال نیست." not in html
    or len(json.loads(files["dist/pages.json"].read_text())) != 14
):
    raise SystemExit("ساخت نامعتبر است.")
with tarfile.open(release, "x:gz") as archive:
    for dest, source in files.items():
        if not source.is_file() or source.is_symlink():
            raise SystemExit("پروندهٔ ساخت معتبر نیست.")
        info = archive.gettarinfo(str(source), dest)
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mode = 0o644
        with source.open("rb") as stream:
            archive.addfile(info, stream)
print(release.stat().st_size, hashlib.sha256(release.read_bytes()).hexdigest())
