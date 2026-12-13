# MySQL / MariaDB: online DDL in practice

Read this when the migration targets MySQL 8.x or MariaDB. Use the linter's
`rule` value to jump to the matching section.

## mysql-metadata-lock

Every `ALTER TABLE`, even an `INSTANT` one, needs an exclusive metadata lock
(MDL) at the start and the end. If a long transaction holds a shared MDL on
the table, the `ALTER` waits, and every new query queues behind it. Set
`SET SESSION lock_wait_timeout = 5;` before the DDL and retry on failure.

## mysql-algorithm-unspecified

State the algorithm explicitly so MySQL fails fast instead of silently falling
back to a table copy:

```sql
ALTER TABLE orders ADD COLUMN note VARCHAR(255), ALGORITHM=INSTANT;
ALTER TABLE orders ADD INDEX idx_customer (customer_id), ALGORITHM=INPLACE, LOCK=NONE;
```

- `INSTANT`: adding columns (8.0.12+ at the end only; 8.0.29+ in any
  position), dropping columns (8.0.29+), renaming a column, setting or
  dropping a column default.
- `INPLACE, LOCK=NONE`: adding a secondary index, most constraint changes.
- `COPY`: column type changes, changing the primary key, charset conversion.
  Writes are blocked for the whole copy.

## mysql-copy-algorithm

For any `COPY` on a table with more than a few million rows, recommend an
online schema change tool (`gh-ost` or `pt-online-schema-change`) instead of
a direct `ALTER`.

## mysql-rename / mysql-drop-column / mysql-drop-table

Instant for the database, breaking for the application. See
`references/expand-contract.md`.

## mysql-unbatched-update

Same advice as PostgreSQL: backfill in small batches, outside the migration,
and watch replication lag between batches.
