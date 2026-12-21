#!/bin/sh
# Run every Makeitso test with the Python standard library only.
set -eu
cd "$(dirname "$0")"
python3 -m unittest discover -s delivery-graph/tests
python3 -m unittest discover -s openai-usage/tests
python3 -m unittest discover -s delegated-autonomy/hooks/tests
