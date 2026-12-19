#!/usr/bin/env python3
"""Record the hero video: Cockpit cycling through its views (fictional demo data).

Reads public/cockpit-demo/index.html, drives it with Playwright (dark scheme,
1280x800, the same crop as the hero still, no browser chrome, live motion on)
and encodes with ffmpeg:

  public/media/cockpit-hero.webm   VP9
  public/media/cockpit-hero.mp4    H.264, yuv420p, +faststart

No audio. The end is cross-faded into the start so the loop is seamless.
Needs Python Playwright with a Chromium build and ffmpeg on PATH. Set
CHROMIUM=/path/to/binary to use a specific browser build.

    python3 scripts/capture-video.py
"""
import asyncio
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from playwright.async_api import async_playwright

SITE = Path(__file__).resolve().parent.parent
DEMO = SITE / "public" / "cockpit-demo" / "index.html"
OUT = SITE / "public" / "media"
W, H = 1280, 800
FADE = 0.8   # seconds of cross-fade that closes the loop
FPS = 30
# Hide the empty toast; keep the page's own live motion.
CSS = ".toast:not(.show){visibility:hidden}html{scroll-behavior:auto}"

SMOOTH = """([to, ms]) => new Promise(res => {
  const from = scrollY, t0 = performance.now();
  const ease = t => t < .5 ? 2*t*t : 1 - Math.pow(-2*t + 2, 2) / 2;
  const step = now => { const t = Math.min(1, (now - t0) / ms); scrollTo(0, from + (to - from) * ease(t));
    t < 1 ? requestAnimationFrame(step) : res(); };
  requestAnimationFrame(step);
})"""


async def nav(page, name, hold):
    await page.get_by_role("button", name=name, exact=True).first.click()
    await page.mouse.move(W - 1, H - 1)  # keep hover states off the page
    await page.wait_for_timeout(hold)


async def scroll(page, frac, ms):
    to = await page.evaluate(f"Math.max(0, document.documentElement.scrollHeight - innerHeight) * {frac}")
    await page.evaluate(SMOOTH, [to, ms])


async def choreography(page) -> None:
    await page.wait_for_timeout(3800)                      # Overview, live motion
    await nav(page, "Tasks", 1800)
    await page.get_by_role("button", name="Attention").first.click()
    await page.mouse.move(W - 1, H - 1)
    await page.wait_for_timeout(1800)
    await page.get_by_role("button", name="All").first.click()
    await page.mouse.move(W - 1, H - 1)
    await page.wait_for_timeout(600)
    await nav(page, "Agents", 1200)
    await page.locator("button.agent").first.click()       # open one agent drawer
    await page.mouse.move(W - 1, H - 1)
    await page.wait_for_timeout(2400)
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(800)
    await nav(page, "Quality", 2400)
    await nav(page, "Resources", 2400)
    await nav(page, "Evidence", 2400)
    await nav(page, "Overview", 2500)                      # back where we began


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    launch = {"executable_path": os.environ["CHROMIUM"]} if os.environ.get("CHROMIUM") else {}
    with tempfile.TemporaryDirectory() as tmp:
        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch)
            ctx = await browser.new_context(viewport={"width": W, "height": H}, color_scheme="dark",
                                            record_video_dir=tmp, record_video_size={"width": W, "height": H})
            page = await ctx.new_page()
            t0 = time.monotonic()
            await page.goto(DEMO.as_uri())
            await page.add_style_tag(content=CSS)
            await page.mouse.move(W - 1, H - 1)
            await page.wait_for_timeout(500)
            start = time.monotonic() - t0
            await choreography(page)
            await ctx.close()
            await browser.close()
        raw = next(Path(tmp).glob("*.webm"))
        # Trim the load time, then cross-fade the end into the start.
        clip = Path(tmp) / "clip.mkv"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", str(raw), "-an",
                        "-vf", f"fps={FPS},crop={W}:{H}:0:0", "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv420p", str(clip)], check=True)
        dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                             "-of", "csv=p=0", str(clip)]))
        graph = (f"[0:v]trim=start={FADE},setpts=PTS-STARTPTS[body];"
                 f"[0:v]trim=end={FADE},setpts=PTS-STARTPTS[head];"
                 f"[body][head]xfade=transition=fade:duration={FADE}:offset={dur - 2 * FADE:.3f},format=yuv420p[v]")
        loop = Path(tmp) / "loop.mkv"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(clip), "-filter_complex", graph,
                        "-map", "[v]", "-c:v", "libx264", "-crf", "8", str(loop)], check=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(loop), "-an", "-c:v", "libvpx-vp9",
                        "-b:v", "0", "-crf", "36", "-row-mt", "1", "-pix_fmt", "yuv420p", "-deadline", "good",
                        "-cpu-used", "1", str(OUT / "cockpit-hero.webm")], check=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(loop), "-an", "-c:v", "libx264",
                        "-crf", "28", "-preset", "slow", "-profile:v", "high", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(OUT / "cockpit-hero.mp4")], check=True)
        shutil.copy(loop, Path(tmp) / "keep.mkv")
    for f in ("cockpit-hero.webm", "cockpit-hero.mp4"):
        print(f, round((OUT / f).stat().st_size / 1024), "KiB")


asyncio.run(main())
