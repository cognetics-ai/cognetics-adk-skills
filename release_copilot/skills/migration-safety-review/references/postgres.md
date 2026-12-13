# PostgreSQL: what each DDL really locks

Read this when the migration targets PostgreSQL. Use the linter's `rule` value
to jump to the matching section.

## Lock levels you need to know

| Lock | Taken by | Blocks |
|------|----------|--------|
| `ACCESS EXCLUSIVE` | most `ALTER TABLE`, `DROP`, `TRUNCATE`, `VACUUM FULL` | everything, reads included |
| `SHARE` | `CREATE INDEX` (non-concurrent) | INSERT / UPDATE / DELETE |
| `SHARE UPDATE EXCLUSIVE` | `CREATE INDEX CONCURRENTLY`, `VALIDATE CONSTRAINT` | other DDL and vacuum only |

## pg-lock-timeout-missing

Every migration session should start with:

```sql
SET lock_timeout = '5s';
SET statement_timeout = '15min';
```

If the lock is not granted in 5 s the statement fails instead of queueing
traffic behind it. Retry the migration later, ideally with backoff.

## pg-index-not-concurrent

`CREATE INDEX` holds `SHARE` on the table for the whole build: writes stop.
Use `CREATE INDEX CONCURRENTLY` (and `DROP INDEX CONCURRENTLY`). It takes
longer, cannot run in a transaction block, and leaves an `INVALID` index if it
fails, which must be dropped before retrying.

Framework opt-outs:
- Alembic: run it in `with op.get_context().autocommit_block():`
- Django: `atomic = False` on the migration and `AddIndexConcurrently`
- Rails: `disable_ddl_transaction!` and `algorithm: :concurrently`

## pg-add-column-volatile-default

Since PostgreSQL 11, `ADD COLUMN ... DEFAULT <constant>` is metadata-only.
A **volatile** default (`now()`, `gen_random_uuid()`, `random()`,
`clock_timestamp()`) still rewrites the whole table under `ACCESS EXCLUSIVE`.
Fix: add the column with no default (or a constant), then backfill in batches.

## pg-set-not-null

`ALTER COLUMN ... SET NOT NULL` scans the full table under `ACCESS EXCLUSIVE`.
On PostgreSQL 12+ the scan is skipped if a valid `CHECK (col IS NOT NULL)`
already exists:

```sql
ALTER TABLE t ADD CONSTRAINT t_col_not_null CHECK (col IS NOT NULL) NOT VALID;
ALTER TABLE t VALIDATE CONSTRAINT t_col_not_null;   -- SHARE UPDATE EXCLUSIVE
ALTER TABLE t ALTER COLUMN col SET NOT NULL;        -- instant, uses the check
ALTER TABLE t DROP CONSTRAINT t_col_not_null;
```

## pg-constraint-not-valid-missing

Adding a `FOREIGN KEY` or `CHECK` validates every existing row while holding a
lock that blocks writes. Add it `NOT VALID` first, then
`VALIDATE CONSTRAINT` in a separate statement (ideally a separate migration).

## pg-alter-column-type

Most type changes rewrite the table and every index on it under
`ACCESS EXCLUSIVE`. Exceptions that are metadata-only: increasing a `varchar(n)`
limit, `varchar(n)` to `text`, and `numeric(p,s)` to unconstrained `numeric`.
Anything else on a large table: use expand/contract (new column, dual write,
backfill, switch reads, drop old).

## pg-rename / pg-drop-column / pg-drop-table

Instant for the database, breaking for the application. See
`references/expand-contract.md`.

## pg-unbatched-update

`UPDATE` or `DELETE` without a `WHERE` that bounds the batch locks every row it
touches until commit and bloats the table. Backfill in batches of 1k-10k rows,
each in its own transaction, outside the schema migration.
