#!/usr/bin/env python3
"""Pace the Claude subscription weekly limit, track it, and keep replies free of fluff.

Data source: the `rate_limits` object Claude Code passes to status line commands.
No network calls, no credentials read. Python 3.8+, standard library only.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

DAY = 86400
WEEK = 7 * DAY
BIG_CONTEXT = 150_000  # tokens; past this, re-reading the conversation dominates each reply
SAME_WINDOW = 3600  # resets_at values this close belong to the same window
MARK = "weekly_limit.py"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit")
# List price per million tokens: (input, cache read). Cache writes cost 1.25x input
# (5 minutes) or 2x (1 hour), output 5x. First matching prefix wins, so keep the
# specific versions first. https://platform.claude.com/docs/en/about-claude/pricing
PRICES = (
    ("claude-fable-5-2", 8, 0.2), ("claude-fable-5-1", 10, 0.25), ("claude-fable", 10, 1),
    ("claude-opus-5-6", 4, 0.2), ("claude-opus-5-5", 4, 0.2),
    ("claude-opus-4-1", 15, 1.5), ("claude-opus-4-2025", 15, 1.5), ("claude-opus", 5, 0.5),
    ("claude-sonnet-5-6", 2, 0.1), ("claude-sonnet-5-5", 2, 0.1),
    ("claude-sonnet-4", 3, 0.3), ("claude-sonnet", 2, 0.2),
    ("claude-haiku-4", 1, 0.1), ("claude-haiku", 0.1, 0.01),
)
DEFAULTS = {"reserve": 5, "block_at": None, "previous_statusline": None, "no_fluff": True, "report": "sun 5", "tune": None, "agents": None}


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def data_dir():
    return claude_dir() / "weekly-limit"


def now():
    return float(os.environ.get("WEEKLY_LIMIT_NOW") or time.time())


# ---------- files ----------

def load(path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else default
    except (OSError, ValueError):
        return default


def save(path, value):
    path = Path(os.path.realpath(path))  # keep symlinked dotfiles symlinked
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=2, ensure_ascii=False)
            f.write("\n")
        if path.exists():
            shutil.copymode(str(path), tmp)
        os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


@contextmanager
def locked():
    """Serialize state updates between sessions (best effort on Windows)."""
    data_dir().mkdir(parents=True, exist_ok=True)
    with open(data_dir() / "lock", "w") as f:
        try:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield


def config():
    return {**DEFAULTS, **load(data_dir() / "config.json", {})}


def state():
    return load(data_dir() / "state.json", {})


# ---------- readings ----------

def number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def record(st, used, resets_at, session, t):
    """Merge one reading. Returns True if it was accepted.

    Idle sessions keep re-sending the last value they saw. A reading counts only
    when it differs from that session's previous one, so a stale session cannot
    overwrite a newer number, while a real drop (a granted reset) still lands.
    """
    if resets_at <= t or resets_at > t + WEEK + DAY:
        return False
    sessions = st.setdefault("sessions", {})
    if sessions.get(session, [None, None])[:2] == [used, resets_at]:
        return False
    sessions[session] = [used, resets_at, t]
    if len(sessions) > 50:
        for key in sorted(sessions, key=lambda k: sessions[k][2])[:-50]:
            del sessions[key]

    current = st.get("resets_at")
    if current and resets_at < current - SAME_WINDOW:
        return False  # a window that has already been replaced
    if current and resets_at > current + SAME_WINDOW:
        st["weeks"] = (st.get("weeks", []) + [[current, st.get("used", 0)]])[-12:]
        st["points"] = []
        st["alerts"] = []
    points = st.setdefault("points", [])
    if points and used < points[-1][1] - 1:  # limit was reset mid-window
        points.clear()
        st["alerts"] = []
        points.append([t, used])
    elif not points or used - points[-1][1] >= 0.5:
        points.append([t, used])
    st.update(used=used, resets_at=resets_at, seen_at=t)
    return True


def midnight(t):
    return datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def analyze(st, cfg, t):
    """Return the pace report, or None when there is no reading for this window."""
    used, resets_at = st.get("used"), st.get("resets_at")
    if used is None or not resets_at or resets_at <= t:
        return None
    start = resets_at - WEEK
    left = resets_at - t
    # In the first day, divide by a full day so one early burst is not extrapolated.
    rate = used / max(t - start, DAY)
    projected = used + rate * left
    runs_out = t + (100 - used) / rate if rate > 0 and projected > 100 and used < 100 else None

    # Today's budget: what was left this morning, spread over the days remaining.
    points = st.get("points") or [[t, used]]
    day_start = max(midnight(t), start)
    before = [p for p in points if p[0] <= day_start]
    if before:
        base_t, base = day_start, before[-1][1]
    elif start >= midnight(t):
        base_t, base = start, 0.0
    else:
        base_t, base = points[0]
    days = max((resets_at - base_t) / DAY, 1)
    budget = max(100 - cfg["reserve"] - base, 0) / days
    today = max(used - base, 0)

    if used >= 100:
        level = "OUT"
    elif projected > 100 and used >= 90:
        level = "CRITICAL"
    elif projected > 100:
        level = "TOO FAST"
    elif today > budget:
        level = "OVER TODAY"
    else:
        level = "OK"
    return dict(used=used, resets_at=resets_at, left=left, projected=projected, runs_out=runs_out,
                today=today, budget=budget, level=level, age=t - st.get("seen_at", t))


# ---------- text ----------

def span(seconds):
    minutes = max(int(seconds // 60), 0)
    d, h, m = minutes // 1440, minutes % 1440 // 60, minutes % 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def when(t):
    d = datetime.fromtimestamp(t)
    return f"{d:%a} {d.hour % 12 or 12}:{d:%M %p}"


def summary(r):
    text = f"week {r['used']:.0f}% used, resets {when(r['resets_at'])}"
    if r["runs_out"]:
        text += f". At this pace you run out {when(r['runs_out'])}, {span(r['resets_at'] - r['runs_out'])} early"
    return text + f". Today {r['today']:.0f}% of a {r['budget']:.0f}% budget"


def line(r):
    if r is None:
        return "week: waiting for first reply"
    color = {"OK": 32, "OVER TODAY": 33, "TOO FAST": 33}.get(r["level"], 31)
    parts = [f"week {r['used']:.0f}%", f"today {r['today']:.0f}/{r['budget']:.0f}%"]
    if r["level"] == "OUT":
        parts.append("OUT")
    elif r["runs_out"]:
        parts.append(f"runs out {when(r['runs_out'])}")
    else:
        parts.append("over today's budget" if r["level"] == "OVER TODAY" else "on pace")
    parts.append(f"resets {span(r['left'])}")
    return f"\033[{color}m" + " | ".join(parts) + "\033[0m"


def tokens(n):
    return f"{n / 1000:.1f}k" if n >= 1000 else f"{n:.0f}"


def part(data, *keys):
    """A nested object from Claude Code's input, or {} if it is missing or its format changed."""
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def big_chat(data):
    """A nudge while there is still time to act: every step re-reads the whole conversation."""
    size = number(part(data, "context_window").get("total_input_tokens")) or 0
    if size <= BIG_CONTEXT:
        return None
    return f"\033[{31 if size > 2 * BIG_CONTEXT else 33}mchat {size / 1000:.0f}k, /compact or /clear\033[0m"


def record_rebuild(st, data):
    """Keep Claude Code's own diagnosis of each cache rebuild, for the report."""
    at = number(part(data, "prompt_cache").get("last_miss_at"))
    causes = part(data, "prompt_cache", "last_miss_cause").get("causes")
    if at and isinstance(causes, list) and causes:
        entry = [at, str(data.get("session_id", "?")), sorted(map(str, causes))]
        if entry not in st.setdefault("rebuilds", []):
            st["rebuilds"] = (st["rebuilds"] + [entry])[-500:]


REBUILD_CAUSES = {"tools_changed": "tools changed (a connector or plugin loaded or dropped)",
                  "ttl_expired_5m": "cache expired after 5 minutes", "ttl_expired_1h": "cache expired after an hour",
                  "likely_server_side": "likely on Anthropic's side"}


# ---------- commands ----------

def cmd_statusline(_):
    raw = sys.stdin.read()
    cfg = config()
    previous = (cfg["previous_statusline"] or {}).get("command")
    if previous:
        try:
            out = subprocess.run(previous, shell=True, input=raw, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, universal_newlines=True, timeout=5).stdout
            if out.strip():
                print(out.rstrip("\n"), flush=True)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            pass
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    week = part(data, "rate_limits", "seven_day")
    used, resets_at = number(week.get("used_percentage")), number(week.get("resets_at"))
    with locked():
        st = state()
        before = json.dumps(st)
        if used is not None and resets_at:
            record(st, used, resets_at, str(data.get("session_id", "?")), now())
        record_rebuild(st, data)
        if json.dumps(st) != before:
            save(data_dir() / "state.json", st)
    r = analyze(st, cfg, now())
    replied = number(part(data, "context_window").get("total_input_tokens"))
    if replied and not data.get("rate_limits"):
        print("\033[33mweek: this session isn't reporting your plan limit. If /status shows an API key, "
              "you're paying per token\033[0m")
    else:
        # Accounts differ in which limits they have, so show only what this one reports.
        limits, session = part(data, "rate_limits"), part(data, "rate_limits", "five_hour")
        spent, ends = number(session.get("used_percentage")), number(session.get("resets_at"))
        parts = [line(r)] if r or not limits or limits.get("seven_day") else []
        if spent is not None and ends and ends > now():
            color = 31 if spent >= 90 else 33 if spent >= 75 else 32
            parts.append(f"\033[{color}m5-hour {spent:.0f}%, resets {span(ends - now())}\033[0m")
        parts.append(big_chat(data))
        print(" | ".join(filter(None, parts)) or "no usage limit reported for this account")


def no_fluff_rules():
    """The no-fluff skill's text, so the hook and /weekly-limit:no-fluff cannot drift apart."""
    path = Path(__file__).resolve().parent.parent / "skills" / "no-fluff" / "SKILL.md"
    return path.read_text(encoding="utf-8").split("---", 2)[2].strip()


def cmd_hook(_):
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        return
    event, prompt = data.get("hook_event_name"), str(data.get("prompt") or "")
    cfg = config()
    messages, context = [], None

    if event == "SessionStart":
        stable = data_dir() / MARK
        if stable.exists() and stable.read_bytes() != Path(__file__).read_bytes():
            install_script()  # the plugin was updated
        # A resumed or forked conversation already contains the rules.
        if cfg["no_fluff"] and data.get("source") not in ("resume", "fork"):
            context = no_fluff_rules()
        if data.get("source") in ("startup", "resume"):
            weekly = weekly_report(cfg)
            if weekly:
                messages.append(weekly)
    with locked():
        st = state()
        before = json.dumps(st)
        r = analyze(st, cfg, now())
        if event == "SessionStart" and not st.get("hinted"):
            status_line = load(claude_dir() / "settings.json", {}).get("statusLine")
            if not (isinstance(status_line, dict) and is_ours(status_line.get("command"))):
                st["hinted"] = True
                messages.append("weekly-limit: run /weekly-limit:setup once to start tracking your weekly limit.")
        if (r and event == "UserPromptSubmit" and cfg["block_at"] is not None and r["used"] >= cfg["block_at"]
                and not prompt.lstrip().startswith("/") and "#go" not in prompt.split()):
            print(json.dumps({"decision": "block", "reason":
                  f"Weekly limit stop at {cfg['block_at']:g}%: {summary(r)}. Add #go to the prompt to send it anyway."}))
            return
        if r and r["level"] != "OK":
            key = f"{r['level']} {datetime.fromtimestamp(now()):%Y-%m-%d}"
            if key not in st.setdefault("alerts", []):  # once per level per day
                st["alerts"].append(key)
                messages.append(f"Weekly limit, {r['level']}: {summary(r)}.")
        if json.dumps(st) != before:
            save(data_dir() / "state.json", st)
    out = {}
    if messages:
        out["systemMessage"] = "\n\n".join(messages)  # shown to the user, never sent to the model
    if context:
        out["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": context}
    if out:
        print(json.dumps(out))


def cmd_status(args):
    st, cfg = state(), config()
    r = analyze(st, cfg, now())
    if args.json:
        print(json.dumps({"report": r, "weeks": st.get("weeks", []), "config": cfg}, indent=2))
        return
    if r is None:
        print("No reading for the current week yet. Send one message in Claude Code in a terminal, "
              "or enter it by hand with: set <percent> --resets-in 3d4h")
        return
    print(f"{r['level']}: {summary(r)}.")
    print(f"Projected at reset: {r['projected']:.0f}%. Reading is {span(r['age'])} old.")
    if st.get("weeks"):
        print("Past weeks (last reading): " + ", ".join(
            f"{datetime.fromtimestamp(t):%b %d} {u:.0f}%" for t, u in st["weeks"][-6:]))


KINDS = ("replies and thinking", "new context", "re-read context", "uncached input")


def price(model, usage):
    """List price of one response split by KINDS, or None for an unknown model."""
    rate = next(((i, r) for prefix, i, r in PRICES if model.startswith(prefix)), None)
    if rate is None:
        return None
    base, read = rate[0] / 1e6, rate[1] / 1e6
    written = usage.get("cache_creation_input_tokens") or 0
    hour = min((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0, written)
    return (5 * base * (usage.get("output_tokens") or 0), base * (1.25 * (written - hour) + 2 * hour),
            read * (usage.get("cache_read_input_tokens") or 0), base * (usage.get("input_tokens") or 0))


class TooSlow(Exception):
    pass


def scan(since, deadline=None):
    """Read local transcripts. Returns (replies, {prompt id: time}, unpriced models).

    Each reply is a dict: project, file, sub (subagent), agent, at, model, usage, cost (by KINDS), prompt.
    """
    replies, prompts, unpriced = [], {}, set()
    root = claude_dir() / "projects"
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        if not folder.is_dir():
            continue
        name, found = None, {}
        for path in sorted(folder.rglob("*.jsonl"), key=lambda x: (len(x.parts), x)):  # subagents last
            in_subagent = "subagents" in path.relative_to(folder).parts
            if deadline and time.monotonic() > deadline:
                raise TooSlow
            current = None  # the prompt being answered
            try:
                if path.stat().st_mtime < since:
                    continue
                lines = path.open(encoding="utf-8", errors="replace")
            except OSError:
                continue
            with lines:
                for text in lines:
                    if name and '"usage"' not in text and '"promptId"' not in text:
                        continue
                    try:
                        row = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    name = name or row.get("cwd")
                    try:
                        at = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        continue
                    if at < since:
                        continue
                    sub = in_subagent or bool(row.get("isSidechain"))
                    if row.get("type") == "user" and row.get("promptId") and not sub:
                        prompts.setdefault(row["promptId"], at)
                        current = row["promptId"]
                    message = row.get("message")
                    if row.get("type") == "assistant" and isinstance(message, dict) and message.get("usage"):
                        # One reply is logged once per content block; the last row has the final counts.
                        found[message.get("id") or row.get("uuid")] = dict(
                            file=str(path), sub=sub, prompt=current, agent=row.get("attributionAgent"), at=at, model=str(message.get("model")), usage=message["usage"])
        for reply in found.values():
            reply["cost"] = price(reply["model"], reply["usage"])
            if reply["cost"] is not None:
                reply["project"] = name or folder.name
                replies.append(reply)
            elif reply["model"] != "<synthetic>":
                unpriced.add(reply["model"])
    return replies, prompts, unpriced


def find_leaks(replies):
    """Cost that bought nothing new, by cause. Main conversations only, and the causes never overlap."""
    leaks = {"break": 0.0, "rebuild": 0.0, "long": 0.0}
    last = {}
    for reply in sorted((x for x in replies if not x["sub"]), key=lambda x: x["at"]):
        usage = reply["usage"]
        read, written = usage.get("cache_read_input_tokens") or 0, usage.get("cache_creation_input_tokens") or 0
        size = read + written + (usage.get("input_tokens") or 0)
        previous = last.get(reply["file"])
        last[reply["file"]] = (reply["at"], size)
        if read > BIG_CONTEXT:
            leaks["long"] += reply["cost"][2] * (read - BIG_CONTEXT) / read
        if previous and written >= 20_000 and size >= previous[1] / 2 and read < previous[1] / 2:
            # The old context was paid for again. A much smaller size means /compact, which is fine.
            again = min(written, previous[1] - read)
            leaks["break" if reply["at"] - previous[0] >= 300 else "rebuild"] += reply["cost"][1] * again / written
    return leaks


# A cap has a price: Claude re-reads and redoes some work after each compaction. A replay study of
# about 500 engineers measured 9 extra steps per compaction and used 21 as its bad case. Judging on
# the bad case keeps the saving honest.
EXTRA_STEPS = 21
SUMMARY_TOKENS = 6_000
DEFAULT_CAP = 400_000  # what Claude Code 2.1.334 and later use by themselves on most current models
CAPS = (400_000, 350_000, 300_000, 250_000, 200_000)


def conversations(replies):
    """[(size, reply)] in time order for each conversation, main or subagent."""
    files = defaultdict(list)
    for x in sorted(replies, key=lambda x: x["at"]):
        u = x["usage"]
        size = sum(u.get(k) or 0 for k in ("cache_read_input_tokens", "cache_creation_input_tokens", "input_tokens"))
        files[x["file"]].append((size, x))
    return list(files.values())


def replay(chats, cap):
    """What these conversations would have cost had they been compacted at `cap`. Returns (cost, compactions)."""
    cost, compactions = 0.0, 0
    for chat in chats:
        after = chat[0][0] + 58_000  # what is left after compacting, as in the same study
        removed = previous = 0
        for size, x in chat:
            base, read = (r / 1e6 for r in next((i, r) for m, i, r in PRICES if x["model"].startswith(m)))
            if size < previous / 2:
                removed = 0  # it really was compacted here
            previous = size
            u = x["usage"]
            hits, written = u.get("cache_read_input_tokens") or 0, u.get("cache_creation_input_tokens") or 0
            saved = min(removed, hits) * read
            if written > size / 2:  # the cache was rebuilt, so the removed part was paid at the write price
                saved += min(max(removed - hits, 0), written) * x["cost"][1] / written
            cost += sum(x["cost"]) - saved
            now_size = size - removed
            if now_size >= cap and after < cap * 0.8:
                compactions += 1
                removed += now_size - after
                cost += now_size * read + 5 * base * SUMMARY_TOKENS + 2 * base * 58_000
                cost += EXTRA_STEPS * (after * read + 5 * base * 300 + 2 * base * 1_500)
    return cost, compactions


def best_cap(replies):
    """(cap or None, saving as a share, compactions), from replaying real sessions at each cap."""
    chats = conversations(replies)
    actual = sum(sum(x["cost"]) for x in replies)
    if not actual:
        return None, 0.0, 0
    results = []
    for cap in CAPS:
        cost, compactions = replay(chats, cap)
        results.append((cap, 1 - cost / actual, compactions))
    top = max(r[1] for r in results)
    # Among caps within a point of the best, take the largest: fewer compactions, less forgotten.
    cap, saving, compactions = next(r for r in results if r[1] >= top - 0.01)
    return (cap if saving >= 0.03 else None), saving, compactions


def suggestion_share(replies, prompts):
    """Share of use spent guessing the next prompt: one extra read of the conversation per prompt."""
    last = {x["prompt"]: x for x in sorted(replies, key=lambda x: x["at"]) if x["prompt"] in prompts and not x["sub"]}
    total = sum(sum(x["cost"]) for x in replies)
    extra = 0.0
    for x in last.values():
        u = x["usage"]
        size = (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        extra += size * next(r for m, _, r in PRICES if x["model"].startswith(m)) / 1e6
    return extra / (total + extra) if total else 0.0


def agent_type(path):
    """The subagent's type from the metadata file next to its transcript."""
    try:
        return str(json.loads(Path(path[:-len(".jsonl")] + ".meta.json").read_text(encoding="utf-8"))["agentType"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def subagent_lines(rows, total, limit):
    """Which subagents the use went to, what of it was overhead, and what a smaller model would cost."""
    chats = [c for c in conversations(rows) if c[0][1]["sub"]]
    spent = sum(sum(x["cost"]) for c in chats for _, x in c)
    if spent / total < 0.05:
        return []
    kinds = defaultdict(list)
    startup = expired = cheaper = 0.0
    for chat in chats:
        first = chat[0][1]
        kinds[agent_type(first["file"]) or first["agent"] or "unnamed"].append(chat)
        startup += first["cost"][1]
        for (before, a), (_, b) in zip(chat, chat[1:]):
            hits, written = (b["usage"].get(k) or 0 for k in ("cache_read_input_tokens", "cache_creation_input_tokens"))
            if b["at"] - a["at"] >= 300 and written >= 20_000 and hits < before / 2:
                expired += b["cost"][1] * min(written, before - hits) / written
        for _, x in chat:
            cheaper += min(sum(x["cost"]), sum(price("claude-sonnet-5-6", x["usage"])))
    def cost(group):
        return sum(sum(x["cost"]) for c in group for _, x in c)
    out = [f"Subagents: {spent / total:.0%} of use, {len(chats)} runs"]
    ranked = sorted(kinds.items(), key=lambda kv: -cost(kv[1]))
    for name, group in ranked[:limit]:
        steps = sorted(len(c) for c in group)[len(group) // 2]
        models = defaultdict(float)
        for c in group:
            for _, x in c:
                models[x["model"]] += sum(x["cost"])
        out.append(f"{cost(group) / total:5.0%}  {name}: {len(group)} run{'s' if len(group) != 1 else ''}, usually {steps} step{'s' if round(steps) != 1 else ''}, "
                   f"mostly {max(models, key=models.get).replace('claude-', '')}")
    out.append(f"{startup / total:5.0%}  of all use was subagents loading their first context")
    if expired / total >= 0.01:
        out.append(f"{expired / total:5.0%}  of all use was subagents rebuilding a cache that expired mid-run")
    if (spent - cheaper) / total >= 0.02:
        out.append(f"Model suggestion: the same subagent tokens on Sonnet would cut total use by {(spent - cheaper) / total:.0%}. "
                   "Quality can differ, so it's your call. Nothing was switched.")
    return out


def per_prompt(replies, prompts, since, until):
    asked = sum(1 for at in prompts.values() if since <= at < until)
    return (sum(sum(x["cost"]) for x in replies if since <= x["at"] < until) / asked if asked else None), asked


def small_jobs(replies):
    """What short prompts on the big models cost, and what the same tokens cost on Sonnet."""
    groups = defaultdict(list)
    for x in replies:
        if x["prompt"] and not x["sub"]:
            groups[x["prompt"]].append(x)
    spent = cheaper = 0.0
    for rows in groups.values():
        output = sum(x["usage"].get("output_tokens") or 0 for x in rows)
        if len(rows) <= 3 and output < 1500 and all(x["model"].startswith(("claude-opus", "claude-fable")) for x in rows):
            spent += sum(sum(x["cost"]) for x in rows)
            cheaper += sum(sum(price("claude-sonnet-5-6", x["usage"])) for x in rows)
    return spent, cheaper


def report(since, until, title, limit=5, deadline=None):
    """The usage and waste report for one period, or None when there was no use."""
    everyone, prompts, unpriced = scan(since - (until - since), deadline)  # also the period before, for the trend
    rows = [x for x in everyone if since <= x["at"] < until]
    total = sum(sum(x["cost"]) for x in rows)
    if not total:
        return None
    out = [f"{title} (shares of Claude Code use on this computer, weighted by list price)"]

    projects = defaultdict(float)
    for x in rows:
        projects[x["project"]] += sum(x["cost"])
    ranked = sorted(projects.items(), key=lambda kv: -kv[1])
    home = str(Path.home())
    out.append("Projects")
    for name, cost in ranked[:limit]:
        short = "~" + name[len(home):] if name == home or name.startswith(home + os.sep) else name
        out.append(f"{cost / total:5.0%}  {short}")
    if len(ranked) > limit:
        out.append(f"       and {len(ranked) - limit} more")

    out.append("Where it went")
    for i, kind in enumerate(KINDS):
        out.append(f"{sum(x['cost'][i] for x in rows) / total:5.0%}  {kind}")

    out += subagent_lines(rows, total, limit)

    leaks = find_leaks(rows)
    found = [(leaks["long"], f"re-reading conversations past {BIG_CONTEXT // 1000}k tokens",
              "/clear between unrelated tasks, /compact at a good stopping point"),
             (leaks["break"], "rebuilding expired cache after a break",
              "/compact before a long break, and don't resume a big old session for a new task"),
             (leaks["rebuild"], "rebuilding cache mid-session", "pick the model before you start a session")]
    found = sorted((x for x in found if x[0] / total >= 0.02), reverse=True)
    out.append("Waste" if found else "Waste: nothing above 2%")
    for cost, cause, fix in found:
        out.append(f"{cost / total:5.0%}  {cause}. Fix: {fix}")

    causes = defaultdict(int)
    for at, _, names in state().get("rebuilds", []):
        if since <= at < until:
            for name in names:
                causes[name] += 1
    if causes:
        out.append("Why the cache was rebuilt: " + ", ".join(
            f"{REBUILD_CAUSES.get(name, name.replace('_', ' '))} x{n}" for name, n in sorted(causes.items(), key=lambda kv: -kv[1])))

    def output(some, asked):
        return sum(x["usage"].get("output_tokens") or 0 for x in some) / asked if asked else 0
    now_output = output(rows, sum(1 for at in prompts.values() if since <= at < until))
    old_output = output([x for x in everyone if x["at"] < since], sum(1 for at in prompts.values() if at < since))
    if now_output:
        out.append(f"Output per prompt: {tokens(now_output)} tokens" + (
            f", {abs(now_output / old_output - 1):.0%} {'more' if now_output > old_output else 'less'} than the period before"
            if old_output else "") + ". Includes thinking and code.")

    spent, cheaper = small_jobs(rows)
    if (spent - cheaper) / total >= 0.02:
        out.append(f"Model suggestion: short prompts on Opus or Fable were {spent / total:.0%} of use. In a new Sonnet "
                   f"session the same tokens would cost {1 - cheaper / spent:.0%} less. Quality can differ, so it's "
                   "your call. Nothing was switched.")
    if unpriced:
        out.append("Not counted, no price known: " + ", ".join(sorted(unpriced)))
    return "\n".join(out)


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def last_report_time(when_text, t):
    """The latest moment at or before t matching a setting such as 'sun 5'."""
    day, hour = when_text.split()
    d = datetime.fromtimestamp(t)
    due = d.replace(hour=int(hour), minute=0, second=0, microsecond=0) - timedelta(
        days=(d.weekday() - DAYS.index(day)) % 7)
    return (due if due <= d else due - timedelta(days=7)).timestamp()


def weekly_report(cfg):
    """The report for the week that just ended, once, the first time Claude Code opens after it is due."""
    if cfg["report"] == "off" or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return None  # scripted runs would use it up with nobody there to read it
    until = last_report_time(cfg["report"], now())
    with locked():
        st = state()
        if st.get("reported", 0) >= until:
            return None
        st["reported"] = until
        save(data_dir() / "state.json", st)
    since = (datetime.fromtimestamp(until) - timedelta(days=7)).timestamp()
    title = f"Weekly report, {datetime.fromtimestamp(since):%b %d} to {datetime.fromtimestamp(until):%b %d}"
    try:
        deadline = time.monotonic() + 15
        text = report(since, until, title, deadline=deadline)
        for key, name, undo in (("tune", "tuning", "tune off"), ("agents", "turning off general-purpose subagents", "agents on")):
            change = tuned_result(cfg[key], until, deadline) if text and cfg[key] and cfg[key]["at"] < until else None
            if change is not None:
                text += (f"\nSince {name}: cost per prompt {abs(change):.0%} {'higher' if change > 0 else 'lower'}, measured."
                         + (f" It isn't helping. Undo: /weekly-limit:{undo}" if change > 0.03 else ""))
        return text
    except TooSlow:
        return "Your weekly report is ready, but there is too much history to read at startup. Run /weekly-limit:check."


def cmd_report(args):
    t, r = now(), analyze(state(), config(), now())
    since = t - args.days * DAY if args.days else r["resets_at"] - WEEK if r else t - WEEK
    print(report(since, t + 1, f"Since {when(since)}", limit=15)
          or f"No Claude Code use found on this computer since {when(since)}.")


def tuned_result(tune, t, deadline=None):
    """Real cost per prompt since tuning against the same length of time before, or None if too early."""
    length = min(t - tune["at"], 14 * DAY)
    if length < 3 * DAY:
        return None
    replies, prompts, _ = scan(tune["at"] - length, deadline)
    before, asked_before = per_prompt(replies, prompts, tune["at"] - length, tune["at"])
    after, asked_after = per_prompt(replies, prompts, tune["at"], tune["at"] + length)
    if not before or not after or min(asked_before, asked_after) < 20:
        return None
    return after / before - 1


def cmd_tune(args):
    path = claude_dir() / "settings.json"
    settings = read_settings(path)
    cfg, t = config(), now()
    if args.action == "off":
        if not cfg["tune"]:
            print("Nothing to undo.")
            return
        backup(path)
        for key, (ours, old) in cfg["tune"]["changed"].items():
            if settings.get(key) == ours:  # leave it alone if the user changed it since
                if old is None:
                    settings.pop(key, None)
                else:
                    settings[key] = old
        save(path, settings)
        cfg["tune"] = None
        save(data_dir() / "config.json", cfg)
        print("Settings put back the way they were.")
        return

    if cfg["tune"]:
        change = tuned_result(cfg["tune"], t)
        print(f"Tuned {when(cfg['tune']['at'])}. " + (
            "Too early to measure: it needs 3 days and 20 prompts on each side." if change is None else
            f"Measured cost per prompt since then: {abs(change):.0%} {'higher' if change > 0 else 'lower'}."
            + (" It isn't helping. Undo it with: /weekly-limit:tune off" if change > 0.03 else "")))
        return

    replies, prompts, _ = scan(t - 14 * DAY)
    if len(prompts) < 20:
        print(f"Only {len(prompts)} prompts in the last 14 days on this computer. Tuning needs at least 20.")
        return
    changes = {}
    cap, saving, compactions = best_cap(replies)
    current = settings.get("autoCompactWindow")
    if isinstance(current, (int, float)) and cap and current <= cap:
        print(f"Conversation cap: already {current // 1000:.0f}k, which is as good or better.")
    elif cap == DEFAULT_CAP and current is None:
        print(f"Conversation cap: leave it alone. 400k is best for you (about {saving:.0%} less than your last 14 days), "
              "and current Claude Code versions already do that. Keep Claude Code updated.")
    elif cap:
        changes["autoCompactWindow"] = cap
        print(f"Conversation cap: {cap // 1000}k tokens. Replaying your last 14 days, about {saving:.0%} less use, "
              f"with {compactions} compactions.")
    else:
        print("Conversation cap: leave it alone. No cap saved 3% or more on your last 14 days.")
    share = suggestion_share(replies, prompts)
    if settings.get("promptSuggestionEnabled") is False:
        print("Prompt suggestions: already off.")
    elif share >= 0.01:
        changes["promptSuggestionEnabled"] = False
        print(f"Prompt suggestions: turn off. The grey guesses at your next prompt cost up to {share:.0%} of use.")
    else:
        print("Prompt suggestions: leave on. They cost under 1%.")
    sub = sum(sum(x["cost"]) for x in replies if x["sub"]) / (sum(sum(x["cost"]) for x in replies) or 1)
    print(f"Subagents: {sub:.0%} of use." + (" /weekly-limit:check shows which ones." if sub >= 0.05 else ""))
    for model, values in (settings.get("modelSettings") or {}).items():
        if "autoCompactWindow" in changes and isinstance(values, dict) and values.get("autoCompactWindow"):
            print(f"Note: your own /autocompact setting for {model} takes priority over this cap.")
    if not changes:
        return
    if args.action != "apply":
        print("Nothing changed yet. To apply: tune apply. To undo later: /weekly-limit:tune off")
        return
    cfg["tune"] = {"at": t, "predicted": saving, "changed": {k: [v, settings.get(k)] for k, v in changes.items()}}
    backup(path)
    settings.update(changes)
    save(path, settings)
    save(data_dir() / "config.json", cfg)
    print("Applied. New sessions use it. Your weekly report will show the measured change. To undo: /weekly-limit:tune off")


AGENT_RULE = "Agent(general-purpose)"


def unblock_agents(settings, cfg):
    """Take back the rule this plugin added, and nothing else."""
    if cfg["agents"]:
        permissions = settings.get("permissions") or {}
        deny = [rule for rule in permissions.get("deny") or [] if rule != AGENT_RULE]
        if deny:
            permissions["deny"] = deny
        else:
            permissions.pop("deny", None)
        if not permissions:
            settings.pop("permissions", None)
        cfg["agents"] = None


def cmd_agents(args):
    path = claude_dir() / "settings.json"
    settings, cfg, t = read_settings(path), config(), now()
    blocked = AGENT_RULE in ((settings.get("permissions") or {}).get("deny") or [])
    if args.action == "off":
        if blocked:
            print("General-purpose subagents are already off.")
            return
        backup(path)
        permissions = settings.setdefault("permissions", {})
        permissions["deny"] = (permissions.get("deny") or []) + [AGENT_RULE]
        cfg["agents"] = {"at": t}
        save(path, settings)
        save(data_dir() / "config.json", cfg)
        print("General-purpose subagents are off in new sessions. Other subagents still work. "
              "To undo: /weekly-limit:agents on")
    elif args.action == "on":
        if not cfg["agents"]:
            print("You blocked them yourself, so that rule is yours to remove." if blocked else "They are already on.")
            return
        backup(path)
        unblock_agents(settings, cfg)
        save(path, settings)
        save(data_dir() / "config.json", cfg)
        print("General-purpose subagents are back on in new sessions.")
    else:
        print(f"General-purpose subagents are {'off' if blocked else 'on'}.")
        if cfg["agents"]:
            change = tuned_result(cfg["agents"], t)
            print("Too early to measure: it needs 3 days and 20 prompts on each side." if change is None else
                  f"Measured cost per prompt since: {abs(change):.0%} {'higher' if change > 0 else 'lower'}."
                  + (" It isn't helping. Undo it with: /weekly-limit:agents on" if change > 0.03 else ""))


def cmd_set(args):
    t = now()
    with locked():
        st = state()
        resets_at = st.get("resets_at")
        if args.resets_in:
            m = re.fullmatch(r"(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m)?", args.resets_in.strip())
            if not m or not any(m.groups()):
                sys.exit("--resets-in must look like 3d4h or 90m")
            d, h, mins = (int(x or 0) for x in m.groups())
            resets_at = t + d * DAY + h * 3600 + mins * 60
            if st.get("resets_at") and abs(resets_at - st["resets_at"]) <= SAME_WINDOW:
                resets_at = st["resets_at"]
        if not resets_at or not t < resets_at <= t + WEEK:
            sys.exit("Add --resets-in, for example: --resets-in 3d4h (7 days at most)")
        if not 0 <= args.percent <= 100:
            sys.exit("percent must be 0 to 100")
        st.get("sessions", {}).pop("manual", None)
        if not record(st, args.percent, resets_at, "manual", t):
            sys.exit("That reset time is earlier than the week already being tracked. Nothing changed.")
        save(data_dir() / "state.json", st)
    print(summary(analyze(st, config(), t)) + ".")


def cmd_config(args):
    cfg = config()
    if args.key:
        if args.value is None:
            sys.exit("Give a value, for example: config reserve 10")
        if args.key == "no_fluff":
            if args.value not in ("on", "off"):
                sys.exit("no_fluff must be on or off")
            cfg["no_fluff"] = args.value == "on"
        elif args.key == "report":
            value = " ".join(args.value.lower().split())
            if value != "off" and not re.fullmatch(rf"({'|'.join(DAYS)}) ([01]?\d|2[0-3])", value):
                sys.exit('report must be off, or a day and hour such as "sun 5" or "mon 17"')
            cfg["report"] = value
        elif args.key == "block_at" and args.value == "off":
            cfg["block_at"] = None
        else:
            try:
                value = float(args.value)
            except ValueError:
                value = -1
            if not 0 <= value <= 100:
                sys.exit("Value must be 0 to 100" + (" or off" if args.key == "block_at" else ""))
            cfg[args.key] = value
        save(data_dir() / "config.json", cfg)
    print(f"reserve: {cfg['reserve']:g}%  block_at: {'off' if cfg['block_at'] is None else format(cfg['block_at'], 'g') + '%'}  no_fluff: {'on' if cfg['no_fluff'] else 'off'}  report: {cfg['report']}")


def read_settings(path):
    if not path.exists():
        return {}
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        sys.exit(f"{path} is not valid JSON ({e}). Fix it first; nothing was changed.")
    if not isinstance(settings, dict):
        sys.exit(f"{path} is not a JSON object. Nothing was changed.")
    return settings


def is_ours(command):
    return MARK in str(command or "")


def without_hooks(settings):
    hooks = settings.get("hooks") or {}
    for event in HOOK_EVENTS:
        groups = []
        for group in hooks.get(event, []):
            kept = [h for h in group.get("hooks", []) if not is_ours(h.get("command"))]
            if kept or not group.get("hooks"):
                groups.append({**group, "hooks": kept} if "hooks" in group else group)
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)
    return settings


def backup(path):
    if path.exists():
        target = path.with_name(f"settings.json.weekly-limit-{datetime.now():%Y%m%d-%H%M%S-%f}.bak")
        shutil.copy2(str(path), str(target))
        print(f"Backup: {target}")


def install_script():
    """Copy this file to a path that does not change when the plugin updates."""
    target = data_dir() / MARK
    data_dir().mkdir(parents=True, exist_ok=True)
    if Path(__file__).resolve() != target.resolve():
        tmp = target.with_name(f"{MARK}.{os.getpid()}")
        shutil.copyfile(__file__, str(tmp))
        os.replace(str(tmp), str(target))
    return target


def cmd_setup(_):
    path = claude_dir() / "settings.json"
    settings = read_settings(path)
    before = json.dumps(settings)
    old = settings.get("statusLine")
    cfg = config()
    if not (isinstance(old, dict) and is_ours(old.get("command"))):
        cfg["previous_statusline"] = old if isinstance(old, dict) and old.get("command") else None
    save(data_dir() / "config.json", cfg)
    script = install_script()
    settings["statusLine"] = {**(old if isinstance(old, dict) else {}), "type": "command",
                              "command": f"python3 {shlex.quote(script.as_posix())} statusline"}
    without_hooks(settings)  # version 0 wrote hooks here; the plugin ships them now
    if json.dumps(settings) != before:
        backup(path)
        save(path, settings)
    print(f"Status line set in {path}")
    if cfg["previous_statusline"]:
        print("Your existing status line is kept; the weekly line prints under it.")
    if settings.get("disableAllHooks"):
        print("WARNING: disableAllHooks is true in your settings, so none of this will run until you remove it.")
    legacy = claude_dir() / "skills" / "weekly-limit"
    if legacy.exists():
        print(f"An older copy of the skill is in {legacy}. You can delete it.")
    print("Send one message in Claude Code in a terminal to get the first reading.")


def cmd_remove(_):
    path = claude_dir() / "settings.json"
    settings = read_settings(path)
    backup(path)
    cfg = config()
    if is_ours((settings.get("statusLine") or {}).get("command")):
        if cfg["previous_statusline"]:
            settings["statusLine"] = cfg["previous_statusline"]
        else:
            settings.pop("statusLine")
    for key, (ours, old) in ((cfg["tune"] or {}).get("changed") or {}).items():
        if settings.get(key) == ours:
            settings.pop(key) if old is None else settings.update({key: old})
    unblock_agents(settings, cfg)
    save(path, without_hooks(settings))
    cfg["previous_statusline"] = cfg["tune"] = None
    save(data_dir() / "config.json", cfg)
    print(f"Status line removed from {path}. History is still in {data_dir()}")
    print("To remove the hooks and skills: claude plugin uninstall weekly-limit@weekly-limit")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd")
    sub.required = True
    for name in ("statusline", "hook", "setup", "remove"):
        sub.add_parser(name)
    sub.add_parser("status").add_argument("--json", action="store_true")
    p = sub.add_parser("tune", help="find and apply settings that lower use, from replaying your own sessions")
    p.add_argument("action", nargs="?", choices=["apply", "off"])
    p = sub.add_parser("agents", help="block or allow general-purpose subagents, and measure the effect")
    p.add_argument("action", nargs="?", choices=["off", "on"])
    p = sub.add_parser("report", help="projects, where the tokens went, waste, and a model suggestion")
    p.add_argument("--days", type=float, help="look back this many days instead of the current week")
    p = sub.add_parser("set", help="enter a reading by hand from Settings > Usage")
    p.add_argument("percent", type=float)
    p.add_argument("--resets-in", metavar="3d4h")
    p = sub.add_parser("config")
    p.add_argument("key", nargs="?", choices=["reserve", "block_at", "no_fluff", "report"])
    p.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.cmd in ("statusline", "hook"):
        try:
            globals()["cmd_" + args.cmd](args)
        except Exception as e:  # never break a session over a tracker bug
            if args.cmd == "statusline":
                print(f"weekly-limit error: {type(e).__name__}: {e}")
    else:
        globals()["cmd_" + args.cmd](args)


if __name__ == "__main__":
    main()
