---
name: setup
description: Turn on weekly limit tracking in the status line, or remove it.
argument-hint: "[remove]"
disable-model-invocation: true
---

The user's argument, if any: $ARGUMENTS

If the argument is `remove`, run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/weekly_limit.py" remove
```

Otherwise run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/weekly_limit.py" setup
```

It edits `~/.claude/settings.json` and saves a backup first. Tell the user what it printed in one or two sentences. If it fails, show the error and change nothing by hand.
