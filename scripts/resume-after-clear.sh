#!/usr/bin/env bash
# SessionStart hook (clear), run with asyncRewake: when a flow handed off right before the clear
# (the last line of a recently changed .temp/<topic>/flow.md is a "Handoff:" Log line), exit 2 so the
# host wakes the cleared session and it resumes the flow without waiting for the user. Read-only.

export LC_ALL=C.UTF-8 2>/dev/null
cat >/dev/null 2>&1

root="${CLAUDE_PROJECT_DIR:-$PWD}"
[ -d "$root/.temp" ] || exit 0

# Only a hand-off from the last few minutes: an old one belongs to a session that never resumed.
while IFS= read -r flow; do
    [ -f "$flow" ] || continue
    last=$(grep -v '^[[:space:]]*$' "$flow" | tail -n 1 | sed -E 's/\r$//')
    case "$last" in
        *Handoff:*)
            topic=$(basename "$(dirname "$flow")")
            next="${last#*Handoff:}"
            next="${next# }"
            [ "${#next}" -gt 300 ] && next="${next:0:300}..."
            echo "pas: the previous session cleared itself and handed off .temp/$topic/ (next: $next). Resume it now without asking: run /pas:flow $topic." >&2
            exit 2
            ;;
    esac
done < <(find "$root/.temp" -mindepth 2 -maxdepth 2 -name flow.md -mmin -10 2>/dev/null)

exit 0
