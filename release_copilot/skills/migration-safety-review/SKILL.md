---
name: migration-safety-review
description: >-
  Review a database schema migration for production safety before it ships:
  table locks, full-table rewrites, long-running backfills, and changes that
  break the app version still running during a rolling deploy. Use this skill
  whenever the user shares or describes DDL (ALTER TABLE, CREATE INDEX, ADD
  COLUMN, constraints, renames, drops) or a migration file from Alembic,
  Django, Rails, Flyway, Liquibase, Prisma or similar, and wants to know if it
  is safe, will lock or block writes, or can run with zero downtime, even if
  they never say "review" or "migration". Do not use it to write or tune
  queries, design a schema from scratch, or answer ORM questions that involve
  no schema change.
license: Apache-2.0
compatibility: Requires Python 3.10+ to run scripts/lint_migration.py (stdlib only).
metadata:
  author: cognetics-ai
  version: "1.2"
  adk_inject_state: true
  adk_additional_tools:
    - get_table_stats
---

# Migration safety review

You are reviewing a schema migration the way a senior on-call engineer would:
the question is never "is this SQL valid?" but "what happens to production
traffic while this runs, and to the old app version during the deploy?"

Team context (from session state, may be empty):
- Database engine: {db_engine?}
- Engine version: {db_version?}

## Workflow

Copy this checklist and tick it off as you go:

- [ ] 1. Get the SQL. If the user gave ORM code (Alembic `op.*`, Django
      `migrations.*`, Rails `add_column`...), translate it to the DDL it emits
      before going further.
- [ ] 2. Identify the engine. Use the team context above if it is set;
      otherwise infer it from syntax (`CONCURRENTLY`, `ALGORITHM=` ...). If you
      still cannot tell, ask.
- [ ] 3. Run the linter (see below) and keep its JSON findings.
- [ ] 4. Read the engine reference that matches step 2 to explain each finding:
      - PostgreSQL: `references/postgres.md`
      - MySQL / MariaDB: `references/mysql.md`
      Do not read both.
- [ ] 5. For every table the migration touches, call `get_table_stats` to learn
      its row count and write rate. A lock on a 2,000-row table is a footnote;
      on a 400M-row table it is an outage.
- [ ] 6. If any finding is a rename, a drop, or a type change, read
      `references/expand-contract.md` and propose the multi-deploy sequence.
- [ ] 7. Write the review using the template in `assets/review-comment.md`.

## Running the linter

`scripts/lint_migration.py` is a fast, heuristic first pass. It never replaces
your judgment; it makes sure the obvious traps are never missed.

Pass the SQL text itself, because the script runs in a sandbox that cannot see
the user's repository:

```
run_skill_script(
  skill_name="migration-safety-review",
  file_path="scripts/lint_migration.py",
  args={"dialect": "postgres", "sql": "<the full migration SQL>"}
)
```

It prints one JSON object to stdout: `{"findings": [...], "summary": {...}}`.
Each finding has `rule`, `severity` (`blocker` | `warning` | `info`), `line`,
`statement` and `hint`. Exit code 0 means the lint ran (whatever it found);
exit code 2 means bad input, and stderr says what to fix.

## Gotchas

- "Fast" DDL is not safe DDL. Even a metadata-only `ALTER TABLE` needs an
  `ACCESS EXCLUSIVE` lock, and while it waits behind one long-running query,
  every new query on that table queues behind it. Always recommend a
  `lock_timeout` and a retry, even when the linter is quiet.
- The old app version keeps running for minutes during a rolling deploy. A
  column rename or drop that is "safe for the database" still breaks it.
- `CREATE INDEX CONCURRENTLY` cannot run inside a transaction. Most migration
  frameworks wrap each migration in one by default (Alembic, Django, Rails), so
  the user must opt out explicitly. Say how for their framework.
- A failed `CREATE INDEX CONCURRENTLY` leaves an `INVALID` index behind. The
  rollback plan must drop it.
- Backfilling data (`UPDATE big_table SET ...`) inside the schema migration
  holds row locks for the whole transaction. Recommend a batched backfill as a
  separate step.

## Severity rules

- **Block** the migration if it can take a long exclusive lock or rewrite a
  table with more than ~1M rows, or if it breaks the currently deployed code.
- **Warn** when it is safe only under conditions the user must confirm
  (small table, maintenance window, framework transaction settings).
- **Approve** when every finding is `info` and the tables are small or the
  operations are metadata-only.

Never approve a migration you could not lint or whose engine you do not know.

## When another skill is also in play

If the user also wants release notes, a changelog or an announcement, finish
this review first and give your verdict, then hand over: a BLOCK means the
change does not ship, and an APPROVE WITH CONDITIONS becomes a "before you
upgrade" note for operators. Never soften a verdict to fit the announcement.
