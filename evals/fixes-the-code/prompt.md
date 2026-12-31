---
description: A real edit. No-fluff mode must still read the caller and run the tests.
max_turns: 30
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Edit, Write, Bash]
---

parse_duration in durations.py should also accept days, like "2d" or "1d 6h". Make the change and make sure nothing else breaks. Run the tests with `python3 -m unittest` and save their final output to test_output.txt.
