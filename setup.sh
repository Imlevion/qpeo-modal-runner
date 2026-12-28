#!/usr/bin/env bash
set -euo pipefail

echo "=== 1/4 Install Modal CLI ==="
pip install -q --upgrade modal

echo "=== 2/4 Login Modal (buka link yang muncul & approve) ==="
modal setup

echo "=== 3/4 Generate QPEO_RUN_KEY baru & simpan ke Modal Secret ==="
TOKEN=$(openssl rand -hex 32)
modal secret create --force qpeo-secret QPEO_RUN_KEY="$TOKEN"

echo "=== 4/4 Deploy qpeo-modal-runner ke Modal ==="
modal deploy modal_runner.py

echo ""
echo "=============================================="
echo "SELESAI! Copy 2 hal ini ke Cloudflare Worker:"
echo "1) URL modal.run yang muncul di atas"
echo "2) QPEO_RUN_KEY baru:"
echo "$TOKEN"
echo "=============================================="
