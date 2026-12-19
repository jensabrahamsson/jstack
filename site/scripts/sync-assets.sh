#!/bin/sh
# Regenerate generated static assets from the repo root sources.
# Requires Python 3 (local only; the Vercel build never runs this).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
out="$here/../public/cockpit-demo"
mkdir -p "$out"
python3 "$root/delivery-graph/examples/cockpit_demo.py" > "$out/index.html.tmp"
mv "$out/index.html.tmp" "$out/index.html"
echo "wrote $out/index.html"
# Media (stills, hero video, og.png) is captured separately: scripts/capture-media.py, scripts/capture-video.py.
