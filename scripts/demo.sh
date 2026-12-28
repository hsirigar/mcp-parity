#!/usr/bin/env bash
# A reproducible tour of MCP Parity. Set PAUSE=8 to leave time for narration when presenting.
set -euo pipefail
cd "$(dirname "$0")/.."

PAUSE="${PAUSE:-0}"
OUT="${OUT:-reports}"
BROKEN=http://127.0.0.1:8001 FIXED=http://127.0.0.1:8002 REGRESSED=http://127.0.0.1:8003
pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT

step() { printf '\n\033[1;36m== %s\033[0m\n' "$1"; }

# Run a command, show its output without the details of each failure, and require an exit code.
expect() {
  local wanted="$1" code=0 output
  shift
  printf '\033[2m$ %s\033[0m\n' "$*"
  output="$("$@" 2>&1)" || code=$?
  grep -v -e '^│' -e '^╰' -e '^ *$' <<<"$output"
  echo "exit code: $code"
  if [[ "$code" != "$wanted" ]]; then
    echo "expected exit code $wanted" >&2
    exit 1
  fi
  sleep "$PAUSE"
}

wait_for() {
  python -c '
import sys, time, urllib.request
for _ in range(300):
    try:
        sys.exit(urllib.request.urlopen(sys.argv[1] + "/healthz").status != 200)
    except OSError:
        time.sleep(0.1)
sys.exit(sys.argv[1] + " did not start")' "$1"
}

mkdir -p "$OUT"
step "Start three versions of one order API, each with native app.mcp()"
for app in broken fixed regressed; do
  python -m demo "$app" >"$OUT/$app-server.log" 2>&1 &
  pids+=("$!")
done
for url in "$BROKEN" "$FIXED" "$REGRESSED"; do wait_for "$url"; done
# If a port was taken, our process has exited and another one answered.
kill -0 "${pids[@]}" || { echo "ports 8001-8003 must be free" >&2; exit 1; }

step "1. The broken app: REST is protected, the MCP tools are not"
expect 1 mcp-parity check --base-url "$BROKEN" --html "$OUT/broken.html" --json "$OUT/broken.json"

step "2. The fixed app passes the same contract"
expect 0 mcp-parity check --base-url "$FIXED" --html "$OUT/fixed.html"

step "3. Record the fixed app, then replay against a later release"
expect 0 mcp-parity record --base-url "$FIXED" --output "$OUT/recording.json"
expect 1 mcp-parity replay --base-url "$REGRESSED" --recording "$OUT/recording.json" \
  --html "$OUT/regressed.html"

step "Done. Open $OUT/broken.html and $OUT/regressed.html"
