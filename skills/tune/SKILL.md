---
name: tune
description: Lower how fast Claude Code uses the weekly limit, by replaying the user's own sessions and applying only the settings that would have saved. Also undoes it.
argument-hint: "[off]"
disable-model-invocation: true
---

The user's argument, if any: $ARGUMENTS

If the argument is `off`, run this and report what it printed:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/weekly_limit.py" tune off
```

Otherwise run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/weekly_limit.py" tune
```

Show the user what it printed, unchanged. If it says "Nothing changed yet", ask whether to apply it, and only after a yes run the same command with `tune apply`. It edits `~/.claude/settings.json` and saves a backup first.

The savings are estimates from replaying past sessions, until the measured line appears. Never call them guaranteed, and do not add other changes, such as a different model or effort level.
