#!/usr/bin/env bash
# Build dist/xcoef-<version>.tar.gz (+ sha256) from the repository.
set -euo pipefail
cd "$(dirname "$0")/.."
V="$(python3 app/xcoef.py version)"
rm -rf dist && mkdir -p "dist/xcoef-$V"
cp -r app tests install.sh README.md LICENSE CHANGELOG.md "dist/xcoef-$V/"
find "dist/xcoef-$V" -name __pycache__ -prune -exec rm -rf {} +
tar --owner=0 --group=0 -C dist -czf "dist/xcoef-$V.tar.gz" "xcoef-$V"
rm -rf "dist/xcoef-$V"
(cd dist && sha256sum "xcoef-$V.tar.gz" > "xcoef-$V.tar.gz.sha256")
echo "built dist/xcoef-$V.tar.gz"
