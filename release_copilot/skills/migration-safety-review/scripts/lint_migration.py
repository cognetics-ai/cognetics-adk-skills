#!/usr/bin/env python3
"""Heuristic safety linter for SQL schema migrations.

Usage:
  python3 scripts/lint_migration.py --dialect postgres --sql "ALTER TABLE ..."
  python3 scripts/lint_migration.py --dialect mysql --sql-file migration.sql
  cat migration.sql | python3 scripts/lint_migration.py --dialect postgres --sql -

Options:
  --dialect {postgres,mysql}  Target engine (required).
  --sql TEXT                  Migration SQL, or "-" to read stdin.
  --sql-file PATH             Read the migration SQL from a file instead.
  --max-findings N            Cap the findings printed (default 50).

Output: one JSON object on stdout:
  {"findings": [{"rule", "severity", "line", "statement", "hint"}, ...],
   "summary": {"blocker": n, "warning": n, "info": n, "statements": n,
               "truncated": bool}}

Exit codes:
  0  lint ran (whether or not it found problems)
  2  bad input (message on stderr says what to fix)

Rules live in assets/lint-rules.json, so they can be tuned without touching
this file. Stdlib only, no network, never prompts.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

RULES_PATH = (
    pathlib.Path(__file__).resolve().parent.parent / "assets" / "lint-rules.json"
)
DIALECTS = ("postgres", "mysql")
_FLAGS = re.IGNORECASE | re.DOTALL


def _strip_comments(sql: str) -> str:
  """Blanks out comments but keeps newlines, so line numbers stay correct."""
  sql = re.sub(r"--[^\n]*", "", sql)
  return re.sub(
      r"/\*.*?\*/", lambda m: "\n" * m.group().count("\n"), sql, flags=re.DOTALL
  )


def _split_statements(sql: str) -> list[tuple[int, str]]:
  """Splits on semicolons; returns (1-based start line, statement) pairs."""
  statements = []
  line = 1
  for chunk in sql.split(";"):
    stripped = chunk.strip()
    if stripped:
      leading = chunk[: len(chunk) - len(chunk.lstrip())]
      statements.append((line + leading.count("\n"), stripped))
    line += chunk.count("\n")
  return statements


def lint(sql: str, dialect: str, rules: list[dict]) -> list[dict]:
  clean = _strip_comments(sql)
  statements = _split_statements(clean)
  findings = []
  for rule in rules:
    if dialect not in rule["dialects"]:
      continue
    if rule["scope"] == "file":
      if statements and not re.search(rule["absent"], clean, _FLAGS):
        findings.append({
            "rule": rule["id"],
            "severity": rule["severity"],
            "line": 1,
            "statement": None,
            "hint": rule["hint"],
        })
      continue
    for line, stmt in statements:
      if not re.search(rule["pattern"], stmt, _FLAGS | re.MULTILINE):
        continue
      if rule.get("unless") and re.search(rule["unless"], stmt, _FLAGS):
        continue
      findings.append({
          "rule": rule["id"],
          "severity": rule["severity"],
          "line": line,
          "statement": " ".join(stmt.split())[:200],
          "hint": rule["hint"],
      })
  order = {"blocker": 0, "warning": 1, "info": 2}
  findings.sort(key=lambda f: (order[f["severity"]], f["line"]))
  return findings


def _fail(message: str) -> None:
  print(f"Error: {message}", file=sys.stderr)
  sys.exit(2)


def main(argv: list[str] | None = None) -> None:
  parser = argparse.ArgumentParser(
      description="Heuristic safety linter for SQL schema migrations.",
      epilog="Exit codes: 0 = lint ran, 2 = bad input.",
      # The caller is a model: don't let "--sq" silently mean "--sql".
      allow_abbrev=False,
  )
  parser.add_argument("--dialect", choices=DIALECTS, required=True)
  source = parser.add_mutually_exclusive_group(required=True)
  source.add_argument("--sql", help='Migration SQL, or "-" for stdin.')
  source.add_argument("--sql-file", help="Path to a .sql file.")
  parser.add_argument("--max-findings", type=int, default=50)
  args = parser.parse_args(argv)

  if args.sql_file:
    path = pathlib.Path(args.sql_file)
    if not path.is_file():
      _fail(
          f"--sql-file {args.sql_file!r} not found. This script runs in a"
          " sandbox holding only the skill folder; pass the SQL text with"
          " --sql instead."
      )
    sql = path.read_text(encoding="utf-8")
  elif args.sql == "-":
    sql = sys.stdin.read()
  else:
    sql = args.sql

  if not sql.strip():
    _fail("the migration SQL is empty. Pass it with --sql.")

  try:
    rules = json.loads(RULES_PATH.read_text(encoding="utf-8"))["rules"]
  except (OSError, ValueError, KeyError) as e:
    _fail(f"could not read rules from {RULES_PATH}: {e}")

  findings = lint(sql, args.dialect, rules)
  summary = {s: 0 for s in ("blocker", "warning", "info")}
  for f in findings:
    summary[f["severity"]] += 1
  summary["statements"] = len(_split_statements(_strip_comments(sql)))
  summary["truncated"] = len(findings) > args.max_findings
  print(
      json.dumps(
          {"findings": findings[: args.max_findings], "summary": summary},
          indent=2,
      )
  )


if __name__ == "__main__":
  main()
