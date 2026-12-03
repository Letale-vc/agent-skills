#!/usr/bin/env python3
"""Automatic retrospective statistics from Claude Code transcripts (python 3, standard library only).

Reads the transcripts of one project (main checkout and its worktrees) from ~/.claude/projects, picks the last
--window "real" sessions (see is_real) and writes a markdown report: cost, role x model x effort medians,
escalations, review verdicts, rework from git and warnings. Meant to run from a hook with --if-due: it then writes
a report only when at least --every real sessions are new since the last report, and never raises.
"""
import argparse
import collections
import datetime
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile

# API-equivalent prices, USD per million tokens: (input, output, cache read, cache write).
# Matched by substring of the model id. EDIT THIS TABLE WHEN PRICES CHANGE.
PRICES = {
    "opus": (4, 20, 0.2, 5),
    "sonnet": (2, 10, 0.1, 2.5),
    "haiku": (0.1, 0.5, 0.01, 0.125),
    "fable": (8, 40, 0.2, 10),
}

RUNNING_MINUTES = 30      # a session whose last record is newer is still running
MIN_EDITS = 3             # edits outside .temp/ that make a session real
FEW_RUNS = 15             # role table: fewer runs than this is "few"
FEW_TASKS = 40            # escalation table: fewer tasks than this is "few"
FEW_SESSIONS = 10         # session-based warnings: fewer sessions than this is "few"
SONNET_ESCALATION_LIMIT = 0.20
FULL_CHECK_SESSION_LIMIT = 0.20
PEAK_CONTEXT = 300_000
REWORK_DAYS = 7

EDIT_TOOLS = ("Edit", "Write", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell")
SPAWN_TOOLS = ("Agent", "Task")
GIT_COMMIT = re.compile(r"(?:^|[\s;&|(])git(?:\s+-[cC]\s+\S+|\s+--[\w-]+(?:=\S+)?)*\s+commit\b")
TS_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
VERDICTS = ("APPROVED WITH NOTES", "CHANGES RECOMMENDED", "APPROVED")  # longest phrase first


# ---------------------------------------------------------------- paths

def folder_name(path):
    """Claude Code names a project's transcript folder after its path: every non-alphanumeric char becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def git(repo, *args):
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r


def main_checkout(project_dir):
    r = git(project_dir, "rev-parse", "--git-common-dir")
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return os.path.abspath(project_dir)
    common = os.path.abspath(os.path.join(project_dir, r.stdout.strip()))
    if os.path.basename(common).lower() == ".git":
        return os.path.dirname(common)
    return os.path.abspath(project_dir)  # bare repository or unusual layout


def transcript_folders(transcripts, main_root):
    base = folder_name(main_root).lower()
    out = []
    if not os.path.isdir(transcripts):
        return out
    for d in os.listdir(transcripts):
        low = d.lower()
        if (low == base or low.startswith(base + "-")) and os.path.isdir(os.path.join(transcripts, d)):
            out.append((os.path.join(transcripts, d), d))
    return out


def folder_label(d, base):
    rest = d[len(base):].lstrip("-")
    rest = re.sub(r"^claude-worktrees-", "", rest, flags=re.I)
    return rest or "main"


# ---------------------------------------------------------------- transcript helpers

def parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def iter_records(path, needle=None):
    """Yield parsed records; with needle, only lines containing it are parsed."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if needle is not None and needle not in line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue


def first_last_ts(path):
    first = last = None
    with open(path, "rb") as f:
        for line in f:
            m = TS_RE.search(line)
            if m:
                first = m.group(1).decode()
                break
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 262144))
        tail = f.read()
    ms = TS_RE.findall(tail)
    if ms:
        last = ms[-1].decode()
    return first, last


def tool_uses(o):
    """tool_use blocks of an assistant record."""
    if o.get("type") != "assistant":
        return
    c = (o.get("message") or {}).get("content")
    if not isinstance(c, list):
        return
    for b in c:
        if isinstance(b, dict) and b.get("type") == "tool_use":
            yield b


def shell_command(b):
    return (b.get("input") or {}).get("command") or ""


def edit_path(b):
    i = b.get("input") or {}
    return i.get("file_path") or i.get("notebook_path") or ""


def under_temp(p):
    p = p.replace("\\", "/")
    return p.startswith(".temp/") or "/.temp/" in p


def classify(path):
    """Is the main transcript a real session (an implementer spawn, >= 3 edits outside .temp/, or a git commit)?"""
    edits = 0
    for o in iter_records(path, '"tool_use"'):
        for b in tool_uses(o):
            n = b.get("name")
            inp = b.get("input") or {}
            if n in SPAWN_TOOLS and inp.get("subagent_type") == "pas:implementer":
                return True
            if n in EDIT_TOOLS and not under_temp(edit_path(b)):
                edits += 1
                if edits >= MIN_EDITS:
                    return True
            if n in SHELL_TOOLS and GIT_COMMIT.search(shell_command(b)):
                return True
    return False


def price_of(model):
    m = (model or "").lower()
    for k, p in PRICES.items():
        if k in m:
            return p
    return None


def usage_cost(by_model):
    total = 0.0
    for model, u in by_model.items():
        p = price_of(model)
        if not p:
            continue
        total += (u.get("input_tokens", 0) * p[0] + u.get("output_tokens", 0) * p[1]
                  + u.get("cache_read_input_tokens", 0) * p[2] + u.get("cache_creation_input_tokens", 0) * p[3]) / 1e6
    return total


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def read_session_file(path):
    """One pass over a transcript: usage (deduplicated by message id), peak context, request params, spawns, commands, final text."""
    seen = {}
    peak = 0
    first = last = None
    req = None
    spawns = []
    commands = []
    final = ""
    handback = ""
    for o in iter_records(path):
        ts = o.get("timestamp")
        if ts:
            first = first or ts
            last = ts
        t = o.get("type")
        if t == "api-request" and req is None:
            p = o.get("params") or {}
            req = (p.get("model"), (p.get("output_config") or {}).get("effort"))
        elif t == "assistant":
            m = o.get("message") or {}
            u = m.get("usage") or {}
            seen[m.get("id") or id(o)] = (m.get("model"), u)
            ctx = sum((u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            peak = max(peak, ctx)
            tx = text_of(m.get("content"))
            if tx.strip():
                final = tx
            for b in tool_uses(o):
                n = b.get("name")
                inp = b.get("input") or {}
                if n in SPAWN_TOOLS:
                    spawns.append({"id": b.get("id"), "ts": ts, "input": inp})
                elif n in SHELL_TOOLS:
                    commands.append(shell_command(b))
                elif n == "SubagentHandback" and isinstance(inp.get("message"), str):
                    handback = inp["message"]
    by_model = {}
    calls = 0
    for model, u in seen.values():
        d = by_model.setdefault(model, collections.Counter())
        calls += 1
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
            d[k] += u.get(k) or 0
    return {"usage": by_model, "calls": calls, "peak": peak, "first": first, "last": last, "req": req,
            "spawns": spawns, "commands": commands, "final": handback or final}


def minutes(a, b):
    a, b = parse_ts(a), parse_ts(b)
    return (b - a).total_seconds() / 60 if a and b else None


def analyze_session(s):
    """Full analysis of one real session: main file plus every subagent transcript."""
    main = read_session_file(s["path"])
    subs = {}   # toolUseId -> info
    sub_list = []
    sdir = s["path"][:-6] + os.sep + "subagents"
    if os.path.isdir(sdir):
        for fn in sorted(os.listdir(sdir)):
            if not (fn.startswith("agent-") and fn.endswith(".jsonl")):
                continue
            jp = os.path.join(sdir, fn)
            meta = {}
            mp = jp[:-6] + ".meta.json"
            if os.path.exists(mp):
                try:
                    with open(mp, encoding="utf-8") as f:
                        meta = json.load(f)
                except (OSError, ValueError):
                    meta = {}
            d = read_session_file(jp)
            req_model, req_effort = d["req"] or (None, None)
            info = {
                "role": meta.get("agentType") or "unknown",
                "description": meta.get("description"),
                "model": req_model or meta.get("pickedEffortModel") or meta.get("model"),
                "effort": req_effort or meta.get("effort"),  # the request, not the spawn input: unset effort shows the real default
                "calls": d["calls"],
                "minutes": minutes(d["first"], d["last"]),
                "cost": usage_cost(d["usage"]),
                "final": d["final"],
            }
            sub_list.append(info)
            if meta.get("toolUseId"):
                subs[meta["toolUseId"]] = info
    spawns = []
    for sp in main["spawns"]:
        inp = sp["input"]
        info = subs.get(sp["id"]) or {}
        spawns.append({
            "type": inp.get("subagent_type") or "general-purpose",
            "requested_model": inp.get("model"), "requested_effort": inp.get("effort"),
            "model": info.get("model") or inp.get("model"), "effort": info.get("effort") or inp.get("effort"),
            "description": (inp.get("description") or "").strip().lower(), "ts": sp["ts"],
        })
    return {
        "id": s["id"], "label": s["label"], "first": s["first"], "last": s["last"],
        "main_cost": usage_cost(main["usage"]), "peak": main["peak"],
        "sub_cost": sum(i["cost"] for i in sub_list), "subs": sub_list, "spawns": spawns,
        "commands": main["commands"],
    }


# ---------------------------------------------------------------- session discovery

def discover(folders, base, cache):
    """All real, finished sessions: list of dicts. Classification is cached by file size and mtime."""
    now = datetime.datetime.now(datetime.timezone.utc)
    out = []
    seen_ids = set()
    for folder, dname in folders:
        label = folder_label(dname, base)
        for fn in os.listdir(folder):
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(folder, fn)
            sid = fn[:-6]
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            try:
                st = os.stat(path)
            except OSError:
                continue
            c = cache.get(sid)
            if not c or c.get("size") != st.st_size or c.get("mtime") != st.st_mtime:
                first, last = first_last_ts(path)
                try:
                    real = classify(path)
                except OSError:
                    continue
                c = {"size": st.st_size, "mtime": st.st_mtime, "real": real, "first": first, "last": last}
                cache[sid] = c
            if not c["real"]:
                continue
            last = parse_ts(c["last"]) or datetime.datetime.fromtimestamp(st.st_mtime, datetime.timezone.utc)
            if (now - last).total_seconds() < RUNNING_MINUTES * 60:
                continue
            out.append({"id": sid, "path": path, "label": label, "first": c["first"], "last": last.isoformat()})
    out.sort(key=lambda s: s["last"])
    return out


# ---------------------------------------------------------------- report

def money(x):
    return f"${x:,.2f}"


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def fmt(x, digits=1):
    return "-" if x is None else f"{x:.{digits}f}"


def short_model(m):
    return (m or "?").replace("claude-", "")


def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(" --- " for _ in headers) + "|"]
    for r in rows:
        lines.append("| " + " | ".join(str(c) for c in r) + " |")
    return lines


def rework(main_root, sessions):
    """feat/refactor/perf commits followed within REWORK_DAYS by a fix commit touching one of the same files."""
    starts = [parse_ts(s["first"]) for s in sessions if parse_ts(s["first"])]
    ends = [parse_ts(s["last"]) for s in sessions if parse_ts(s["last"])]
    if not starts or not ends:
        return None
    since = min(starts).date().isoformat()
    until = (max(ends) + datetime.timedelta(days=REWORK_DAYS)).date().isoformat()
    r = git(main_root, "log", "--no-merges", f"--since={since}", f"--until={until}", "--name-only",
            "--format=@@%at\t%s")
    if r is None or r.returncode != 0:
        return None
    commits = []
    cur = None
    for line in r.stdout.splitlines():
        if line.startswith("@@"):
            ts, _, subj = line[2:].partition("\t")
            cur = {"ts": int(ts), "subject": subj, "files": set()}
            commits.append(cur)
        elif line.strip() and cur is not None:
            cur["files"].add(line.strip())
    feats = [c for c in commits if re.match(r"(feat|refactor|perf)(\([^)]*\))?!?:", c["subject"])]
    fixes = [c for c in commits if re.match(r"fix(\([^)]*\))?!?:", c["subject"])]
    reworked = 0
    window = REWORK_DAYS * 86400
    for f in feats:
        if any(0 < x["ts"] - f["ts"] <= window and f["files"] & x["files"] for x in fixes):
            reworked += 1
    return len(feats), reworked


def build_report(analyses, main_root, full_check_re, window):
    lines = []
    n = len(analyses)
    starts = [parse_ts(a["first"]) for a in analyses if parse_ts(a["first"])]
    ends = [parse_ts(a["last"]) for a in analyses if parse_ts(a["last"])]
    d0 = min(starts).date().isoformat() if starts else "?"
    d1 = max(ends).date().isoformat() if ends else "?"
    warnings = []

    lines += [f"# Retrospective {datetime.date.today().isoformat()}", "",
              f"* Window: last {n} real sessions (limit {window}), {d0} to {d1}.",
              f"* Sessions counted: {n}. Dollar figures are API-equivalent (prices at the top of `retro.py`).",
              f"* Data is `few` when runs < {FEW_RUNS}, tasks < {FEW_TASKS} or sessions < {FEW_SESSIONS}.", ""]

    # 2. cost
    main_cost = sum(a["main_cost"] for a in analyses)
    sub_cost = sum(a["sub_cost"] for a in analyses)
    total = main_cost + sub_cost
    pct = lambda x: f"{100 * x / total:.0f}%" if total else "-"
    lines += ["## Cost", ""]
    lines += table(["Part", "Cost", "Share"], [["Main sessions", money(main_cost), pct(main_cost)],
                                               ["Subagents", money(sub_cost), pct(sub_cost)],
                                               ["Total", money(total), "100%" if total else "-"]])
    lines.append("")

    # 3. role x model x effort
    groups = collections.defaultdict(list)
    for a in analyses:
        for s in a["subs"]:
            groups[(s["role"], short_model(s["model"]), s["effort"] or "-")].append(s)
    lines += ["## Role, model and effort (actual)", ""]
    rows = []
    for (role, model, effort), v in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        rows.append([role, model, effort, len(v), fmt(med([s["calls"] for s in v]), 0),
                     fmt(med([s["minutes"] for s in v])), money(med([s["cost"] for s in v]) or 0),
                     "few" if len(v) < FEW_RUNS else "ok"])
    lines += table(["Role", "Model", "Effort", "Runs", "Median API calls", "Median minutes", "Median cost", "Data"], rows)
    lines.append("")

    # 4. implementer spawns without explicit model/effort
    lines += ["## Implementer spawns without explicit model or effort", ""]
    implementer_spawns = [(a, sp) for a in analyses for sp in a["spawns"] if sp["type"] == "pas:implementer"]
    missing = collections.Counter()
    for a, sp in implementer_spawns:
        if not sp["requested_model"] or not sp["requested_effort"]:
            missing[(a["id"][:8], a["label"])] += 1
    miss_total = sum(missing.values())
    lines.append(f"Spawns of `pas:implementer`: {len(implementer_spawns)}; without `model` or `effort`: {miss_total}.")
    lines.append("")
    if missing:
        lines += table(["Session", "Folder", "Spawns"], [[k[0], k[1], v] for k, v in missing.most_common()])
        lines.append("")

    # 5. peak context
    big = [a for a in analyses if a["peak"] > PEAK_CONTEXT]
    big_cost = sum(a["main_cost"] for a in big)
    lines += ["## Main sessions over 300k tokens of context", ""]
    lines.append(f"Sessions: {len(big)} of {n}; their share of main-session cost: "
                 f"{(100 * big_cost / main_cost) if main_cost else 0:.0f}% ({money(big_cost)} of {money(main_cost)}).")
    lines.append("")
    if big:
        lines += table(["Session", "Folder", "Peak context", "Main cost"],
                       [[a["id"][:8], a["label"], f"{a['peak'] // 1000}k", money(a["main_cost"])] for a in big])
        lines.append("")

    # 6. repeated full checks
    rx = re.compile(full_check_re)
    repeated = []
    for a in analyses:
        c = sum(1 for cmd in a["commands"] if rx.search(cmd))
        if c >= 2:
            repeated.append((a, c))
    lines += ["## Repeated full checks", ""]
    lines.append(f"Pattern `{full_check_re}`. Sessions that ran the full check 2+ times: {len(repeated)} of {n}.")
    lines.append("")
    if repeated:
        lines += table(["Session", "Folder", "Full checks"], [[a["id"][:8], a["label"], c] for a, c in repeated])
        lines.append("")

    # 7. escalations
    tasks = collections.Counter()
    escal = collections.Counter()
    for a in analyses:
        impl = sorted((sp for sp in a["spawns"] if sp["type"] == "pas:implementer"), key=lambda sp: sp["ts"] or "")
        for i, sp in enumerate(impl):
            key = (short_model(sp["model"]), sp["effort"] or "-")
            tasks[key] += 1
            for later in impl[i + 1:]:
                if (later["description"] and later["description"] == sp["description"]
                        and "opus" in short_model(later["model"]) and later["effort"] == "high"
                        and not ("opus" in key[0] and key[1] == "high")):
                    escal[key] += 1
                    break
    lines += ["## Escalations of implementer tasks", "",
              "A spawn counts as escalated when a later spawn in the same session has the same description and runs on opus high.", ""]
    rows = []
    for key, t in sorted(tasks.items(), key=lambda kv: (-kv[1], kv[0])):
        e = escal[key]
        rows.append([key[0], key[1], t, e, f"{100 * e / t:.0f}%", "few" if t < FEW_TASKS else "ok"])
    lines += table(["Model", "Effort", "Tasks", "Escalations", "Rate", "Data"], rows)
    lines.append("")

    # 8. review verdicts
    verdicts = collections.Counter()
    for a in analyses:
        for s in a["subs"]:
            if s["role"] != "pas:reviewer":
                continue
            text = s["final"] or ""
            found = [(text.find(v), v) for v in VERDICTS if v in text]
            # the earliest verdict phrase wins; at the same position the longest phrase (checked first) wins
            verdicts[min(found, key=lambda x: x[0])[1] if found else "no verdict"] += 1
    lines += ["## Review verdicts", ""]
    lines += table(["Verdict", "Count"], [[v, verdicts[v]] for v in (*VERDICTS, "no verdict")])
    lines.append("")

    # 9. rework from git
    lines += ["## Rework from git", ""]
    rw = rework(main_root, analyses)
    if rw is None:
        lines.append("Git history was not available.")
    else:
        feats, reworked = rw
        lines.append(f"Commits of type feat, refactor or perf: {feats}; followed within {REWORK_DAYS} days by a `fix` commit "
                     f"touching one of the same files: {reworked} ({100 * reworked / feats if feats else 0:.0f}%).")
    lines.append("")

    # 10. warnings
    for (model, effort), t in sorted(tasks.items()):
        if "sonnet" in model and t >= FEW_TASKS and escal[(model, effort)] / t > SONNET_ESCALATION_LIMIT:
            warnings.append(f"Escalation rate of `{model}` `{effort}` implementers is {100 * escal[(model, effort)] / t:.0f}% "
                            f"(limit {100 * SONNET_ESCALATION_LIMIT:.0f}%): the calibration of the complexity score may be off.")
    if miss_total > 0 and len(implementer_spawns) >= FEW_RUNS:
        warnings.append(f"{miss_total} implementer spawns had no explicit `model` or `effort`.")
    if n >= FEW_SESSIONS and len(repeated) / n > FULL_CHECK_SESSION_LIMIT:
        warnings.append(f"The full check ran 2+ times in {len(repeated)} of {n} sessions "
                        f"(limit {100 * FULL_CHECK_SESSION_LIMIT:.0f}%).")
    lines += ["## Warnings", ""]
    if warnings:
        lines += [f"* {w}" for w in warnings]
    else:
        lines.append("None (checks with `few` data are skipped).")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- state and output

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def report_path(state_dir, today):
    """Reports live in the state folder, never in the checkout (a worktree session must not write into the main checkout)."""
    os.makedirs(state_dir, exist_ok=True)
    p = os.path.join(state_dir, f"retro-{today}.md")
    n = 2
    while os.path.exists(p):
        p = os.path.join(state_dir, f"retro-{today}-{n}.md")
        n += 1
    return p


def run(args):
    project_dir = os.path.abspath(args.project_dir)
    main_root = main_checkout(project_dir)
    base = folder_name(main_root)
    state_dir = os.path.join(args.state, base)
    state_file = os.path.join(state_dir, "state.json")
    cache_file = os.path.join(state_dir, "cache.json")
    state = load_json(state_file, {})
    counted = set(state.get("counted", []))
    reports = state.get("reports", [])
    cache = load_json(cache_file, {})

    folders = transcript_folders(args.transcripts, main_root)
    sessions = discover(folders, base, cache)
    try:
        save_json(cache_file, cache)
    except OSError:
        pass
    new = [s for s in sessions if s["id"] not in counted]
    if args.if_due and len(new) < args.every:
        return 0
    if not sessions:
        if not args.if_due:
            print("No real sessions found.", file=sys.stderr)
        return 0

    window = sessions[-args.window:]
    analyses = [analyze_session(s) for s in window]
    text = build_report(analyses, main_root, args.full_check, args.window)

    if args.out:
        out = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(out), exist_ok=True)
    else:
        out = report_path(state_dir, datetime.date.today().isoformat())
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)

    counted.update(s["id"] for s in sessions)
    reports.append({"path": out, "date": datetime.date.today().isoformat(), "sessions": len(window)})
    save_json(state_file, {"counted": sorted(counted), "reports": reports})
    with open(os.path.join(state_dir, "unannounced.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write(out + "\n")
    print(out)
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project-dir", default=os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    p.add_argument("--transcripts", default=os.path.join(os.path.expanduser("~"), ".claude", "projects"))
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    p.add_argument("--state", default=os.path.join(plugin_data, "retro") if plugin_data
                   else os.path.join(os.path.expanduser("~"), ".claude", "pas-data", "retro"))
    p.add_argument("--every", type=int, default=10, help="real sessions since the last report that make one due")
    p.add_argument("--window", type=int, default=30, help="real sessions a report covers")
    p.add_argument("--if-due", action="store_true", help="write only when due; stay silent on every error")
    p.add_argument("--out", help="report file (overrides the default location)")
    p.add_argument("--full-check", default=r"verify\.ps1|verify\.sh", help="regex of the full check command")
    args = p.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args.if_due:
        try:
            return run(args)
        except Exception:
            return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
