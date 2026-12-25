"""رندر صفحات مستقل با جداسازی حالت عمومی و بازبینی خصوصی."""

import json
import re
from html import escape
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Response
from fastapi.responses import HTMLResponse, PlainTextResponse

from .errors import Problem
from .management import DEFAULTS, Display, content, display
from .storage import transaction

BASE = "https://starino.top/"
ROUTES = {
    "",
    "services",
    "prices",
    "stars",
    "premium",
    "about",
    "contact",
    "faq",
    "guide",
    "delivery",
    "refunds",
    "terms",
    "privacy",
}


def render(
    template: str,
    slug: str,
    page: dict[str, Any],
    *,
    live: bool = False,
    settings: Display = DEFAULTS,
) -> str:
    brand = settings.brand
    title = page["title"] + " | " + brand
    intro = page["intro"]
    url = BASE + slug
    data = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": title,
        "description": intro,
        "url": url,
        "inLanguage": "fa-IR",
        "isPartOf": {"@type": "WebSite", "name": brand, "url": BASE},
    }
    schema = json.dumps(data, ensure_ascii=False).replace("<", r"\u003c")
    # Keep copy editable as text, even in the document head and with JS disabled.
    head = f"""<meta name="starino-private" content="local">
<title>{escape(title)}</title>
<meta name="description" content="{escape(intro)}">
<link rel="canonical" href="{url}">
<meta property="og:url" content="{url}">
<meta property="og:type" content="website">
<meta property="og:locale" content="fa_IR">
<meta property="og:title" content="{escape(title)}">
<meta property="og:description" content="{escape(intro)}">
<script type="application/ld+json">{schema}</script>"""
    links = "".join(
        f'<a href="/{route}">{label}</a> '
        for route, label in (
            ("", "خانه"),
            ("services", "خدمات"),
            ("stars", "استارز"),
            ("premium", "پرمیوم"),
            ("guide", "راهنمای خرید"),
            ("contact", "تماس"),
        )
    )
    if live and slug == "contact":
        links += (
            f'<a href="https://t.me/{settings.support}">پشتیبانی تلگرام</a> '
            f'<a href="https://t.me/{settings.channel}">کانال رسمی</a>'
        )
    article = "".join(
        f"<h2>{escape(h)}</h2><p>{escape(p)}</p>" for h, p in page.get("sections", [])
    )
    notice = (
        "فعلاً ثبت سفارش و پرداخت فعال نیست."
        if live
        else "پیش‌نمایش خصوصی است. سفارش و پرداخت واقعی غیرفعال است."
    )
    fallback = f"""<noscript><main class="wrap"><nav>{links}</nav><h1>{escape(title)}</h1>
    <p>{escape(intro)}</p><p>{notice}</p>
    {article}</main></noscript>"""
    doc = re.sub(
        r'<title>[^<]*</title>|<meta name="description" [^>]+>', "", template, count=2
    )
    doc = re.sub(r"<noscript>.*?</noscript>", lambda _: fallback, doc, count=1)
    if live:
        head = head.replace(
            '<meta name="starino-private" content="local">',
            '<meta property="og:image" content="https://starino.top/share.png">',
        )
        if slug == "":
            doc = doc.replace(
                "<head>", '<head>\n<meta name="enamad" content="56689577" />\n', 1
            )
        if slug == "login":
            head += '<meta name="robots" content="noindex,nofollow">'
        return doc.replace('<meta charset="UTF-8">', '<meta charset="UTF-8">' + head, 1)
    return doc.replace(
        '<meta charset="UTF-8">', '<meta charset="UTF-8">' + head, 1
    ).replace("default-src 'none';", "default-src 'none'; connect-src 'self';", 1)


def router(path: Path, html: Path, *, live: bool = False) -> APIRouter:
    api = APIRouter()
    pages = json.loads(html.with_name("pages.json").read_text())
    allowed = ROUTES | {"login"} if live else ROUTES
    if set(pages) != allowed:
        raise RuntimeError("مسیرهای عمومی را با خروجی ساخت تطبیق دهید.")
    template = html.read_text()

    @api.get("/robots.txt")
    def robots() -> PlainTextResponse:
        if live:
            return PlainTextResponse(
                "User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: "
                + BASE
                + "sitemap.xml\n"
            )
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @api.get("/sitemap.xml")
    def sitemap() -> Response:
        urls = "".join(f"<url><loc>{BASE}{slug}</loc></url>" for slug in sorted(ROUTES))
        return Response(
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + urls
            + "</urlset>",
            media_type="application/xml",
        )

    @api.get("/")
    def home() -> HTMLResponse:
        return direct("")

    if live:
        api.add_api_route("/", home, methods=["HEAD"], include_in_schema=False)

    @api.get("/{slug}")
    def direct(slug: str) -> HTMLResponse:
        if slug not in allowed:
            raise Problem(404, "page", "صفحه پیدا نشد.")
        with transaction(path, write=False) as db:
            page = content(db).get(slug, {}).get("article", pages[slug])
            settings = DEFAULTS
            if live:
                _, settings = display(db)
                if settings.maintenance:
                    return HTMLResponse(
                        '<!doctype html><html dir="rtl" lang="fa"><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width, initial-scale=1">'
                        "<title>تعمیرات فروشگاه</title><main><h1>فروشگاه در حال به‌روزرسانی است</h1>"
                        "<p>لطفاً کمی بعد دوباره سر بزنید.</p>"
                        f'<a href="https://t.me/{settings.support}">پشتیبانی تلگرام</a></main></html>',
                        status_code=503,
                        headers={"Retry-After": "300", "X-Robots-Tag": "noindex"},
                    )
                if not slug:
                    page = {**page, "intro": settings.hero}
        return HTMLResponse(render(template, slug, page, live=live, settings=settings))

    return api
