#!/bin/bash
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for repo in visi head; do
  if [[ $repo == visi ]]; then
    url=joshkim456/visi rev=a33c73865b6911dc2fb98b63017af10dca7442cb
  else
    url=met4citizen/HeadAudio rev=9f7654914559cf3beaf731117d2efa91958ef640
  fi
  git init -q "$tmp/$repo"
  git -C "$tmp/$repo" fetch -q --depth=1 "https://github.com/$url.git" "$rev"
  git -C "$tmp/$repo" checkout -q FETCH_HEAD
done
cp main.js speech.js mouth.glsl "$tmp"
python3 - "$tmp" <<'PY'
from pathlib import Path
import sys
root=Path(sys.argv[1])
core=root/'visi/src/core'
shader=core/'shader/shader.ts'
render=core/'render.ts'
shader.write_text(shader.read_text().replace('uniform vec4 uEye;', 'uniform vec3 uMouth;\nuniform vec4 uEye;').replace('      headAlpha = max(headAlpha, core);','      headAlpha = max(headAlpha, core);\n'+(root/'mouth.glsl').read_text()))
render.write_text(render.read_text().replace('program.set("uEye",','program.set("uMouth", ...window.pose());\n    program.set("uEye",'))
PY
npx --yes esbuild@0.25.12 "$tmp/main.js" --bundle --loader:.bin=binary --minify --outfile="$tmp/bundle.js"
{
  echo '<!doctype html><meta name="viewport" content="width=device-width"><meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;; script-src &#39;unsafe-inline&#39;; style-src &#39;unsafe-inline&#39;"><style>body{margin:0}canvas{display:block;width:100vw;height:100vh}</style><canvas></canvas><script>'
  cat "$tmp/bundle.js"
  echo '</script>'
  for repo in visi head; do
    echo "<!-- $repo"
    cat "$tmp/$repo/LICENSE"
    echo '-->'
  done
} > ../Sources/Portrait.html
