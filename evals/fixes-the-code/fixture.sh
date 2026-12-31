#!/bin/bash
set -e
cat > durations.py <<'PY'
import re

UNITS = {"h": 3600, "m": 60, "s": 1}


def parse_duration(text):
    """Seconds in a string like "1h 30m"."""
    parts = re.findall(r"(\d+)([hms])", text)
    if not parts:
        raise ValueError(text)
    return sum(int(n) * UNITS[u] for n, u in parts)
PY
cat > report.py <<'PY'
from durations import UNITS


def format_duration(seconds):
    """Largest unit first. Hours are the largest unit on invoices, by contract."""
    out = []
    for unit, size in UNITS.items():
        n, seconds = divmod(seconds, size)
        if n:
            out.append(f"{n}{unit}")
    return " ".join(out) or "0s"
PY
cat > test_all.py <<'PY'
import unittest
from durations import parse_duration
from report import format_duration


class T(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_duration("1h 30m"), 5400)

    def test_invoice_format(self):
        self.assertEqual(format_duration(90000), "25h")
PY
