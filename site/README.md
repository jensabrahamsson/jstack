# Makeitso website (preview skeleton)

Astro, static output, plain CSS. Source for the public site; lives in `site/` of this repo.

## Develop

```sh
cd site
npm install
npm run dev      # http://localhost:4321
npm run build    # static output in dist/
npm run preview
```

Node >= 22.23.4 (see `engines`). The build needs no Python.

## Configuration

`src/config/site.ts`:

- `PREVIEW`: while `true`, pages carry `<meta name="robots" content="noindex">`. Stays `true` until the site launch (noindex preview); setting it to `false` (`PREVIEW=false`) is the later site launch step.
- `VERSION`: read at build time from `CORE_VERSION` in `../delivery-graph/jstack_cli.py`, with a hardcoded fallback if the file is unreachable.
- `SITE_URL`: also set `site` in `astro.config.mjs` when the final URL is known.
- OG image: `public/media/og.png` (1200x630), rendered from `scripts/og.html`.

## Generated assets

`scripts/sync-assets.sh` regenerates `public/cockpit-demo/index.html` from `delivery-graph/examples/cockpit_demo.py` (needs `python3`, run locally). Commit the result.

`scripts/capture-media.py` then captures everything in `public/media/` from that demo page (fictional data only): the hero screenshot, the six carousel views, `og.png`, and `public/apple-touch-icon.png`. It needs Python Playwright with a Chromium build, plus `cwebp` and `avifenc` on `PATH`, and the macOS-only `sips` tool (built into macOS) to resize the 1x screenshot before AVIF encoding; it will not run on Linux or Windows. Run it after the demo page changes and commit the result.

`scripts/capture-video.py` records the hero video from the same demo page: a ~23 s dark-scheme Playwright recording at 1280x800 (the hero still's crop, no browser chrome, live motion on) that walks through Overview, Tasks (Attention filter), Agents (one drawer), Quality, Resources and Evidence and back to Overview. The end is cross-faded into the start so the loop is seamless. It writes `public/media/cockpit-hero.webm` (VP9) and `cockpit-hero.mp4` (H.264, `+faststart`, no audio) and needs Python Playwright, Chromium and `ffmpeg` on `PATH` (`CHROMIUM=` works as above). `src/components/Hero.astro` plays it with the hero still as poster and fallback; under `prefers-reduced-motion` it shows the poster with a play button. Re-run it whenever the demo page changes.

## Design

The design system lives in `src/styles/global.css` as CSS custom properties. Its palette, radii, status colours, monospace usage and motion are taken from Cockpit (`delivery-graph/cockpit.py`), so the site and the product read as one thing. Each colour is a `light-dark()` pair; the theme follows the system and can be switched in the header. Terminal blocks and Cockpit screens use `.scheme-dark` and stay dark in both themes. Fonts are Geist and Geist Mono, self-hosted through `@fontsource-variable`. All motion is off under `prefers-reduced-motion`.

## Deploy (Vercel Hobby)

Create the project yourself; do not deploy from this repo automatically. Settings:

- Framework Preset: Astro
- Root Directory: `site`
- Keep "Include source files outside of the Root Directory" enabled (the build reads the version from `delivery-graph/`; without it the fallback constant is used)
- Build Command: `npm run build`, Output Directory: `dist`, Install Command: `npm ci` (all also set in `vercel.json`)
- Node.js version: 22.x or newer
- Project name `makeitso`; the production domain is `makeitso.se`
- Enable Web Analytics in the project's Analytics tab. The `@vercel/analytics` component is already in the layout; it is cookie-free.

`vercel.json` also sets `ignoreCommand` (`git diff --quiet HEAD^ HEAD -- .`) so builds are skipped when `site/` is unchanged, a long immutable cache for `/media/*`, and basic security headers. There is deliberately no CSP, because `/cockpit-demo/` is a page with an inline script.
