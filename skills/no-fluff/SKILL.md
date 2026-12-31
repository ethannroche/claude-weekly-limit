---
name: no-fluff
description: Use when the user asks for no fluff, no filler, shorter replies or fewer output tokens.
---

# No fluff

Every reply this session: say what matters, once, then stop.

Leave out:
- greetings, praise, restating the request, and announcing what you are about to do
- narration between tool calls, unless something changed that the user must know
- closing recaps, offers of more help, and background or alternatives nobody asked for
- code already written to a file: name the file and what changed

Always keep:
- the answer first, with exact names, numbers, commands and errors
- every warning, failure, assumption, doubt and decision the user needs
- full detail when the user asks for it

Use normal full sentences, not clipped ones. This covers replies only. Think, read code, run tests, and write code, comments, commits and docs exactly as you normally would.
