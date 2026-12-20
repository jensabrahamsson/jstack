#!/usr/bin/env python3
"""Capture the Cockpit screenshots used on the site from the fictional demo.

Reads public/cockpit-demo/index.html (fictional data only) and writes, at
1280 and 2560 px wide, as AVIF and WebP:

  public/media/cockpit-hero-*     the whole Overview page (16:10), for the hero
  public/media/cockpit-<view>-*   each view's content below Cockpit's own
                                  navigation (16:9), for the carousel, whose
                                  tab bar stands in for that navigation
  public/media/og.png             the 1200x630 Open Graph image (scripts/og.html)
  public/apple-touch-icon.png     180x180, from public/favicon.svg

Needs: Python Playwright with a Chromium build, plus `cwebp` and `avifenc`
on PATH, and the macOS-only `sips` tool (built into macOS) for the 1x resize.
Set CHROMIUM=/path/to/binary to use a specific browser build.

    python3 scripts/capture-media.py
"""
import asyncio
import os
import subprocess
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright

SITE = Path(__file__).resolve().parent.parent
DEMO = SITE / "public" / "cockpit-demo" / "index.html"
OUT = SITE / "public" / "media"
VIEWS = ["Overview", "Tasks", "Agents", "Quality", "Resources", "Evidence"]
W, H = 1280, 920
HERO = {"x": 0, "y": 0, "width": W, "height": 800}
BODY = {"x": 0, "y": 199, "width": W, "height": 720}
# Screenshot-only tweaks: hide the empty toast and freeze motion.
CSS = ".toast:not(.show){visibility:hidden}*{animation:none!important;transition:none!important}"


def encode(png: Path, stem: str) -> None:
    for width in (2560, 1280):
        base = OUT / f"{stem}-{width}"
        subprocess.run(["cwebp", "-quiet", "-q", "82", "-resize", str(width), "0", str(png), "-o", f"{base}.webp"], check=True)
        small = png if width == 2560 else png.with_name(png.stem + "-1x.png")
        if width != 2560:
            subprocess.run(["sips", "-Z", str(width), str(png), "--out", str(small)], check=True, capture_output=True)
        subprocess.run(["avifenc", "-q", "62", "-s", "4", str(small), f"{base}.avif"], check=True, capture_output=True)


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    launch = {"executable_path": os.environ["CHROMIUM"]} if os.environ.get("CHROMIUM") else {}
    with tempfile.TemporaryDirectory() as tmp:
        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch)
            page = await browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=2, reduced_motion="reduce")
            await page.goto(DEMO.as_uri())
            await page.add_style_tag(content=CSS)
            for view in VIEWS:
                await page.get_by_role("button", name=view, exact=True).first.click()
                await page.add_style_tag(content=CSS)
                await page.mouse.move(0, 0)
                await page.wait_for_timeout(300)
                png = Path(tmp) / f"{view.lower()}.png"
                await page.screenshot(path=str(png), clip=BODY)
                encode(png, f"cockpit-{view.lower()}")
                if view == "Overview":
                    hero = Path(tmp) / "hero.png"
                    await page.screenshot(path=str(hero), clip=HERO)
                    encode(hero, "cockpit-hero")
                print("captured", view)
            # Open Graph image and touch icon, from scripts/og.html and public/favicon.svg.
            og = await browser.new_page(viewport={"width": 1200, "height": 630}, device_scale_factor=1)
            await og.goto((SITE / "scripts" / "og.html").as_uri())
            await og.evaluate("document.fonts.ready")
            await og.screenshot(path=str(OUT / "og.png"))
            icon = await browser.new_page(viewport={"width": 180, "height": 180}, device_scale_factor=1)
            svg = (SITE / "public" / "favicon.svg").read_text().replace('rx="14"', 'rx="0"')
            await icon.set_content(f"<style>body{{margin:0}}svg{{display:block;width:180px;height:180px}}</style>{svg}")
            await icon.screenshot(path=str(SITE / "public" / "apple-touch-icon.png"))
            print("rendered og.png and apple-touch-icon.png")
            await browser.close()


asyncio.run(main())
