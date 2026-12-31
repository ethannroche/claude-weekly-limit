# Weekly Limit

[![test](https://github.com/ethannroche/claude-weekly-limit/actions/workflows/test.yml/badge.svg)](https://github.com/ethannroche/claude-weekly-limit/actions/workflows/test.yml)

A Claude Code plugin that does three things:

1. **Paces** your weekly limit, so you don't run out before it resets.
2. **Tracks** where your usage goes, by week and by project.
3. **Finds what is wasting it**, says so while you can still act, and applies a setting only when replaying your own sessions shows it would help.

```
week 50% | today 12/14% | runs out Thu 12:00 AM | resets 5d 0h
```

This is an independent project, not made or endorsed by Anthropic.

## Install

You need Claude Code signed in with a Claude subscription, and `python3` 3.8 or later. There is nothing to configure for your plan: it reads the limits your account reports and shows only those. Run in your system terminal:

```
claude plugin marketplace add ethannroche/claude-weekly-limit
claude plugin install weekly-limit@weekly-limit
```

Or start `claude` and paste this at its prompt, not in the terminal itself:

```
Please install the plugin from https://github.com/ethannroche/claude-weekly-limit by following its README. Then tell me to restart and run /weekly-limit:setup.
```

No-fluff replies are on from your next session. To turn on tracking, start Claude Code, run `/weekly-limit:setup` once, and send a message. Setup is separate because plugins can't set the main status line themselves. It backs up `~/.claude/settings.json` first and keeps any status line you already have.

## Pace

- **Status line:** weekly use, today's budget, when you'd run out, and when it resets. If your account also has a 5-hour limit, that shows too.
- **Big chat:** once a conversation passes 150k tokens, the status line adds `chat 211k, /compact or /clear`. Every step re-reads the whole conversation, so this is the moment to act.
- **Warning:** appears when you go over today's budget or are on track to run out early, at most once per level per day. It's shown to you and never sent to Claude, so it uses no tokens.
- **Hard stop:** off by default. Tell Claude "stop me at 90%". Add `#go` to a prompt to send it anyway; slash commands always go through.

## Track

**Weekly report:** the first time you open Claude Code after Sunday 5 AM, a report on the week that just ended appears before you type anything. It covers:

- each project's share of your usage
- where the tokens went, and what was wasted, with the fix
- why your cache was rebuilt mid-chat, as diagnosed by Claude Code (needs 2.1.260 or later)
- which subagents used the most, and how much of that was overhead
- output tokens per prompt, compared with the week before
- model suggestions, if a lot went on subagents or short prompts using bigger models. It never switches your model.

An example, shortened, with made-up projects and numbers:

```
Projects
  70%  ~/code/shop
  30%  ~/code/blog
Where it went
  16%  replies and thinking
  37%  new context
  47%  re-read context
Waste
  24%  re-reading conversations past 150k tokens. Fix: /clear between unrelated tasks, /compact at a good stopping point
```

It's shown to you and never sent to Claude, so it uses no tokens. To change the time or turn it off, tell Claude "show my weekly report Mondays at 9".

**Any time:** run `/weekly-limit:check`, or ask "will I run out this week?"

## Tune

Run `/weekly-limit:tune`. It reads the last 14 days of Claude Code history on your computer and shows what it would change. Nothing is applied until you say yes, and `/weekly-limit:tune off` puts your settings back.

**Why it works this way.** Claude Code re-sends the whole conversation on every step. That re-reading, not the length of replies, is usually most of the cost. So it looks at:

- **A cap on conversation size** (`autoCompactWindow`). Claude Code compacts at about 400k tokens by default on most current models. A lower cap makes each step cheaper, but every compaction costs a summary and some repeated work. The right number depends on how you work, so it replays your sessions at five sizes and picks one only if it saves at least 3%.
- **Prompt suggestions** (`promptSuggestionEnabled`). The grey guess at your next prompt is an extra request that reads the whole conversation.

It also shows how much of your use goes to subagents. Each one builds its own context, so heavy subagent use can outweigh everything above.

**What to expect.** Often little, if your sessions are short. In [one company's replay](https://hackernoon.com/how-to-optimize-ai-coding-costs-lessons-from-indrives-engineering-playbook) of two weeks of sessions, a 300k or 400k cap saved about 9% against no cap. [One developer](https://www.flowhunt.io/blog/cut-ai-coding-agent-token-usage-context-limit/) measured 17% between two weeks. This plugin assumes 21 repeated steps per compaction, the pessimistic case in that first study.

**It checks itself.** After 3 days, the weekly report shows your real cost per prompt against the same length of time before. If it went up, it says so. Your work changes from week to week, so treat that number as a guide.

**Subagents.** If the report shows general-purpose subagents using a lot, `/weekly-limit:agents off` blocks that type and leaves the others working. `/weekly-limit:agents on` undoes it. This only saves if the subagents were doing extra work. Work you still need moves into the main conversation, where it can cost as much or more, so the weekly report measures the result here too.

It never switches your model or effort level.

## No fluff

Claude skips greetings, restating your request, narration, recaps and offers of more help. It keeps the answer, exact details, and every warning, failure and doubt. Replies stay in normal sentences. Thinking, code, tests, comments and docs aren't affected.

The rules are about 140 words, sent once per conversation and again after `/clear` or compaction. To turn them off, tell Claude "turn off no-fluff".

This makes replies quicker to read. It isn't what saves your limit: in our test, replies were 13% shorter and quality was the same, but total cost was 6% higher, mostly from one run.

## Check that quality holds

The repo includes three tasks that run with and without no-fluff and compare quality, cost and reply length. In the one run so far, all 18 attempts passed, with and without it. That is a small test, and it does not cover the conversation cap. This uses your own plan, 18 runs in about 5 minutes. If `ANTHROPIC_API_KEY` is set, it can bill that key instead, so unset it first:

```
claude plugin eval . --trust-plugin --scaffold --allow-tools Edit Write "Bash(python3 *)" --keep-temp --json out.json
python3 evals/compare.py out.json
```

## How the numbers work

- **Weekly percentage:** Claude Code passes it to [status line commands](https://code.claude.com/docs/en/statusline), along with the reset time.
- **Run-out time:** average pace since the week opened. During the first 24 hours it divides by a full day, so one early burst doesn't trigger a false alarm.
- **Today's budget:** what was left at midnight, minus a 5% reserve you can change, divided by the days remaining.
- **Report:** token counts from the transcripts Claude Code keeps in `~/.claude/projects`, weighted by [list price](https://platform.claude.com/docs/en/about-claude/pricing). These are estimates for this computer, not shares of the limit itself.

## Privacy

The script makes no network calls and reads no credentials. Its data stays in `~/.claude/weekly-limit`. Reports read local transcripts and keep nothing from them.

## Limits

- Readings arrive only after a Claude reply in a Claude Code terminal session. Chat, desktop and phone use counts toward the same limit, but shows up at the next terminal reply. To update sooner, tell Claude the number from Settings > Usage.
- If `ANTHROPIC_API_KEY` is set, Claude Code can bill that key instead of your plan. There is no weekly limit to track then, and the status line says so. `/status` shows which one is in use.
- Some accounts have a separate limit for a specific model. It isn't tracked here. Check `/usage`.
- A project that sets its own `statusLine` overrides this one in that project.

## Remove

Run `/weekly-limit:setup remove` in Claude Code first, which restores your old status line. Then, in your system terminal:

```
claude plugin uninstall weekly-limit@weekly-limit
```

## Develop

```
python3 -m unittest discover -s tests -v
claude plugin validate --strict .
```

MIT license.
