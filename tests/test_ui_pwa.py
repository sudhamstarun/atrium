"""Tests for Atrium Phase 3 installable Control-Plane PWA routes & hygiene."""

from __future__ import annotations

import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "atrium" / "static"


async def test_pwa_routes_manifest_sw_and_static_assets(make_client) -> None:
    client, _app = await make_client()

    # / redirects to /ui
    root = await client.get("/", follow_redirects=False)
    assert root.status_code in {302, 307}
    assert root.headers["location"] == "/ui"

    # /ui serves Control-Plane shell HTML
    ui_resp = await client.get("/ui")
    assert ui_resp.status_code == 200
    assert "text/html" in ui_resp.headers["content-type"]
    assert "/static/app.css" in ui_resp.text
    assert "/static/app.js" in ui_resp.text
    assert "/manifest.json" in ui_resp.text
    assert 'id="themeColorMeta"' in ui_resp.text

    # /manifest.json is valid standalone manifest with SVG + 192/512 PNG icons
    mf_resp = await client.get("/manifest.json")
    assert mf_resp.status_code == 200
    assert "application/manifest+json" in mf_resp.headers["content-type"]
    manifest = mf_resp.json()
    assert manifest["name"] == "Atrium"
    assert manifest["short_name"] == "Atrium"
    assert manifest["start_url"] == "/ui"
    assert manifest["display"] == "standalone"
    assert manifest["background_color"] == "#1e1e2e"
    assert manifest["theme_color"] == "#181825"
    icon_sizes = {icon.get("sizes") for icon in manifest["icons"]}
    assert "192x192" in icon_sizes
    assert "512x512" in icon_sizes
    assert "any" in icon_sizes

    # /sw.js has Service-Worker-Allowed: / and strictly bypasses /v1/, /mcp, /health
    sw_resp = await client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert "javascript" in sw_resp.headers["content-type"]
    assert sw_resp.headers.get("service-worker-allowed") == "/"
    assert "no-cache" in sw_resp.headers.get("cache-control", "")
    sw_text = sw_resp.text
    assert '"/v1/"' in sw_text
    assert '"/mcp"' in sw_text
    assert '"/health"' in sw_text
    assert "no-store" in sw_text

    # Static shell assets all served with 200
    for asset in (
        "/static/app.css",
        "/static/app.js",
        "/static/api.js",
        "/static/markdown.js",
        "/static/icon.svg",
        "/static/icon-192.png",
        "/static/icon-512.png",
    ):
        resp = await client.get(asset)
        assert resp.status_code == 200, f"{asset} returned {resp.status_code}"
        if asset.endswith(".png"):
            assert resp.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_pwa_static_hygiene_zero_cdn_catppuccin_and_no_innerhtml() -> None:
    """Assert zero external CDN URLs, official Mocha/Latte tokens, and zero innerHTML usage."""
    url_re = re.compile(r"https?://[^\s\"'>)]+")
    text_exts = {".html", ".css", ".js", ".json", ".svg"}

    external_urls: list[str] = []
    inner_html_hits: list[str] = []
    for path in STATIC_DIR.rglob("*"):
        if not path.is_file() or path.suffix not in text_exts:
            continue
        content = path.read_text(encoding="utf-8")
        for match in url_re.findall(content):
            # Ignore mandatory SVG XML namespace URI
            if match == "http://www.w3.org/2000/svg":
                continue
            external_urls.append(f"{path.name}: {match}")
        if path.suffix in {".html", ".js"} and "innerHTML" in content:
            inner_html_hits.append(path.name)

    assert external_urls == [], f"Unexpected external URLs: {external_urls}"
    assert inner_html_hits == [], f"Forbidden innerHTML usage in: {inner_html_hits}"

    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    # Official Catppuccin Mocha & Latte base/semantic colors present
    for token in ("#1e1e2e", "#181825", "#eff1f5", "#e6e9ef", "#fab387", "#fe640b", "#f38ba8", "#d20f39"):
        assert token in css, f"Missing Catppuccin token {token} in app.css"
    assert '[data-theme="mocha"]' in css
    assert '[data-theme="latte"]' in css
    assert "prefers-color-scheme: light" in css

    # Phase 6 Ops-Only Mail Console UI elements
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "ui.html").read_text(encoding="utf-8")
    for bucket_label in ("Needs Attention", "Security / OTP", "Finance", "Deliveries", "Jobs", "Reading", "Noise"):
        assert bucket_label in js, f"Missing bucket label {bucket_label!r} in app.js"
    assert "Mail Ops" in html
    assert "Run Autopilot Now" in html
    assert "Connected Accounts" in html
    assert "Sorting Rules" in html
    assert "Personal Reply Style Guide" in html
    assert "Recent Autopilot Log" in html
    assert "mailbox_move" in html
    assert "noopener noreferrer" in js
