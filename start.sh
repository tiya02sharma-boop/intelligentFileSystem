#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PORT:-8080}"
NLP_PORT="${IFS_NLP_PORT:-8001}"
WATCH_DIR="${1:-}"

if [ -n "$WATCH_DIR" ]; then
  export IFS_WATCH_DIR="$WATCH_DIR"
fi

echo "Starting local NLP Auto-Categorization service on 127.0.0.1:${NLP_PORT}..."
(cd "$ROOT_DIR/nlp" && python3 -m uvicorn app:app --host 127.0.0.1 --port "$NLP_PORT") &
NLP_PID=$!

cleanup() {
  kill "$NLP_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

sleep 1
echo "Starting Intelligent File System C++ server on http://localhost:${PORT}..."
if [ -n "$WATCH_DIR" ]; then
  "$ROOT_DIR/backend/ifs" "$PORT" "$ROOT_DIR/frontend" "$WATCH_DIR"
else
  "$ROOT_DIR/backend/ifs" "$PORT" "$ROOT_DIR/frontend"
fi
