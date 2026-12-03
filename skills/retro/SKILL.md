---
name: retro
description: Turns the automatic retrospective report (written by the plugin into its data folder every 10 real work sessions) into concrete, evidence-backed change proposals for the pas plugin and the project's agent instructions - model and effort mapping, spawn rules, checks, live checks, context budget - without applying any of them. Use when the session start says a new retrospective report is ready, when the user asks how the agents are doing, what to change in the workflow, or via /pas:retro.
argument-hint: "[report path]"
---

# Retro

Mode: writes `.temp/` (`.temp/retro/proposals-<date>.md` only). It changes no skill, agent, hook or project instruction: the user picks proposals, and the picked ones go through `/pas:flow` like any other change.

## 1. Input

1. The report named in the arguments, else the one the session start announced, else the newest `retro-*.md` under `${CLAUDE_PLUGIN_DATA}/retro/` (without that variable, `~/.claude/pas-data/retro/`) in the folder of this project. None → in Claude Code, run the plugin's `scripts/retro.py` once (python 3, next to the hook scripts): it writes a report now and prints its path; on a host without the plugin's hooks there is no report, so say so and stop.
2. Read the report, the project's `CLAUDE.md` / `AGENTS.md` (its calibration and overrides win, `${CLAUDE_PLUGIN_ROOT}/shared/complexity.md` §2), and the previous `proposals-*.md`, to avoid proposing again what the user already declined.

## 2. Proposals

One proposal per problem the report shows, most cost or rework first, at most five:

* **Evidence**: the report's numbers (runs, rates, $), the group's size, and two or three session examples when the report names them.
* **Change**: the exact file and the rule to add, change or delete, in one or two sentences. Prefer a check (hook, script, test) over more instruction text, and deleting a rule that did not work over adding a new one.
* **Expected effect** and how the next report will show it.

Rules:

* **Data first**: a group marked `few` in the report (under 15 runs for medians, under 40 tasks for rates) never gets a mapping change; at most "collect more data", once.
* **Calibration**: the model and effort mapping changes only by the project's own recheck rule, and only in the project's instructions, never in the plugin's defaults for one project.
* No proposal → say "nothing to change" with the one number that shows it.

## 3. Handoff

Write `.temp/retro/proposals-<date>.md` (numbered proposals, evidence, change, effect), list them in chat one line each, and ask which to take (gate 2). The picked ones become one `/pas:flow` goal; the declined ones stay in the file with "declined".
