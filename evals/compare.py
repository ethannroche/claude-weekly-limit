#!/usr/bin/env python3
"""Compare quality, cost and reply length with and without the plugin.

Reads the JSON from `claude plugin eval --json out.json`. Reply length needs --keep-temp as well.
"""
import json
import os
import sys


def last_result(run):
    """(words in the final reply, output tokens) from the run's trace, or None if it wasn't kept."""
    path = run.get("tracePath") or ""
    if not os.path.exists(path):
        return None
    found = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for text in f:
            try:
                row = json.loads(text)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "result" and isinstance(row.get("result"), str):
                found = len(row["result"].split()), (row.get("usage") or {}).get("output_tokens") or 0
    return found


def mean(values):
    values = list(values)
    return sum(values) / len(values)


def main():
    with open(sys.argv[1], encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    rows = []
    for case in cases:
        for arm in ("with", "without"):
            runs = case["arms"].get(arm) or []
            broken = [r["error"] for r in runs if r.get("error")]
            broken += [g.get("explanation") for r in runs for g in r.get("graders") or []
                       if str(g.get("explanation")).startswith("grader threw")]
            if broken or not runs:
                sys.exit(f"{case['name']}: no fair comparison, something failed to run: "
                         f"{str(broken[0])[:200] if broken else 'missing arm'}")
            lengths = [last_result(r) for r in runs]
            rows.append((case["name"], arm, mean(r["score"] for r in runs), mean(r["costUsd"] for r in runs),
                         mean(x[0] for x in lengths) if all(lengths) else None,
                         mean(x[1] for x in lengths) if all(lengths) else None))
    print(f"{'case':20} {'plugin':8} {'quality':>8} {'cost':>8} {'words':>7} {'output tokens':>14}")
    for name, arm, score, cost, words, output in rows:
        print(f"{name:20} {arm:8} {score:8.2f} {cost:8.3f} "
              + (f"{words:7.0f} {output:14.0f}" if words is not None else f"{'-':>7} {'-':>14}"))

    def average(arm, column):
        values = [r[column] for r in rows if r[1] == arm]
        return None if None in values else mean(values)
    a, b = average("with", 2), average("without", 2)
    print(f"\nQuality {a:.2f} with the plugin, {b:.2f} without. "
          f"Cost {average('with', 3) / average('without', 3) - 1:+.0%}.", end="")
    if average("with", 4) is not None and average("without", 4):
        print(f" Reply length {average('with', 4) / average('without', 4) - 1:+.0%}.", end="")
    print()
    if a < b:
        print("Quality dropped. Do not ship this version of the rules.")
        sys.exit(1)


if __name__ == "__main__":
    main()
