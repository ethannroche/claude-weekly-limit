import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/weekly_limit.py"
spec = importlib.util.spec_from_file_location("wl", SCRIPT)
wl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wl)

DAY, WEEK = 86400, 7 * 86400
START = datetime(2026, 12, 28, 0, 0).timestamp()  # window opens Monday midnight, local
RESET = START + WEEK
CFG = dict(wl.DEFAULTS, reserve=0)


def wl_scan(config_dir, since):
    old = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(config_dir)
    try:
        return wl.scan(since)
    finally:
        if old is None:
            del os.environ["CLAUDE_CONFIG_DIR"]
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old


def walk(steps, cap=None, start=50000, add=3000, out=400):
    """Usage of a session that grows by `add` a step, compacting for real at `cap`. Yields (size, usage)."""
    size, first = start, True
    for _ in range(steps):
        fresh = start if first else add
        read = 0 if first else size - add
        yield size, {"cache_read_input_tokens": read, "cache_creation_input_tokens": fresh,
                     "cache_creation": {"ephemeral_1h_input_tokens": fresh}, "output_tokens": out}
        first = False
        if cap and size >= cap:
            size = start + 58000
        size += add


class Replay(unittest.TestCase):
    """The replay must predict what a session compacted for real would have cost."""

    def rows(self, steps, cap=None):
        return [dict(file="f", sub=False, prompt="p", at=i, model="claude-opus-5-6", usage=u,
                     cost=wl.price("claude-opus-5-6", u)) for i, (_, u) in enumerate(walk(steps, cap))]

    def test_matches_a_session_really_compacted(self):
        steps_were = wl.EXTRA_STEPS
        wl.EXTRA_STEPS = 0
        self.addCleanup(setattr, wl, "EXTRA_STEPS", steps_were)
        for cap in (200000, 300000, 400000):
            full = self.rows(320)
            real = self.rows(320, cap)
            predicted, count = wl.replay(wl.conversations(full), cap)
            compactions = sum(1 for size, _ in walk(320, cap) if size >= cap)
            # add what compacting itself costs, which walk() leaves out
            overhead = compactions * (cap * .2 + 5 * 4 * wl.SUMMARY_TOKENS + 2 * 4 * 58000) / 1e6
            truth = sum(sum(x["cost"]) for x in real) + overhead
            self.assertEqual(count, compactions)
            self.assertAlmostEqual(predicted / truth, 1, delta=0.03, msg=cap)

    def test_never_below_what_was_newly_added(self):
        full = self.rows(320)
        floor = sum(x["cost"][0] + x["cost"][1] for x in full)
        self.assertGreater(wl.replay(wl.conversations(full), 200000)[0], floor)

    def test_no_cap_for_small_or_bloated_sessions(self):
        self.assertIsNone(wl.best_cap(self.rows(30))[0])
        self.assertIsNone(wl.best_cap([])[0])


class Pace(unittest.TestCase):
    def report(self, readings, at, cfg=CFG):
        st = {}
        for t, used in readings:
            wl.record(st, used, RESET, "a", t)
        return wl.analyze(st, cfg, at)

    def test_even_pace_is_ok(self):
        t = START + 3.5 * DAY
        r = self.report([(START + 3 * DAY - 60, 43), (t, 49)], t)
        self.assertEqual(r["level"], "OK")
        self.assertAlmostEqual(r["projected"], 98)

    def test_double_pace_runs_out_when_expected(self):
        t = START + 2 * DAY
        r = self.report([(t, 50)], t)
        self.assertEqual(r["level"], "TOO FAST")
        self.assertAlmostEqual(r["runs_out"], START + 4 * DAY)

    def test_early_burst_not_extrapolated(self):
        t = START + 3600
        r = self.report([(t, 5)], t)
        self.assertEqual(r["level"], "OK")
        self.assertLess(r["projected"], 100)

    def test_daily_budget(self):
        t = START + 5.5 * DAY
        r = self.report([(START + 5 * DAY - 60, 20), (t, 65)], t)
        self.assertEqual((r["today"], r["budget"]), (45, 40))
        self.assertEqual(r["level"], "OVER TODAY")

    def test_critical_and_out(self):
        t = START + 5 * DAY
        self.assertEqual(self.report([(t, 92)], t)["level"], "CRITICAL")
        self.assertEqual(self.report([(t, 100)], t)["level"], "OUT")

    def test_expired_window_has_no_report(self):
        self.assertIsNone(self.report([(START + DAY, 50)], RESET + 1))

    def test_zero_use(self):
        t = START + 3600
        r = self.report([(t, 0)], t)
        self.assertEqual((r["level"], r["runs_out"]), ("OK", None))


class Readings(unittest.TestCase):
    def test_stale_session_cannot_lower_value(self):
        st = {}
        t = START + DAY
        wl.record(st, 30, RESET, "old", t)
        wl.record(st, 40, RESET, "new", t + 10)
        self.assertFalse(wl.record(st, 30, RESET, "old", t + 20))
        self.assertEqual(st["used"], 40)

    def test_granted_reset_is_accepted(self):
        st = {"alerts": ["x"]}
        wl.record(st, 80, RESET, "a", START + DAY)
        wl.record(st, 0, RESET, "a", START + DAY + 60)
        self.assertEqual((st["used"], st["alerts"]), (0, []))

    def test_new_week_archives_old_and_ignores_late_old_reading(self):
        st = {}
        wl.record(st, 80, RESET, "a", START + 6 * DAY)
        wl.record(st, 1, RESET + WEEK, "a", RESET + 60)
        self.assertEqual(st["weeks"], [[RESET, 80]])
        wl.record(st, 81, RESET, "b", RESET - 60)
        self.assertEqual(st["used"], 1)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wl test ")  # space in path on purpose
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.settings = self.dir / "settings.json"
        self.t = START + 2 * DAY

    def env(self):
        return {**os.environ, "CLAUDE_CONFIG_DIR": str(self.dir), "WEEKLY_LIMIT_NOW": str(self.t)}

    def run_cmd(self, *args, data=None, ok=True):
        p = subprocess.run([sys.executable, str(SCRIPT), *args], input=None if data is None else json.dumps(data),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=self.env())
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr)
        return p

    def feed(self, used):
        return self.run_cmd("statusline", data={"session_id": "s", "rate_limits": {
            "seven_day": {"used_percentage": used, "resets_at": RESET}}}).stdout

    def prompt(self, text="hi", session="s"):
        out = self.run_cmd("hook", data={"hook_event_name": "UserPromptSubmit", "prompt": text,
                                         "session_id": session}).stdout
        return json.loads(out) if out else None

    def test_setup_preserves_and_uninstall_restores(self):
        original = {"model": "opus", "env": {"NOTE": "caf\u00e9"},
                    "statusLine": {"type": "command", "command": "echo MINE", "padding": 2},
                    "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "other"}]}],
                              "Stop": [{"hooks": [{"type": "command", "command": "stop"}]}]}}
        self.settings.write_text(json.dumps(original), encoding="utf-8")
        self.run_cmd("setup")
        self.run_cmd("setup")  # idempotent
        s = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(s["statusLine"]["padding"], 2)
        self.assertEqual(s["hooks"], original["hooks"])
        self.assertEqual(len(list(self.dir.glob("*.bak"))), 1)  # second setup changed nothing
        # run the exact command string that was written, through a shell
        p = subprocess.run(s["statusLine"]["command"], shell=True, universal_newlines=True, env=self.env(),
                           input=json.dumps({"session_id": "s", "rate_limits": {"seven_day": {
                               "used_percentage": 50, "resets_at": RESET}}}), stdout=subprocess.PIPE)
        lines = p.stdout.splitlines()
        self.assertEqual(lines[0], "MINE")
        self.assertIn("week 50%", lines[1])
        self.run_cmd("remove")
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), original)

    def test_setup_without_settings(self):
        self.run_cmd("setup")
        self.run_cmd("remove")
        self.assertEqual(json.loads(self.settings.read_text()), {})

    def test_broken_settings_untouched(self):
        self.settings.write_text("{ nope")
        self.assertNotEqual(self.run_cmd("setup", ok=False).returncode, 0)
        self.assertEqual(self.settings.read_text(), "{ nope")

    def test_warns_once_then_escalates(self):
        self.feed(50)
        first = self.prompt()
        self.assertIn("TOO FAST", first["systemMessage"])
        self.assertNotIn("decision", first)
        self.assertIsNone(self.prompt())
        self.feed(95)
        self.assertIn("CRITICAL", self.prompt()["systemMessage"])

    def start(self, source="startup"):
        out = self.run_cmd("hook", data={"hook_event_name": "SessionStart", "source": source}).stdout
        return (json.loads(out).get("hookSpecificOutput") or {}).get("additionalContext", "") if out else ""

    def test_no_fluff_is_on_from_install_and_sent_once_per_conversation(self):
        self.assertIn("No fluff", self.start())
        self.assertNotIn("hookSpecificOutput", self.prompt() or {})
        for source, sent in (("resume", False), ("fork", False), ("clear", True), ("compact", True)):
            self.assertEqual(bool(self.start(source)), sent, source)

    def test_no_fluff_off(self):
        self.run_cmd("config", "no_fluff", "off")
        self.assertEqual(self.start(), "")
        self.assertNotEqual(self.run_cmd("config", "no_fluff", "max", ok=False).returncode, 0)

    def test_pace_warnings_cost_no_tokens(self):
        self.feed(50)
        self.assertEqual(list(self.prompt()), ["systemMessage"])

    def test_rules_stay_small(self):
        self.assertLess(len(wl.no_fluff_rules().split()), 170)

    def test_output_per_prompt_trend(self):
        folder = self.dir / "projects/-a"
        folder.mkdir(parents=True)
        def rows(pid, at, out):
            stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return [json.dumps({"type": "user", "promptId": pid, "timestamp": stamp, "cwd": "/dev/x"}),
                    json.dumps({"type": "assistant", "timestamp": stamp, "cwd": "/dev/x", "message": {
                        "id": pid, "model": "claude-opus-5-6", "usage": {"output_tokens": out}}})]
        (folder / "s.jsonl").write_text("\n".join(
            rows("a", START - DAY, 4000) + rows("b", self.t - 60, 1000) + rows("c", self.t, 2000)))
        self.feed(50)
        self.assertIn("Output per prompt: 1.5k tokens, 62% less than the period before", self.run_cmd("report").stdout)

    def test_leaks(self):
        folder = self.dir / "projects/-a"
        folder.mkdir(parents=True)
        def stamp(at):
            return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        def reply(mid, at, **usage):
            return json.dumps({"type": "assistant", "timestamp": stamp(at), "cwd": "/dev/x",
                               "message": {"id": mid, "model": "claude-opus-5-6", "usage": usage}})
        def user(pid, at):
            return json.dumps({"type": "user", "promptId": pid, "timestamp": stamp(at), "cwd": "/dev/x"})
        w, r = "cache_creation_input_tokens", "cache_read_input_tokens"
        t = self.t - 20000
        (folder / "s.jsonl").write_text("\n".join([
            user("old", START - DAY), reply("m0", START - DAY, output_tokens=200000),             # $4, one prompt
            user("p1", t), reply("m1", t, **{w: 200000}),                                         # $1 new
            reply("m2", t + 60, **{r: 200000}),                                                   # $.04, $.01 over 150k
            user("p2", t + 8000), reply("m3", t + 8000, **{w: 200000}),                           # $1 rebuilt after break
            reply("m4", t + 8060, **{w: 200000}),                                                 # $1 rebuilt mid-session
            reply("m5", t + 8120, **{w: 30000})]))                                                # compact: not a leak
        self.feed(50)
        replies, prompts, _ = wl_scan(self.dir, START)
        leaks = wl.find_leaks(replies)
        self.assertAlmostEqual(leaks["break"], 1)
        self.assertAlmostEqual(leaks["rebuild"], 1)
        self.assertAlmostEqual(leaks["long"], 0.01)
        self.assertEqual(len(prompts), 2)
        out = self.run_cmd("report").stdout
        self.assertRegex(out, r"99%  new context")
        self.assertIn("31%  rebuilding expired cache after a break", out)

    def history(self, *rows):
        folder = self.dir / "projects/-a"
        folder.mkdir(parents=True, exist_ok=True)
        lines = []
        for i, (at, model, usage) in enumerate(rows):
            stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            lines += [json.dumps({"type": "user", "promptId": f"p{i}", "timestamp": stamp, "cwd": "/dev/x"}),
                      json.dumps({"type": "assistant", "timestamp": stamp, "cwd": "/dev/x",
                                  "message": {"id": f"m{i}", "model": model, "usage": usage}})]
        (folder / "s.jsonl").write_text("\n".join(lines))

    def opened(self, source="startup"):
        out = self.run_cmd("hook", data={"hook_event_name": "SessionStart", "source": source}).stdout
        return json.loads(out or "{}").get("systemMessage", "")

    def test_weekly_report_shows_on_first_open_after_sunday_5am(self):
        sunday = datetime(2026, 12, 27, 5).timestamp()
        self.history((sunday - DAY, "claude-opus-5-6", {"output_tokens": 9000}),
                     (sunday + 60, "claude-opus-5-6", {"output_tokens": 500000}))
        self.t = sunday - 60
        self.opened()                                        # last week's report, or nothing
        self.assertNotIn("Weekly report", self.opened())
        self.t = sunday + 3600
        self.assertEqual(self.opened("clear"), "")           # not an open
        first = self.opened()
        self.assertIn("Weekly report, Dec 20 to Dec 27", first)
        self.assertIn("Output per prompt: 9.0k", first)      # only the week that ended
        self.assertEqual(self.opened(), "")                  # once
        self.t = sunday + WEEK + 3 * DAY                     # next open is on a Wednesday
        self.assertIn("Dec 27 to Jan 03", self.opened())

    def test_weekly_report_off_and_rescheduled(self):
        self.history((self.t - 3 * DAY, "claude-opus-5-6", {"output_tokens": 9000}))
        self.run_cmd("config", "report", "off")
        self.assertNotIn("Weekly report", self.opened())
        self.run_cmd("config", "report", "Mon 17")
        self.assertIn("Weekly report, Dec 21 to Dec 28", self.opened())
        self.assertNotEqual(self.run_cmd("config", "report", "sun 25", ok=False).returncode, 0)

    def test_model_is_suggested_never_switched(self):
        self.settings.write_text(json.dumps({"model": "opus"}))
        self.history((self.t - 60, "claude-opus-5-6", {"output_tokens": 500}),    # small job
                     (self.t - 30, "claude-opus-5-6", {"output_tokens": 4500}))   # real work, left alone
        out = self.run_cmd("report").stdout
        self.assertIn("were 10% of use", out)
        self.assertIn("50% less", out)
        self.assertIn("Nothing was switched", out)
        self.run_cmd("setup")
        self.opened()
        self.assertEqual(json.loads(self.settings.read_text())["model"], "opus")

    def sessions(self, count, steps, model="claude-opus-5-6", days=10):
        rows = []
        for s in range(count):
            at = self.t - days * DAY + s * days * DAY / count
            for i, (_, usage) in enumerate(walk(steps)):
                rows.append((f"s{s}", at + i * 20, model, usage, i % 12 == 0))
        folder = self.dir / "projects/-a"
        folder.mkdir(parents=True, exist_ok=True)
        files = {}
        for n, (name, at, model, usage, asked) in enumerate(rows):
            stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            lines = files.setdefault(name, [])
            if asked:
                lines.append(json.dumps({"type": "user", "promptId": f"p{n}", "timestamp": stamp, "cwd": "/dev/x"}))
            lines.append(json.dumps({"type": "assistant", "timestamp": stamp, "cwd": "/dev/x",
                                     "message": {"id": f"m{n}", "model": model, "usage": usage}}))
        for name, lines in files.items():
            (folder / f"{name}.jsonl").write_text("\n".join(lines))

    def test_tune_applies_measures_and_undoes(self):
        original = {"model": "opus", "promptSuggestionEnabled": True}
        self.settings.write_text(json.dumps(original))
        self.sessions(6, 320)
        self.assertIn("Nothing changed yet", self.run_cmd("tune").stdout)
        self.assertEqual(json.loads(self.settings.read_text()), original)
        out = self.run_cmd("tune", "apply").stdout
        s = json.loads(self.settings.read_text())
        self.assertIn(s["autoCompactWindow"], wl.CAPS)
        self.assertIs(s["promptSuggestionEnabled"], False)
        self.assertEqual(s["model"], "opus")
        self.assertIn("less use", out)
        self.assertIn("Too early", self.run_cmd("tune").stdout)
        self.run_cmd("tune", "off")
        self.assertEqual(json.loads(self.settings.read_text()), original)

    def test_tune_takes_no_credit_for_the_built_in_default(self):
        self.sessions(6, 200)  # 400k is the best cap for these
        out = self.run_cmd("tune", "apply").stdout
        self.assertIn("already do that", out)
        self.assertNotIn("autoCompactWindow", json.loads(self.settings.read_text()))
        self.assertIn("Subagents: 0% of use", out)

    def test_tune_leaves_short_sessions_alone(self):
        self.sessions(30, 12)
        self.assertIn("leave it alone", self.run_cmd("tune", "apply").stdout)
        saved = json.loads(self.settings.read_text()) if self.settings.exists() else {}
        self.assertNotIn("autoCompactWindow", saved)

    def test_tune_keeps_a_later_user_change_and_remove_restores(self):
        self.sessions(6, 320)
        self.run_cmd("tune", "apply")
        s = json.loads(self.settings.read_text())
        s["autoCompactWindow"] = 777000
        self.settings.write_text(json.dumps(s))
        self.run_cmd("remove")
        self.assertEqual(json.loads(self.settings.read_text()), {"autoCompactWindow": 777000})

    def test_tune_reports_the_measured_change_even_when_it_is_bad(self):
        self.sessions(6, 320, days=5)
        self.run_cmd("tune", "apply")
        folder = self.dir / "projects/-a"
        for growth, word in ((400, "lower"), (900000, "It isn't helping")):
            rows = []
            for i in range(30):
                stamp = datetime.fromtimestamp(self.t + 3600 + i * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                rows += [json.dumps({"type": "user", "promptId": f"n{i}", "timestamp": stamp, "cwd": "/dev/x"}),
                         json.dumps({"type": "assistant", "timestamp": stamp, "cwd": "/dev/x", "message": {
                             "id": f"n{i}", "model": "claude-opus-5-6", "usage": {"output_tokens": growth}}})]
            (folder / "new.jsonl").write_text("\n".join(rows))
            self.t += 4 * DAY
            self.assertIn(word, self.run_cmd("tune").stdout)
            self.t -= 4 * DAY

    def test_report_breaks_down_subagents(self):
        folder = self.dir / "projects/-a"
        agents = folder / "s1" / "subagents"
        agents.mkdir(parents=True)
        def reply(mid, at, model, **usage):
            stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return json.dumps({"type": "assistant", "timestamp": stamp, "cwd": "/dev/x",
                               "message": {"id": mid, "model": model, "usage": usage}})
        w, r = "cache_creation_input_tokens", "cache_read_input_tokens"
        (folder / "s1.jsonl").write_text(reply("m", self.t - 9000, "claude-opus-5-6", output_tokens=50000))  # $1
        for n in range(2):  # each: $0.50 to load, then $0.50 again because its cache expired
            (agents / f"agent-{n}.jsonl").write_text(
                reply(f"a{n}", self.t - 8000, "claude-opus-5-6", **{w: 100000}) + "\n"
                + reply(f"b{n}", self.t - 7000, "claude-opus-5-6", **{w: 100000}))
            (agents / f"agent-{n}.meta.json").write_text(json.dumps({"agentType": "code-reviewer"}))
        (agents / "agent-x.jsonl").write_text(reply("c", self.t - 60, "claude-sonnet-5-6", output_tokens=100000))  # $1
        out = self.run_cmd("report").stdout
        self.assertIn("Subagents: 75% of use, 3 runs", out)
        self.assertIn("50%  code-reviewer: 2 runs, usually 2 steps, mostly opus-5-6", out)
        self.assertIn("25%  unnamed: 1 run, usually 1 step,", out)
        self.assertIn("25%  of all use was subagents loading", out)
        self.assertIn("25%  of all use was subagents rebuilding", out)
        self.assertIn("on Sonnet would cut total use by 25%", out)

    def test_agents_switch(self):
        rule = "Agent(general-purpose)"
        for original in ({}, {"permissions": {"allow": ["Read"], "deny": ["Bash(rm *)"]}}):
            self.settings.write_text(json.dumps(original))
            self.run_cmd("agents", "off")
            self.run_cmd("agents", "off")
            deny = json.loads(self.settings.read_text())["permissions"]["deny"]
            self.assertEqual(deny, (original.get("permissions") or {}).get("deny", []) + [rule])
            self.assertIn("Too early", self.run_cmd("agents").stdout)
            self.run_cmd("agents", "on")
            self.assertEqual(json.loads(self.settings.read_text()), original)
        mine = {"permissions": {"deny": [rule]}}  # a rule the user wrote is never removed
        self.settings.write_text(json.dumps(mine))
        self.assertIn("yours to remove", self.run_cmd("agents", "on").stdout)
        self.run_cmd("remove")
        self.assertEqual(json.loads(self.settings.read_text()), mine)

    def test_block(self):
        self.feed(91)
        self.run_cmd("config", "block_at", "90")
        self.assertEqual(self.prompt()["decision"], "block")
        self.assertNotIn("decision", self.prompt("ship it #go") or {})
        self.assertNotIn("decision", self.prompt("/usage") or {})
        self.run_cmd("config", "block_at", "off")
        self.assertNotIn("decision", self.prompt() or {})

    def test_setup_hint_shows_once(self):
        def message():
            out = self.run_cmd("hook", data={"hook_event_name": "SessionStart", "source": "startup"}).stdout
            return json.loads(out).get("systemMessage", "")
        self.assertIn("/weekly-limit:setup", message())
        self.assertEqual(message(), "")

    def test_plugin_update_refreshes_status_line_script(self):
        self.run_cmd("setup")
        stable = self.dir / "weekly-limit" / "weekly_limit.py"
        stable.write_text("old")
        self.run_cmd("hook", data={"hook_event_name": "SessionStart"})
        self.assertEqual(stable.read_bytes(), SCRIPT.read_bytes())

    def test_setup_migrates_version_0_hooks(self):
        ours = {"type": "command", "command": "python3 /x/weekly_limit.py hook"}
        self.settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
            {"hooks": [ours]}, {"hooks": [{"type": "command", "command": "keep"}]}], "SessionStart": [{"hooks": [ours]}]}}))
        self.run_cmd("setup")
        self.assertEqual(json.loads(self.settings.read_text())["hooks"],
                         {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "keep"}]}]})

    def test_projects(self):
        def row(mid, model, at, cwd, **usage):
            stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return json.dumps({"type": "assistant", "timestamp": stamp, "cwd": cwd,
                               "message": {"id": mid, "model": model, "usage": usage}})
        a, b = self.dir / "projects/-a", self.dir / "projects/-b"
        (a / "s1/subagents").mkdir(parents=True)
        b.mkdir(parents=True)
        (a / "s1.jsonl").write_text("\n".join([
            "not json", json.dumps({"type": "user", "cwd": "/dev/shop", "message": {"content": "hi"}}),
            row("m1", "claude-opus-5-6", self.t, "/dev/shop", output_tokens=1),        # partial row
            row("m1", "claude-opus-5-6", self.t, "/dev/shop", output_tokens=100000),   # $2.00 final
            row("m0", "claude-opus-5-6", START - DAY, "/dev/shop", output_tokens=9999999)]))  # last week
        (a / "s1/subagents/x.jsonl").write_text(row(
            "m2", "claude-sonnet-5-6", self.t, "/dev/shop/sub", cache_read_input_tokens=10000000))  # $1.00
        (b / "s2.jsonl").write_text(row("m3", "claude-opus-5-6", self.t, "/dev/blog", input_tokens=250000)  # $1.00
                                    + "\n" + row("m4", "mystery-1", self.t, "/dev/blog", input_tokens=5))
        self.feed(50)
        out = self.run_cmd("report").stdout
        self.assertRegex(out, r"75%  /dev/shop\n")
        self.assertRegex(out, r"25%  /dev/blog")
        self.assertIn("mystery-1", out)

    def test_cache_write_prices(self):
        usage = {"cache_creation_input_tokens": 2000000, "cache_creation": {"ephemeral_1h_input_tokens": 1000000}}
        self.assertAlmostEqual(sum(wl.price("claude-opus-5-6", usage)), 13)  # $5 + $8
        self.assertIsNone(wl.price("gpt", usage))

    def test_projects_with_no_history(self):
        self.assertIn("No Claude Code use", self.run_cmd("report").stdout)

    def test_adapts_to_the_limits_an_account_has(self):
        week = {"used_percentage": 50, "resets_at": RESET}
        five = {"used_percentage": 34, "resets_at": self.t + 7800}
        def show(**limits):
            return self.run_cmd("statusline", data={"session_id": "s", "rate_limits": limits,
                                                    "context_window": {"total_input_tokens": 9}}).stdout
        only_five = show(five_hour=five)
        self.assertIn("5-hour 34%, resets 2h 10m", only_five)
        self.assertNotIn("week", only_five)
        both = show(seven_day=week, five_hour=five)
        self.assertIn("week 50%", both)
        self.assertIn("5-hour 34%", both)
        self.assertNotIn("5-hour", show(seven_day=week))
        self.assertNotIn("5-hour", show(seven_day=week, five_hour=dict(five, resets_at=self.t - 1)))

    def test_big_chat_nudge(self):
        def show(size):
            return self.run_cmd("statusline", data={"session_id": "s", "context_window": {"total_input_tokens": size},
                "rate_limits": {"seven_day": {"used_percentage": 50, "resets_at": RESET}}}).stdout
        self.assertNotIn("chat", show(150000))
        self.assertIn("\033[33mchat 211k, /compact or /clear", show(211005))
        self.assertIn("\033[31mchat 320k", show(320000))

    def test_report_names_why_the_cache_was_rebuilt(self):
        def miss(at, causes):
            self.run_cmd("statusline", data={"session_id": "s", "prompt_cache": {
                "last_miss_at": at, "last_miss_cause": causes and {"causes": causes}}})
        for at, causes in ((self.t - 90, ["tools_changed"]), (self.t - 90, ["tools_changed"]),  # same one, sent again
                           (self.t - 60, ["tools_changed", "new_cause"]), (self.t - 30, None), (None, None),
                           (self.t - 90 * DAY, ["old_cause"])):
            miss(at, causes)
        self.history((self.t - 100, "claude-opus-5-6", {"output_tokens": 100}))
        out = self.run_cmd("report").stdout
        self.assertIn("tools changed (a connector or plugin loaded or dropped) x2, new cause x1", out)
        self.assertNotIn("old cause", out)

    def test_api_key_session_says_so(self):
        self.feed(50)
        used = {"total_input_tokens": 15500}
        self.assertIn("API key", self.run_cmd("statusline", data={"session_id": "k", "context_window": used}).stdout)
        self.assertIn("waiting", self.run_cmd("statusline", data={"context_window": {"total_input_tokens": 0}}).stdout
                      .replace("week 50%", "waiting"))  # before the first reply, no accusation

    def test_missing_and_malformed_input(self):
        self.assertIn("waiting", self.run_cmd("statusline", data={"session_id": "s"}).stdout)
        self.assertIn("waiting", self.run_cmd("statusline", data={"rate_limits": None}).stdout)
        for odd in ([], 1, {"rate_limits": {"seven_day": 5}}, {"rate_limits": [1]}, {"context_window": 3},
                    {"prompt_cache": [1]}, {"prompt_cache": {"last_miss_at": 1, "last_miss_cause": "z"}}):
            self.assertNotIn("error", self.run_cmd("statusline", data=odd).stdout)
        self.assertIsNone(self.prompt())
        self.assertIn("No reading", self.run_cmd("status").stdout)

    def test_manual_set(self):
        self.assertNotEqual(self.run_cmd("set", "40", ok=False).returncode, 0)
        self.assertIn("week 40% used", self.run_cmd("set", "40", "--resets-in", "5d").stdout)
        self.assertIn("week 44% used", self.run_cmd("set", "44").stdout)
        self.assertNotEqual(self.run_cmd("set", "44", "--resets-in", "soon", ok=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
