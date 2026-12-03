#!/usr/bin/env bash
# Hook: writes a retrospective report when enough real sessions have finished since the last one (scripts/retro.py --if-due).
# Reads and discards the hook input, prints nothing and always exits 0, so it never disturbs the session.
cat >/dev/null 2>&1

for py in python3 python; do
  # Windows has a python3 store stub that exists but does not run: check each candidate.
  if command -v "$py" >/dev/null 2>&1 && "$py" -c "import sys" >/dev/null 2>&1; then
    "$py" "${CLAUDE_PLUGIN_ROOT}/scripts/retro.py" --if-due >/dev/null 2>&1
    break
  fi
done
exit 0
