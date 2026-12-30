"""Render the actual terminal screens with in-memory sample values only.

From the repository root run python -m scripts.preview_operations.
"""

import re
from html import escape
from pathlib import Path

from deploy.operations.display import PROMPT, Screen, Snapshot

OUTPUT = Path(__file__).resolve().parents[1] / "docs/operations-preview.html"


def _ansi(match: re.Match[str]) -> str:
    """Translate the console's bold and indexed xterm colors to inline CSS."""
    codes, body = match.groups()
    style = "font-weight:bold;" if codes.split(";")[0] == "1" else ""
    if "38;5;" in codes:
        index = int(codes.split(";")[-1])
        if 16 <= index < 232:
            palette = (0, 95, 135, 175, 215, 255)
            rgb = [palette[(index - 16) // scale % 6] for scale in (36, 6, 1)]
        elif 232 <= index < 256:
            rgb = [8 + (index - 232) * 10] * 3
        else:
            raise ValueError
        style += f"color:#{bytes(rgb).hex()}"
    return f'<span style="{style}">{escape(body)}</span>'


def _panel(title: str, columns: int, terminal: str, theme: str) -> str:
    styled = re.sub(r"\x1b\[([0-9;]+)m(.*?)\x1b\[0m", _ansi, terminal, flags=re.DOTALL)
    if "\x1b" in styled:
        raise ValueError
    return f"""<section class="{theme} cols{columns}">
<h2>{title}<span>{columns} columns</span></h2>
<pre>{styled}
{escape(PROMPT)}<i></i></pre></section>"""


def render() -> str:
    wide = Screen(79, True)
    small = Screen(39, True)
    data = Snapshot("running", "test", 3, 0)
    panels = [
        _panel("Server menu", 80, wide.home(True, data), "dark"),
        _panel("Mobile SSH", 40, small.home(True, data), "dark"),
        _panel("Bot controls", 80, wide.services(data), "light"),
        _panel("Read-only access", 40, small.home(False, Snapshot()), "light"),
    ]
    return (
        """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Starino server menu - Offline preview</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#eff2f6;color:#172436;font:16px system-ui,sans-serif}
main{max-width:1280px;margin:auto;padding:42px 34px;display:grid;grid-template-columns:1.88fr 1fr;gap:22px}
header{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:12px 28px;align-items:center;justify-content:space-between}
h1{margin:0;font-weight:650;font-size:30px;letter-spacing:-1px}
p{font-size:15px;color:#415367;margin:6px 0 0}
b{font:700 12px monospace;color:#245854;background:#d8efe9;padding:9px 14px;border-radius:7px;letter-spacing:1px}
section{font-size:clamp(11px,1.19vw,15px);min-width:0;border-radius:12px;box-shadow:0 4px 14px #1724360b;overflow:hidden}
.dark{background:#0c1420;color:#f4f7ff}
.light{background:#fff;color:#152337}
h2{display:flex;justify-content:space-between;align-items:center;font-size:15px;font-weight:600;margin:0;
padding:14px 20px;border-bottom:1px solid #90a3b33f}
h2 span{font:12px monospace;opacity:.8}
pre{margin:0;padding:1.25em;font:1em/1.52 'DejaVu Sans Mono',monospace;overflow-x:auto}
i{display:inline-block;width:0.58em;height:1em;background:currentColor;vertical-align:-0.14em}
@media(max-width:960px){
main{grid-template-columns:1fr;padding:22px 12px;gap:18px}
section{font-size:clamp(10px,1.78vw,15px)}
.cols40{font-size:clamp(11px,3.42vw,15px)}
}
</style></head><body><main>
<header><div><h1>Starino server menu</h1>
<p>Sample data from the terminal renderer. No server is connected.</p></div>
<b>OFFLINE PREVIEW</b></header>
"""
        + "\n".join(panels)
        + "\n</main></body></html>\n"
    )


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
