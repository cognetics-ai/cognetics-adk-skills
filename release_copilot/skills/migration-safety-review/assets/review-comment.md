## Migration review: <APPROVE | APPROVE WITH CONDITIONS | BLOCK>

**Engine:** <engine and version>  ·  **Tables:** <table (rows, writes/s)>, ...

### Findings

| Severity | Line | What happens in production | Fix |
|----------|------|----------------------------|-----|
| <blocker/warning/info> | <n> | <lock or break, and for how long> | <concrete change> |

### Safer version

```sql
<the rewritten migration, ready to paste>
```

### Rollout plan

1. <step, including lock_timeout / retry>
2. <...>

### Rollback

<how to undo each step, including dropping INVALID indexes>
