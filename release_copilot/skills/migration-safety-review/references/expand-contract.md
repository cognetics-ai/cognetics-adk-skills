# Expand / contract: changing a schema the running app depends on

Read this when a migration renames, drops, or changes the type of something
the application reads or writes.

During a rolling deploy, version N (old) and version N+1 (new) of the app run
at the same time against the same database. Every schema state must work for
both. So one breaking change becomes several deploys:

| Step | Ships in | Schema change | App change |
|------|----------|---------------|------------|
| 1. Expand | deploy 1 | Add the new column / table (nullable, no rewrite) | none |
| 2. Dual write | deploy 2 | none | Write both old and new; read old |
| 3. Backfill | job | Batched copy old to new | none |
| 4. Switch reads | deploy 3 | none | Read new; still write both |
| 5. Contract | deploy 4 | Drop the old column | Stop writing old |

Rules of thumb:

- Never rename in place. "Rename" is add-new + backfill + drop-old.
- Drop a column only after one full deploy in which no code references it.
  ORMs that `SELECT *` or cache the column list (Rails, Django) must ignore it
  first (`self.ignored_columns`, or remove the field and deploy).
- Each step must be independently revertible.

When you propose the sequence, name the concrete columns and say which step
the user's current migration corresponds to.
