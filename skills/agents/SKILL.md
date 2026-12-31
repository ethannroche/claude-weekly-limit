---
name: agents
description: Block or allow general-purpose subagents, and see whether blocking them lowered use.
argument-hint: "[off|on]"
disable-model-invocation: true
---

The user's argument, if any: $ARGUMENTS

Run this, adding `off` or `on` only if that was the user's argument:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/weekly_limit.py" agents
```

`off` and `on` edit `~/.claude/settings.json` and save a backup first. Tell the user what it printed.
