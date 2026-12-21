#!/usr/bin/env bash
# Run the isolated MediaMTX/gateway contract tests; never contacts production.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONDONTWRITEBYTECODE=1
export SECRET_KEY="${SECRET_KEY:-integration-test-secret-key-0123456789abcdef}"
export MAKASNA_DATA_DIR="$(mktemp -d "${TMPDIR:-/tmp}/makasna-media-test.XXXXXX")"
export MAKASNA_LOG_DIR="$MAKASNA_DATA_DIR/logs"
cleanup() { rm -rf "$MAKASNA_DATA_DIR"; }
trap cleanup EXIT
python3 -m unittest discover -s tests -p 'test_media_integration.py' -v
