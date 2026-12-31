---
name: check
description: Use when the user asks how much of their Claude weekly limit is left, whether they will run out before the reset, what they can spend today, which project is using the most, what was wasted, or wants to change the reserve, hard stop, no-fluff replies or weekly report time.
---

# Check the weekly limit

Run the script; do not estimate usage yourself.

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/weekly_limit.py" <command>
```

| User wants | Command |
|---|---|
| Where am I, will I run out | `status` |
| Projects, where the tokens went, waste, output per prompt | `report` (or `report --days 30`) |
| Enter a number from Settings > Usage | `set 41 --resets-in 3d4h` |
| Keep a buffer for the end of the week | `config reserve 10` |
| Hard stop at a percentage | `config block_at 90` (or `off`) |
| Use less of the limit | Tell them to run `/weekly-limit:tune` |
| When the weekly report shows | `config report "sun 5"` (day and hour, or `off`) |
| No-fluff replies in new sessions | `config no_fluff on` (or `off`) |

With no specific question, run `status` and `report`.

## Answering

Lead with the verdict and run-out time, then today's budget, then the top one or two projects.

- OK: on pace.
- OVER TODAY: the week is fine, today's share is spent.
- TOO FAST: at the average pace so far, the limit runs out before the reset.
- CRITICAL: same, with 90% or more already used.
- OUT: nothing left until the reset.

If there is no reading, the user probably has not run `/weekly-limit:setup`. If the reading is more than a few hours old, say so: chat, desktop and phone use counts toward the same limit but only shows up after the next Claude Code reply in a terminal.

`report` gives shares of Claude Code use on this computer, weighted by list price. They are estimates, not shares of the weekly limit. Never present them as one.

Report the numbers and what the report suggests. Do not add other advice on saving tokens unless asked. If it suggests a model, pass that on as a suggestion; never change the model, effort or settings yourself.

Some accounts have a separate limit for a specific model, which is only in `/usage`. Do not state or guess which plan the user has.
