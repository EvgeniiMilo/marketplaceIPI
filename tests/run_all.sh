#!/usr/bin/env bash
set -euo pipefail

echo "=== 1. Unit Tests & Coverage ==="
go test -v -race -cover ./internal/...

echo "=== 2. Build & Start API ==="
go build -buildvcs=false -o /tmp/api ./cmd/api
/tmp/api > /tmp/api.log 2>&1 &
API_PID=$!
trap 'kill $API_PID 2>/dev/null || true' EXIT

for i in $(seq 1 30); do
  if curl -sf "${API_URL:-http://localhost:8080}/api/health" >/dev/null; then
    break
  fi
  sleep 0.5
done

if ! curl -sf "${API_URL:-http://localhost:8080}/api/health" >/dev/null; then
  echo "API failed to start:"
  cat /tmp/api.log
  exit 1
fi

echo "=== 3. Integration E2E Tests ==="
go test -v -tags=integration ./tests/integration/...
