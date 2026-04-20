#!/bin/bash
# Nagori diagnostic probe — dumps Stop hook input to /tmp/nagori-probe.json
# Run once to verify what data is available in the Stop hook

OUTFILE="/tmp/nagori-stop-probe.txt"

{
  echo "=== Stop Hook Probe ==="
  echo "Time: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo ""
  echo "--- Environment Variables ---"
  env | grep -E "(CLAUDE|SESSION|HOOK|PID|PPID|ANTHROPIC)" | sort
  echo ""
  echo "--- Process Info ---"
  echo "PID=$$  PPID=$PPID"
  ps -p $PPID -o pid,ppid,command 2>/dev/null || true
  echo ""
  echo "--- stdin (JSON) ---"
  cat  # consume stdin and print it
} > "$OUTFILE" 2>&1

echo "Probe written to $OUTFILE" >&2
