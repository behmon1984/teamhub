#!/bin/sh
# Gets the pinned tinyasr source into ./tinyasr. A plain cargo git dependency would download the
# repository's 1.3 GB of models; this takes only the code. The commit id pins the content.
set -eu
REV=8bdecc4d2bdd3eb53f3c7961372f8b102ea86dd0
cd "$(dirname "$0")"
[ -d tinyasr/.git ] && [ "$(git -C tinyasr rev-parse HEAD)" = "$REV" ] && exit 0
rm -rf tinyasr
git init -q tinyasr
cd tinyasr
git remote add origin https://github.com/dkaraush/tinyasr
git sparse-checkout init --cone
git sparse-checkout set src
git fetch -q --depth 1 --filter=blob:none origin "$REV"
git -c advice.detachedHead=false checkout -q "$REV"
