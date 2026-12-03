#!/usr/bin/env bash
# PreToolUse hook (Agent|Task): refuses a pas:implementer spawn that does not name both model and effort.
# Without them the implementer inherits the session's model and effort instead of the ones its task score gives
# (shared/complexity.md §2). Exit 2 refuses the call and shows the reason to the model.
input=$(cat)

printf '%s' "$input" | grep -qE '"subagent_type"[[:space:]]*:[[:space:]]*"pas:implementer"' || exit 0

missing=""
printf '%s' "$input" | grep -qE '"model"[[:space:]]*:[[:space:]]*"[^"]+"' || missing="model"
printf '%s' "$input" | grep -qE '"effort"[[:space:]]*:[[:space:]]*"[^"]+"' || missing="${missing:+$missing and }effort"

if [ -n "$missing" ]; then
    echo "Blocked by the pas plugin spawn guard: pas:implementer needs an explicit $missing. Take both from the task's complexity score (\${CLAUDE_PLUGIN_ROOT}/shared/complexity.md §2; no score: opus, high) and spawn again." >&2
    exit 2
fi
exit 0
