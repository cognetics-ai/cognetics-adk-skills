# Agent Skills in Google ADK 2.x: How Progressive Disclosure Really Works, and How to Write Skills That Actually Get Used

*From your first SKILL.md to the internals of `SkillToolset`: a real migration-review agent, measured token costs, the security model, and an eval harness for the one field that decides everything, the description.*

---

Every team that builds an agent hits the same wall. It starts with a clean system prompt. Then someone adds the database runbook, then the release checklist, then the incident template, then "oh, and never do X in prod." Six months later the prompt is 8,000 tokens, every request pays for all of it, and the model has trouble telling which of the 40 rules applies to the question in front of it.

**Agent Skills** are the open format built to fix this, and Google's Agent Development Kit (ADK) supports them natively in Python. A skill is a folder of expertise that the agent loads *only when the task calls for it*. The idea fits in one sentence. The details are where skills succeed or quietly fail. Why didn't my skill trigger? Why did the model invent a file path? Who approved that script?

This article starts with the basics and works down into the code. By the end you'll know:

- what the Agent Skills spec requires, and why it is shaped the way it is;
- exactly how ADK implements **progressive disclosure**, tier by tier, down to the tool responses the model receives;
- when to use **references**, **assets** and **scripts**, how ADK executes scripts, and what that means for **security**;
- what happens when **several skills** are active, and in **long sessions**;
- how to **optimize a skill's description** with a train/validation eval, and where ADK's own `adk eval` and `adk optimize` fit;
- the production knobs: lifecycle, registries, sandboxes, human approval and testing.

**About the evidence.** Everything here was checked against the `google-adk` 2.16.1 source. Every number comes from running the companion repo: token counts use the Gemini 3 local tokenizer that ships with the `google-genai` SDK, not a characters-per-token guess. The repo's 25 offline tests pin the behaviors this article relies on, so you can tell when an ADK upgrade changes one.

---

## Part 1: The basics

### What a skill is

A skill is a directory with one required file:

```
migration-safety-review/
├── SKILL.md          # required: metadata + instructions
├── references/       # optional: docs the agent reads when needed
├── assets/           # optional: templates, data files, images
└── scripts/          # optional: code the agent can execute
```

`SKILL.md` is YAML frontmatter followed by Markdown. The [specification](https://agentskills.io/specification) is short. The fields that matter:

- **`name`** (required): 1–64 characters, lowercase letters, digits and hyphens. No leading, trailing or double hyphens. It **must match the directory name**.
- **`description`** (required): 1–1024 characters. What the skill does *and when to use it*.
- **`license`**, **`compatibility`** (≤500 chars, for environment requirements), **`metadata`** (a free key-value map for client-specific data) and **`allowed-tools`** (experimental): all optional.

Because the format is an open standard, the same folder works across ADK, Claude Code, Gemini CLI, Codex, Cursor, GitHub Copilot and a growing list of other clients.

### Progressive disclosure in one picture

The spec defines three tiers of loading:

```
 Tier 1  METADATA       name + description of EVERY skill      ~100 tokens each, always loaded
            │  (the model decides: "this task needs that skill")
            ▼
 Tier 2  INSTRUCTIONS   the SKILL.md body of ONE skill           < 5,000 tokens, on activation
            │  (the instructions say: "for Postgres, read references/postgres.md")
            ▼
 Tier 3  RESOURCES      one reference / asset / script output    as needed, file by file
```

The model always pays for Tier 1 across all skills. It pays for Tier 2 only for the skill it picked, and for Tier 3 only for the specific files the current task needs.

There's a catch, and it shapes the rest of this article. **The model decides whether to load Tier 2 using nothing but Tier 1.** If the description doesn't make the case, the best instructions in the world never get read.

---

## Part 2: A real example: the migration that took down checkout

To make this concrete, we need an example most developers have lived through. Here's mine:

```sql
ALTER TABLE orders ADD COLUMN shipped_at timestamptz DEFAULT now();
CREATE INDEX idx_orders_shipped_at ON orders (shipped_at);
```

Two lines that pass code review. On a 400-million-row PostgreSQL table, the first line rewrites the whole table under an `ACCESS EXCLUSIVE` lock, because `now()` is a *volatile* default. The second blocks every write for the duration of the index build. Checkout goes down at 2 p.m. on a Tuesday.

That knowledge is a perfect skill:

- It's **specialized**. The model knows SQL, but lock semantics, version-specific exceptions and your team's rollout rules are easy to get wrong.
- It's **occasional**. Most conversations with a dev-productivity agent aren't about migrations, so it shouldn't sit in every prompt.
- It has **all three kinds of resources**: engine-specific reference docs, a review template, and a linter worth running instead of re-deriving.

Our agent is **Release Copilot**, with two skills:

```
release_copilot/
├── agent.py
├── guards.py                           # human approval for unknown scripts
├── tools.py                            # get_table_stats()
└── skills/
    ├── migration-safety-review/
    │   ├── SKILL.md
    │   ├── references/
    │   │   ├── postgres.md             # lock levels, safe patterns per DDL
    │   │   ├── mysql.md                # online DDL, ALGORITHM=INSTANT/INPLACE
    │   │   └── expand-contract.md      # multi-deploy pattern for renames/drops
    │   ├── assets/
    │   │   ├── review-comment.md       # output template (read by the model)
    │   │   └── lint-rules.json         # rule data (read by the script)
    │   └── scripts/
    │       └── lint_migration.py       # heuristic linter, JSON out
    └── release-notes/                  # a sibling skill that competes for triggers
        ├── SKILL.md
        └── assets/release-notes-template.md
```

### The complete SKILL.md

Here it is in full. Fragments hide how the pieces connect, and nearly every line below gets explained later.

```markdown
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

    run_skill_script(
      skill_name="migration-safety-review",
      file_path="scripts/lint_migration.py",
      args={"dialect": "postgres", "sql": "<the full migration SQL>"}
    )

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
```

### The live tool the skill unlocks

`get_table_stats` is a plain function. In production it would query `pg_stat_user_tables` or your metrics store:

```python
_FAKE_CATALOG = {
    "orders": {"rows": 412_000_000, "writes_per_sec": 1_850, "size_gb": 310},
    "customers": {"rows": 9_400_000, "writes_per_sec": 120, "size_gb": 14},
    "feature_flags": {"rows": 2_300, "writes_per_sec": 0.2, "size_gb": 0.01},
}

def get_table_stats(table_name: str) -> dict:
    """Returns production size and write rate for a table.

    Args:
      table_name: Unqualified table name, e.g. "orders".
    """
    stats = _FAKE_CATALOG.get(table_name.lower())
    if stats is None:
        return {"error": f"Unknown table '{table_name}'.",
                "known_tables": sorted(_FAKE_CATALOG)}
    return {"table": table_name.lower(), **stats}
```

### The script, abridged

The linter is about 150 lines of standard-library Python (full file in the repo). Its rules live in `assets/lint-rules.json` as data: each rule is a regex `pattern`, an optional `unless` exemption, a `severity` and a `hint`. The interesting parts are the ones designed for an agent caller:

```python
RULES_PATH = Path(__file__).resolve().parent.parent / "assets" / "lint-rules.json"

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Heuristic safety linter for SQL schema migrations.",
        epilog="Exit codes: 0 = lint ran, 2 = bad input.",
        allow_abbrev=False,          # the caller is a model: "--sq" must not mean "--sql"
    )
    parser.add_argument("--dialect", choices=("postgres", "mysql"), required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--sql", help='Migration SQL, or "-" for stdin.')
    source.add_argument("--sql-file", help="Path to a .sql file.")
    parser.add_argument("--max-findings", type=int, default=50)
    args = parser.parse_args(argv)
    sql = read_sql(args)             # exits 2 with an actionable message on bad input
    rules = json.loads(RULES_PATH.read_text(encoding="utf-8"))["rules"]
    findings = lint(sql, args.dialect, rules)      # regex rules, sorted by severity
    print(json.dumps({"findings": findings[: args.max_findings],
                      "summary": summarize(findings, args.max_findings)}, indent=2))
```

Here's how a `run_skill_script` call maps onto that parser. ADK turns `args={"dialect": "postgres", "sql": "ALTER TABLE ..."}` into the argv `scripts/lint_migration.py --dialect postgres --sql "ALTER TABLE ..."`. Section 3.6 covers the full mapping.

### Wiring it up in ADK

```python
import os, pathlib
from google.adk.agents import Agent
from google.adk.code_executors.unsafe_local_code_executor import UnsafeLocalCodeExecutor
from google.adk.skills import load_skills_from_dir
from google.adk.tools.skill_toolset import SkillDiscoveryMode, SkillToolset

from .guards import make_script_approval_gate
from .tools import get_table_stats

skill_toolset = SkillToolset(
    skills=load_skills_from_dir(pathlib.Path(__file__).parent / "skills"),
    additional_tools=[get_table_stats],          # unlocked by a skill (3.8)
    discovery_mode=SkillDiscoveryMode.EAGER,     # small catalog: inline Tier 1 (3.3)
    code_executor=UnsafeLocalCodeExecutor(timeout_seconds=60),  # local dev only (3.7)
)

root_agent = Agent(
    name="release_copilot",
    # Pin the model you evaluated the descriptions against (Part 5).
    model=os.environ.get("RELEASE_COPILOT_MODEL", "gemini-3.6-flash"),
    instruction=(
        "You are Release Copilot, a pragmatic staff engineer who helps the team"
        " ship. When a skill applies, load it and follow it; otherwise answer"
        " from your own knowledge."
    ),
    tools=[skill_toolset],
    before_tool_callback=make_script_approval_gate(),   # human approval (3.7)
)
```

A note on the model string. Gemini model names change quickly, and aliases like `gemini-flash-latest` move underneath you. That's fine for a demo but wrong for an agent whose skill descriptions you tuned against one model: a different model triggers skills differently. Pin a current model, keep it overridable, and re-run the trigger eval (Part 5) whenever you change it.

Run `adk web`, paste the migration above, and the agent loads the skill, lints the SQL, reads the Postgres reference, checks the table size, and answers with a structured review that says **BLOCK**. The rest of this article explains how each step happens, and how to make it happen reliably and safely.

---

## Part 3: Under the hood: how ADK implements progressive disclosure

ADK's skill support lives in two places:

- `google.adk.skills` holds the **data model and loaders**.
- `google.adk.tools.skill_toolset` holds the **runtime**: a `BaseToolset` that exposes the tiers to the model as tools.

### 3.1 The data model mirrors the tiers

Open `google/adk/skills/models.py` and the three tiers are right there in the docstrings:

```python
class Frontmatter(BaseModel):   # "L1 skill content: metadata ... for skill discovery"
    name: str
    description: str
    license: str | None = None
    compatibility: str | None = None
    allowed_tools: str | None = Field(default=None, alias="allowed-tools")
    metadata: dict[str, Any] = {}

class Resources(BaseModel):     # "L3 skill content: additional instructions, assets, and scripts"
    references: dict[str, str | bytes] = {}
    assets: dict[str, str | bytes] = {}
    scripts: dict[str, Script] = {}

class Skill(BaseModel):
    frontmatter: Frontmatter     # L1
    instructions: str            # L2: the SKILL.md body
    resources: Resources = Resources()   # L3
```

The loaders are strict, which is a feature. `load_skill_from_dir` raises `ValueError` if the frontmatter is malformed, the name isn't kebab-case, the description is empty or over 1024 characters, `compatibility` is over 500, or the **name doesn't match the folder**. `load_skills_from_dir` fails the whole batch if one skill is broken. That's what you want at import time in CI: a broken skill should stop the deploy, not vanish quietly.

A few loader details worth knowing:

- Resources are loaded recursively and **flattened into keys**: `references/deep/note.md` becomes `references["deep/note.md"]`, always with forward slashes.
- Files that decode as UTF-8 become `str`; anything else becomes `bytes`. A PNG under `assets/` survives intact. A non-UTF-8 file under `scripts/` is **dropped with a warning**, because a script must be source code.
- Unknown frontmatter keys are preserved (`extra="allow"`), so skills written for other clients still load.
- `list_skills_in_dir()` reads *only* frontmatter, the cheap Tier-1 path. Unlike the full loader, it skips invalid skills with a log line. Pass `on_error=` so a broken skill can't silently disappear from your catalog.
- Skills don't have to come from disk. You can build `Skill(...)` in Python, parse text with `load_skill_from_markdown`, load from Cloud Storage with `load_skill_from_gcs_dir`, or plug in a `SkillRegistry`. Every loader has an `_async` twin.

### 3.2 The runtime: four tools and a system instruction

`SkillToolset` turns that data into **tools the model calls**, one per tier:

- **`list_skills`**: Tier 1. Returns every skill's name and description.
- **`load_skill(skill_name)`**: Tier 2. Returns the SKILL.md body.
- **`load_skill_resource(skill_name, file_path)`**: Tier 3. Returns one file.
- **`run_skill_script(skill_name, file_path, args...)`**: Tier 3. Executes one script.
- **`search_skills(query)`**: only when a `registry=` is configured.
- **`unload_skill(skill_name)`**: only with the `SKILL_LIFECYCLE` feature flag (Part 7).

On every request, the toolset's `process_llm_request` also **appends a system instruction** that teaches the model the protocol. Here is the core of what the model actually reads (captured from a real request):

```
You can use specialized 'skills' to help you with complex tasks. You MUST use
the skill tools to interact with these skills.
...
1. If a skill seems relevant to the current user query, you MUST use the
   `load_skill` tool with `skill_name="<SKILL_NAME>"` to read its full
   instructions before proceeding.
2. Once you have read the instructions, follow them exactly as documented ...
3. The `load_skill_resource` tool is for viewing files within a skill's
   directory ... do NOT use it to access documents or files provided by the
   user at runtime.
4. Use `run_skill_script` to run scripts from a skill's `scripts/` directory.
5. If `load_skill_resource` returns any error, do not retry any path. Report
   the error to the user and stop.
...
7. Loading a skill only retrieves its instructions; it does NOT complete your
   turn. ... Never end your turn with an empty response right after loading
   a skill.
```

Each rule exists because models got that step wrong in practice. Rule 7, for example, stops a model from treating "I loaded the skill" as the answer. The instruction also adapts to your configuration:

- If no executor is available, or no skill has a `scripts/` folder, `run_skill_script` is **removed** from the tool list and the instruction tells the model it can read scripts but not run them.
- If you hide tools with `tool_filter`, the instruction explicitly lists them as unavailable.
- `tool_name_prefix` is applied everywhere, so two toolsets can coexist.

### 3.3 Tier 1: EAGER vs LAZY discovery

This is the first design decision that affects triggering, and it's easy to miss. ADK has two ways to get Tier 1 in front of the model:

- **`SkillDiscoveryMode.LAZY`** (the default) offers the `list_skills` tool. The system instruction doesn't name any skills. The model has to decide to call `list_skills` first, then read the catalog from the tool response, then decide to call `load_skill`.
- **`SkillDiscoveryMode.EAGER`** removes `list_skills` and injects the catalog straight into the system instruction as XML.

The catalog uses the same XML in both modes (generated by `format_skills_as_xml`, with descriptions HTML-escaped):

```xml
<available_skills>
<skill>
<name>
migration-safety-review
</name>
<description>
Review a database schema migration for production safety before it ships: ...
</description>
</skill>
...
</available_skills>
```

Measured on Release Copilot with the Gemini 3 tokenizer:

- **Fixed skills preamble:** 478 tokens (LAZY) or 533 tokens (EAGER).
- **Catalog for both skills:** 328 tokens. The migration description alone is 152 tokens, so it's a long one. Keep yours lean.
- **LAZY** pays the catalog as a tool response, plus **one extra model round trip**, on every task that needs a skill.

**Rule of thumb:** use EAGER for a small, stable catalog (the case for most agents). Use LAZY, or a registry with `search_skills`, when the catalog is large or changes often. And remember that **in LAZY mode your descriptions can't influence the first decision**, whether to look at skills at all. If you deploy LAZY, test triggering in LAZY mode (the harness in Part 5 supports both).

### 3.4 Tier 2: what `load_skill` really returns

When the model calls `load_skill("migration-safety-review")`, the tool:

1. resolves the skill (locally first, then the registry, with a per-turn cache);
2. records the activation in session state under `_adk_activated_skill_<agent_name>`;
3. renders session state into the body if `metadata.adk_inject_state` is `true`;
4. returns a dict.

Here's the real response from our trace (shortened):

```json
{
  "skill_name": "migration-safety-review",
  "instructions": "# Migration safety review\n\n...Team context (from session state, may be empty):\n- Database engine: PostgreSQL\n- Engine version: 16\n...",
  "frontmatter": { "name": "...", "description": "...", "metadata": { "...": "..." } },
  "resources": [
    "references/postgres.md", "references/expand-contract.md", "references/mysql.md",
    "assets/review-comment.md", "assets/lint-rules.json",
    "scripts/lint_migration.py"
  ]
}
```

Three design choices are worth understanding:

- **A resource manifest is included.** The model sees the exact list of files it can request, which sharply cuts down on invented paths like `references/postgresql.md`.
- **State injection happens at load time.** `Database engine: {db_engine?}` is filled from session state. The `?` makes it optional: a missing key becomes an empty string instead of an error.
- **The body arrives as a tool response, not in the system instruction.** The system instruction and tool declarations stay byte-identical from turn to turn. That's one of two conditions for context caching.

The other condition is size, and it's easy to overlook. A stable prefix is *necessary* for caching, not *sufficient*. ADK's own `ContextCacheConfig` documentation states that Gemini's model-specific minimum always applies: **2,048 tokens for Gemini 2.5 and 4,096 for Gemini 3**. It also says that, unless you supply `cached_content` yourself, no cache is used on a session's first request; caching starts on the second turn, once a previous token count is known. Implicit caching has model-specific minimums of its own, so check your model's documentation.

Our whole migration review peaks at **3,972 prompt tokens** (3.10). A cache would **never activate** during this agent's first turn. Preserving the prefix starts to pay off in longer sessions, or in agents with large instructions or big tool sets (an MCP toolset can add thousands of tokens of declarations). It's still worth designing for, because it costs nothing. Just don't count savings you haven't measured: read the cached-token counts in the model's usage metadata.

> ⚠️ **Gotcha:** with `adk_inject_state: true`, every `{identifier}` in the body is treated as a state lookup, and a bare `{key}` whose key is missing **raises**. Use `{key?}`, keep JSON examples out of identifier-shaped braces, and add a test (the companion repo has one). Strings like `{"a": 1}` are left alone because they aren't identifiers.

### 3.5 Tier 3: `load_skill_resource`, plus guards against hallucinated paths

`load_skill_resource` routes on the path prefix: `references/...`, `assets/...` or `scripts/...` (the last returns the script source, for when the model needs to read it). Anything else returns `INVALID_RESOURCE_PATH`.

Two behaviors are worth knowing:

- **Binary files are shown, not dumped.** If the resource is `bytes` (say, `assets/architecture.png`), the tool returns a short status, and on the next request the toolset appends the file as `inline_data` with a guessed MIME type. A multimodal model can actually *look at* a diagram you ship with the skill.
- **Hallucinated paths fail fast.** ADK counts not-found lookups per invocation. The first returns `RESOURCE_NOT_FOUND`. The second, *whatever path it tries*, returns `RESOURCE_NOT_FOUND_FATAL` with "Do not retry any path — report the error to the user and stop." `run_skill_script` does the same with `SCRIPT_NOT_FOUND_FATAL`. Without this, a confused model can burn a whole turn guessing filenames.

### 3.6 Tier 3: how scripts actually run

`run_skill_script` takes structured arguments, never a shell string:

```python
run_skill_script(
    skill_name="migration-safety-review",
    file_path="scripts/lint_migration.py",
    args={"dialect": "postgres", "sql": "ALTER TABLE ..."},   # → --dialect postgres --sql "ALTER TABLE ..."
    short_options={"v": "1"},                                  # → -v 1
    positional_args=["extra"],                                 # → -- extra
)
```

If `args` is a list, it's passed through verbatim and `short_options`/`positional_args` are rejected. Only `.py`, `.sh` and `.bash` are supported.

**Where the script runs.** `SkillToolset` accepts either a `code_executor` or an `environment`, never both. If you pass neither, it **falls back to the agent's own `code_executor`**. If there's none there either, `run_skill_script` isn't offered at all.

**With a code executor** (`UnsafeLocalCodeExecutor`, `ContainerCodeExecutor`, `GkeCodeExecutor`, `VertexAiCodeExecutor` or `AgentEngineSandboxCodeExecutor`), ADK generates a *self-extracting Python wrapper*:

- **The whole skill travels with every call.** References, assets and scripts are embedded in the wrapper, written to a fresh temp directory (with path-traversal checks), and the working directory is set to that **skill root**. Above 16 MB of resources ADK logs a warning, so keep big datasets out of skills.
- **Python scripts run via `runpy`; shell scripts via `subprocess`** with an argv list (no shell) and `SkillToolset(script_timeout=...)`, which defaults to 300 s.
- **Timeouts:** `script_timeout` covers *shell* scripts on this path only. Python scripts are bounded by the **executor's** own timeout. On `UnsafeLocalCodeExecutor` that's `timeout_seconds`, 300 by default, and it kills the whole process group. Other executors have their own limits, so check the one you deploy. Release Copilot sets 60 seconds explicitly.
- **Status comes from the exit code.** A non-zero exit means `"status": "error"`. Here's the subtle bit: **any stderr output alongside stdout downgrades a successful run to `"status": "warning"`.** If your script writes progress messages to stderr (good CLI practice elsewhere), the model sees "warning" on every clean run. Keep stderr for real problems.
- **With `save_output_artifacts=True`**, files the script creates or modifies are saved through the artifact service: 5 MiB per file, 16 MiB total, 50 files. A script can produce a chart or a CSV the user can download.

**With an environment** (`LocalEnvironment`, `E2BEnvironment`, `DaytonaEnvironment`, `OpenSandboxEnvironment` or `AgentEngineEnvironment`; the base class, local, E2B and Daytona environments have been stable since ADK 2.14.0), the skill is **materialized once** under `<skills_folder>/<skill-name>/`, with a `.adk_skill_hash` marker so it's only rewritten when the skill changes. Each run is `cd <skill_dir> && python3 scripts/x.py ...`, built with `shlex.join`. `script_timeout` applies to every script, and the result carries `stdout`, `stderr`, `exit_code` and `timed_out`.

On both paths **the working directory is the skill root**, so a script can open `assets/lint-rules.json` with a relative path. That's how our linter keeps its rules as data, editable without touching code.

There's a practical consequence most people learn the hard way: **the script runs where the skill is, not where the user's code is.** In a sandbox, `--sql-file migrations/0042.sql` points at nothing. Our linter takes the SQL text itself (`--sql`), and if someone passes a file that isn't there, it says so in a way the model can act on:

```
Error: --sql-file 'migrations/0042.sql' not found. This script runs in a sandbox
holding only the skill folder; pass the SQL text with --sql instead.
```

### 3.7 The security model: what ADK protects, and what you must

Skill scripts are code you execute on the model's say-so, and the model's inputs include whatever the user pasted, which can contain prompt injection. Here's an honest map.

**What ADK closed.** Before 2.14, `run_skill_script` in environment mode accepted a free-form `command` string. A prompt-injected model could run anything. Now it accepts only a script path inside the skill plus structured arguments, and `command` is rejected with `INVALID_ARGUMENTS`. Paths are validated against traversal. That closed **command injection through the tool**. It didn't make the arguments trustworthy.

**What remains, and how to handle it:**

- **Flag injection.** The model chooses the *keys* of `args`, and each key becomes a `--key` flag. If your script has a dangerous option (`--output PATH`, `--apply`, `--force`), the model can be talked into using it. Use a closed parser with no dangerous options: `argparse` with `choices=`, required groups and `allow_abbrev=False` (otherwise `--sq` silently means `--sql`). Validate values, reject anything unexpected with exit code 2, and keep destructive actions in separate, gated scripts.
- **Shell word-splitting.** The *invocation* is safe on both paths: an argv list on the executor path, `shlex.join` quoting in environments. But *inside* a `.sh` script, an unquoted `$1` or `$@` still word-splits and globs, and `eval` or backticks reopen everything. Quote `"$@"`, stop option parsing with `--`, and prefer Python for anything that parses input.
- **Secret leakage.** `UnsafeLocalCodeExecutor` starts scripts with a copy of `os.environ`, and `LocalEnvironment` does the same (plus any `env_vars` you pass). Your `GOOGLE_API_KEY`, cloud credentials and database URLs are all readable by a skill script, and with network access, exfiltrable. Locally, start the agent from a shell without production credentials. Anywhere shared, use a container or remote sandbox (`ContainerCodeExecutor`, `AgentEngineSandboxCodeExecutor`, E2B, Daytona) that doesn't inherit the host environment, and restrict its network egress to what the scripts need.
- **Resource exhaustion.** Timeouts are covered above. Memory, CPU and disk are not bounded by ADK, so set them on the container or sandbox.
- **Supply chain.** A third-party skill is a dependency with code in it. Review it like one. ADK stores `allowed-tools` but **does not enforce it**.

**Human approval for anything that isn't read-only.** ADK has a tool-confirmation flow: a tool calls `tool_context.request_confirmation(...)`, ADK emits an `adk_request_confirmation` call to the client, and the tool re-runs with `tool_context.tool_confirmation` set once the user approves or rejects. For your own function tools it's a single flag:

```python
FunctionTool(apply_migration, require_confirmation=True)   # or a callable(args) -> bool
```

`run_skill_script` is one tool for every script in every skill, so a per-tool flag can't tell a read-only linter from a script that writes to production. A `before_tool_callback` can. This is the gate Release Copilot uses (`release_copilot/guards.py`):

```python
READ_ONLY_SCRIPTS = frozenset({("migration-safety-review", "scripts/lint_migration.py")})

def make_script_approval_gate(read_only=READ_ONLY_SCRIPTS):
    def gate(tool, args, tool_context):
        if not tool.name.endswith("run_skill_script"):
            return None
        skill_name, path = _script_key(args)          # normalizes "x.py" → "scripts/x.py"
        if (skill_name, path) in read_only:
            return None                               # known read-only: run it
        confirmation = tool_context.tool_confirmation
        if confirmation is None:                      # first pass: ask, don't run
            tool_context.request_confirmation(
                hint=f"Allow the agent to run {path} from skill '{skill_name}'"
                     f" with arguments {args.get('args')!r}?")
            tool_context.actions.skip_summarization = True
            return {"error": f"Running {path} needs human approval."}
        if not confirmation.confirmed:
            return {"error": f"A human rejected running {path}. Do not retry it."}
        return None                                   # approved: let the tool run
    return gate
```

It's **secure by default**: a script added to any skill waits for a human until someone reviews it and adds it to the allowlist. The repo has a test for the full round trip. The first turn emits `adk_request_confirmation` and the script doesn't run. The client answers with `FunctionResponse(name="adk_request_confirmation", id=..., response={"confirmed": True})`, and the script runs.

### 3.8 Tools that appear only when a skill is active

This is one of ADK's most useful extensions to the spec:

```yaml
metadata:
  adk_additional_tools:
    - get_table_stats
```

You pass the actual function to the toolset (`additional_tools=[get_table_stats]`). It's **not declared to the model** until a skill that names it is active. On every request, `SkillToolset.get_tools()` reads the activated skills from session state and adds their tools. That's why the toolset disables ADK's per-invocation tool cache: the tool list can change mid-turn.

Things to know:

- **Names must match exactly.** A name that matches nothing you passed is skipped *without a warning*. A name that collides with a core skill tool is logged as an error and skipped. Two tools with the same name in `additional_tools` collapse to the last one, because they're indexed by name.
- **It changes the prompt prefix once.** Tool declarations are part of what a context cache keys on, so the request after a tool appears can't reuse a cache built before it. ADK appends new tools in insertion order so this happens once per activation, not every turn. Per 3.4, it only matters once your prefix is above the cache minimum.
- It works with `BaseTool`s, plain functions, whole `BaseToolset`s (for example an MCP toolset) and even workflow nodes.
- If a live tool **mutates** anything, wrap it as `FunctionTool(fn, require_confirmation=...)` before handing it over.

### 3.9 More than one skill: composition and long sessions

Real requests don't respect skill boundaries. "Check this migration is safe, then write the release notes for v3.2" needs both skills, in order. Here's what ADK does:

- **Nothing stops the model from loading several skills in one turn**, one after another or as parallel `load_skill` calls in a single response. Each lands in the activation list in session state, ordered, with no duplicates.
- **Additional tools are the union** of every active skill's `adk_additional_tools`, de-duplicated by name. Two skills that both name `get_table_stats` share one declaration.
- **ADK doesn't arbitrate between instructions.** Both bodies sit in the conversation, and the model reconciles them. That's why our migration skill ends with a hand-off section: finish the review first, a BLOCK means it doesn't ship, and never soften a verdict to fit the announcement. When skills are likely to meet, **write the hand-off into the skill**. The model can't infer your team's precedence rules.
- **Test it.** The trigger eval has a *composition* split (Part 5), and the ADK evalset includes a review-then-release-notes case.

**What accumulates in a long session** is worth stating precisely, because it's often misunderstood. The activation list can't grow without bound: it holds names, without duplicates, so it's capped by the size of your catalog. The same goes for declared tools, which are capped by the union of all skills' `adk_additional_tools`. What really grows is the **transcript**. Every `load_skill` response (about 1,450 tokens for our skill) and every resource the model read stays in the conversation history for the rest of the session, and is re-sent with every request. Three ways to keep that in check:

- **Lifecycle modes** (Part 7) release skills you're done with: BOUNDED caps how many are active, EPHEMERAL releases at end of turn.
- **The `SKILL_LIFECYCLE` feature flag** also rewrites the `load_skill` responses of released skills into a short "unloaded" notice in later requests. Without the flag, a released skill's tools disappear but **its instructions stay in the history**, and the model may keep following rules for tools it no longer has.
- **Event compaction** (`App(events_compaction_config=...)`) summarizes older history, skill payloads included.

### 3.10 The whole picture, in numbers

Here's the migration review, request by request, from `tools/trace_disclosure.py`. A scripted stand-in replays the model's tool calls, so it needs no API key, while the real ADK runner, toolset, state and executor do the work. "Prompt" is the **entire** request (system instruction, tool declarations and history) counted with the Gemini 3 tokenizer:

```
 #  skill tools declared      prompt  new content (tokens)
 1  core                        1049  <user message>
 2  core + get_table_stats      2444  load_skill (1446)
 3  core + get_table_stats      2840  run_skill_script (361)
 4  core + get_table_stats      3741  load_skill_resource: references/postgres.md (968)
 5  core + get_table_stats      3766  get_table_stats (43)
 6  core + get_table_stats      3972  load_skill_resource: assets/review-comment.md (216)
```

Reading it:

- **Every request** carries the 533-token skills preamble and the 328-token catalog: 861 tokens for having the skills available at all. That's what an unrelated request ("who's on call?") pays.
- **Tier 2** cost 1,446 tokens, once (the body is 1,047; the rest is the frontmatter and resource manifest in the response).
- **Tier 3** pulled 1,588 tokens across four calls.
- **Never loaded:** `mysql.md`, `expand-contract.md`, `lint-rules.json` (read by the script, never by the model), the script source, and the entire `release-notes` skill body. That's 4,271 tokens that never entered the context window.
- **Peak prompt: 3,972 tokens,** under Gemini 3's 4,096-token cache minimum (3.4).

All the skill content together is about 6,600 tokens. Pasted into the system prompt, it would be sent with *every* request. With skills, an unrelated request carries 861 tokens of skill overhead, and a migration review pays for exactly what it used.

---

## Part 4: References, assets, or scripts? Choosing where knowledge lives

Since a single tool fetches all three, the difference is about *intent*, and getting it right keeps both the model and future maintainers on track.

**Keep it in SKILL.md** when the agent needs it on *every* run of the skill: the workflow, the severity rules, the hand-offs, and above all the **gotchas**. Our "fast DDL is not safe DDL" warning lives in the body because the model won't know to go looking for it. Spec guidance: under 500 lines and about 5,000 tokens.

**Use `references/`** for knowledge only *some* runs need, and **tell the model exactly when to read each file**: "PostgreSQL: `references/postgres.md` … Do not read both." "See references/ for details" makes the model guess; a condition makes it load the right thing. Keep references one level deep and focused. Our Postgres reference has one section per linter rule ID, so the script's output points the model straight to the right paragraph.

**Use `assets/`** for things that are *used, not read*: output templates, schemas, lookup tables, images. Assets can have two audiences:

- `assets/review-comment.md` is a **template for the model**. A concrete skeleton beats a prose description of the format, because models pattern-match well.
- `assets/lint-rules.json` is **data for the script**. The model never needs to load it, and it doesn't (1,728 tokens saved on every review).

**Use `scripts/`** for anything deterministic, fiddly or repeated. Design them for an agent caller, which is a different user from a human:

- **Never prompt for input.** A script waiting on stdin hangs the turn.
- **Make `--help` the documentation.** Use a closed `argparse` parser with `choices=` and `allow_abbrev=False`.
- **Write errors that say what to do next.** The message is the model's only guide for its next attempt.
- **Put structured JSON on stdout.** Write to stderr only when something is wrong (3.6).
- **Keep output size predictable.** Our linter caps findings with `--max-findings`.
- **Document exit codes.** Ours: 0 means the lint ran (findings or not), 2 means bad input. A linter that *found problems* didn't *fail*. Returning non-zero would show the model `status: error` and invite a retry.
- **Separate read-only scripts from ones that change things**, so an approval gate can tell them apart (3.7).

**Use `adk_additional_tools`** when the capability is a live system call rather than code bundled with the skill. `get_table_stats` turns "this takes a lock" into "this locks a 412M-row table taking 1,850 writes/sec", which is what separates a warning from a blocker.

**Use `adk_inject_state`** for per-user or per-team context the skill should adapt to: the database engine, the deploy style, the developer's seniority.

A note on portability: the spec says `metadata` is a string-to-string map, and its reference parser turns every value into a string. ADK's `adk_inject_state: true` (a bool) and `adk_additional_tools` (a list) are typed ADK extensions. Other clients will safely ignore them, which is why ADK prefixes its keys with `adk_`. Just don't expect another runtime to honor them.

---

## Part 5: The description is the whole game

Back to the catch from Part 1. Because the model chooses skills from Tier 1 alone, **the `description` carries the entire burden of triggering**. A vague description means the skill never loads. An overly broad one means it hijacks requests it shouldn't touch. The Agent Skills project publishes a method for getting this right, [Optimizing skill descriptions](https://agentskills.io/skill-creation/optimizing-descriptions). Here's that method, implemented for ADK.

### 5.1 How the description reaches the model in ADK

Know your pipeline before you tune it:

- In **EAGER** mode, the name and description sit in the system instruction inside `<available_skills>`, next to every other skill's. **Your description competes with its siblings.** It's judged alongside the `release-notes` description, not on its own.
- In **LAZY** mode, the model first has to decide to call `list_skills`, based only on the generic preamble and your agent's own instruction. Your description can't help with that first decision.
- In both modes, the default system instruction tells the model it "MUST" load a relevant skill, and the agent's own instruction can reinforce that. But models often skip skills for tasks they think they can handle alone. A one-line question like "Will `CREATE UNIQUE INDEX` block writes?" is exactly where a weak description loses.
- **The model is part of the pipeline.** A description tuned on one model can trigger differently on another. Pin the model and re-run the eval when you change it.

### 5.2 Writing principles

From the spec guide, with our example:

- **Use imperative phrasing.** "Use this skill when…", not "This skill does…". The model is deciding whether to act, so tell it when to act.
- **Describe user intent, not implementation.** Users don't say "run a lint." They say "is this safe to merge?"
- **Be a little pushy.** List contexts where the skill applies even when the user doesn't name the domain: "even if they never say 'review' or 'migration'."
- **Draw the boundary.** Say what the skill is *not* for, especially where it borders a sibling skill.
- **Stay concise.** The hard limit is 1024 characters, which ADK enforces, and every token is paid on every request.

### 5.3 Build an eval set that actually tests something

You need about 20 realistic queries, labeled `should_trigger` true or false, with roughly half of each.

Good **should-trigger** queries vary in phrasing, explicitness, detail and complexity. The most valuable ones are where the skill would help **but the link isn't obvious from the wording**:

```json
{"query": "Django makemigrations generated a RenameField for Customer.email -> email_address. We do rolling deploys on k8s. Is merging this going to cause errors?", "should_trigger": true}
```

There's no "migration review" in that query and no SQL. The risk (rolling-deploy breakage) only shows up if you know the domain.

Good **should-not-trigger** queries are **near-misses**. They share vocabulary but need something else:

```json
{"query": "this query takes 9 seconds: SELECT * FROM orders WHERE created_at > now() - interval '7 days' ORDER BY total DESC; how do I speed it up?", "should_trigger": false}
{"query": "Write a commit message for my change that adds an index on orders.customer_id", "should_trigger": false}
{"query": "convert this MySQL statement to Postgres syntax: CREATE TABLE t (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(50))", "should_trigger": false}
```

Each of these mentions SQL, indexes or DDL, and none of them is a safety review. "Write a fibonacci function" tests nothing.

Add a third, smaller set for **composition**: queries that need *both* skills in one turn.

```json
{"query": "draft the changelog for 4.0.0. it includes migration 0087 which renames users.email to users.email_address -- flag anything risky about shipping that before we announce it", "expected_skills": ["migration-safety-review", "release-notes"]}
```

A description that wins its own queries but loses the composite ones is drawing its boundary too aggressively.

Make all of them realistic: file names like `V42__drop_legacy_columns.sql`, backstory ("last time someone added a NOT NULL column we had a 20 min outage"), lowercase and typos ("anything I should worry abt?").

Then **split them, once, and freeze the split**: about 60% train, 40% validation, each with the same mix of positives and negatives. The companion repo has 12 train, 8 validation and 3 composition queries in `evals/`, and a test enforces that train and validation are balanced and disjoint.

### 5.4 The harness, in ADK

A query passes if its **trigger rate** over several runs (3 is a good start) is above 0.5 for should-trigger queries and below it for should-not. In ADK, "triggered" means *the model called `load_skill` for this skill during the turn, within a call budget*. Here's the core of `evals/run_trigger_eval.py`:

```python
async def skills_loaded(runner, query, stop_when: set[str], max_llm_calls=4) -> set[str]:
    session = await runner.session_service.create_session(
        app_name=runner.app_name, user_id="eval")
    events = runner.run_async(
        user_id="eval", session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text=query)]),
        run_config=RunConfig(max_llm_calls=max_llm_calls),
    )
    loaded: set[str] = set()
    try:
        async for event in events:
            if event.error_code == "LlmCallsLimitExceededError":
                return loaded                     # out of budget: that's the answer
            if event.error_code:                  # failed model call: never a "no"
                raise RuntimeError(f"{event.error_code}: {event.error_message}")
            for call in event.get_function_calls():   # parallel calls: read them all
                if call.name == "load_skill":
                    loaded.add(call.args.get("skill_name"))
            if stop_when <= loaded or event.is_final_response():
                return loaded                     # decision made: stop early
    except LlmCallsLimitExceededError:            # some paths raise instead
        return loaded
    finally:
        await events.aclose()
    return loaded
```

A single-skill query triggers if `skill in skills_loaded(..., {skill})`. A composition query passes if every expected skill is in `skills_loaded(..., expected)`. Each detail exists because the simpler version gave wrong answers:

- **Read every function call in the event.** A model can emit parallel `load_skill` calls in one response. Returning on the first one would misclassify a turn that loads the sibling and your skill together.
- **Don't stop at the first tool call.** The model may call another tool or load the sibling skill first and yours second. Keep going until your skill loads, the model answers, or the budget runs out.
- **Treat an exhausted budget as "not triggered", not as a crash.** In ADK 2.16.1 the limit surfaces as an error event with `error_code="LlmCallsLimitExceededError"` on one code path and as a raised exception on another. Handle both.
- **Never score a failed model call as a "no".** When the call fails (no API key, quota, a safety block), ADK yields an event with `error_code` set, and that event also counts as `is_final_response()`. A naive harness records "answered without the skill", every should-not query passes, and you get a reassuring and completely fake score. This one bit me while building the harness.
- **Stop early.** The function-call event is yielded *before* the tool runs, so returning right then means the skill never executes. Most runs cost one or two model calls. Composition runs are the exception: they continue past the first load, so the first skill's tools really run (behind the approval gate).
- **Use a fresh session per run.** Otherwise the second run sees the first run's loaded skill in session state.

The harness also takes a `--description-file`, so you can test candidate descriptions without editing `SKILL.md`. It rebuilds the skill through `Frontmatter.model_validate`, so the 1024-character limit is enforced on every candidate. Use `--mode lazy` to test the way you deploy. The detection logic is unit-tested offline with a scripted model: parallel calls, late loads, budget exhaustion and failed calls each have a test.

### 5.5 The optimization loop

Following the spec's procedure:

1. **Evaluate** the current description on train, validation and composition.
2. **Study only the train failures.** Which should-trigger queries missed? Which near-misses fired?
3. **Revise by generalizing, not by pasting keywords.** If "Rails `change_column`" missed, the lesson isn't "add `change_column`". It's "the description only recognizes raw SQL, not migrations written in ORM code."
4. **Repeat** until train passes or progress stalls. About five iterations is usually enough. If you're stuck, try a structurally different description rather than another tweak.
5. **Pick the best iteration by validation pass rate.** That might not be the last one. Then confirm composition didn't regress.

Here's how our description evolved, and what each version's train failures pointed to. (Your exact rates depend on the model. Run the harness and get your own numbers. The *kinds* of failures are very consistent.)

**v0, the first draft everyone writes:**

```yaml
description: Reviews database migrations.
```

Passive, four words, no trigger conditions. It loses most of the "link isn't obvious" positives: the Django `RenameField` question, the one-line "will this block writes?", the outage-anxiety message that never says "review". The near-misses pass, but only because nothing fires.

**v1, the keyword list:**

```yaml
description: Use this skill to check SQL migrations and DDL statements (ALTER TABLE,
  CREATE INDEX, ADD COLUMN, DROP, RENAME) for locking and downtime problems in
  PostgreSQL and MySQL.
```

Better: imperative, and it names the DDL. It also shows the classic failure of keyword thinking. It **matches on vocabulary instead of intent**, so it's tempted by "write a commit message for a change that adds an index" and "convert this CREATE TABLE to Postgres." It still misses migrations written in ORM code (Rails `change_column`, Prisma-generated SQL), because the user's words are framework words, not DDL keywords.

**v2, intent first, with boundaries:** the description in the full SKILL.md in Part 2. What changed, and why each change generalizes:

- **It leads with the outcome** the user cares about (production safety, broken deploys), so "is this ok to merge?" and "how do I not cause an outage" match on intent.
- **It names migration *sources* as a category** ("a migration file from Alembic, Django, … or similar") rather than copying tokens from failed queries. That's the line between generalizing and overfitting.
- **It's pushy where it should be:** "even if they never say 'review' or 'migration'".
- **The last sentence draws the boundary** against the nearest neighbors: query writing and tuning, schema design, ORM usage.
- **The sibling skill draws its side too.** `release-notes` says it isn't for single commit messages or for reviewing migrations for safety, but it doesn't claim the *announcement* of a migration, so composite requests can load both.

At 686 characters it's under the limit. It's also 152 tokens, paid on every request, so don't let it grow into a manual.

Once you have a winner, write 5–10 **fresh** queries the optimization never saw and run them as a final sanity check.

### 5.6 Where `adk eval` and `adk optimize` fit

ADK ships its own evaluation and optimization tools, and you should use them. They answer different questions from the trigger harness.

**`adk eval` scores behavior after the skill is chosen.** An eval set records an expected tool trajectory per case. For skills, `tool_trajectory_avg_score` with `match_type: IN_ORDER` and `ignore_args: true` asserts the *required steps in order* while tolerating extra reads: `load_skill` → `run_skill_script` → `load_skill_resource` → `get_table_stats` → `load_skill_resource`. A rubric metric (`rubric_based_tool_use_quality_v1`) covers what a name-only trajectory can't, such as "for a PostgreSQL migration, reads `references/postgres.md` and not `references/mysql.md`". Near-misses go in a separate eval set scored with `match_type: EXACT` against an *empty* trajectory: no tools at all. It runs each case to completion, supports `--num_runs`, and adds efficiency metrics (tool calls, model calls, tokens) automatically, which makes it a natural CI regression suite for skills. The repo's `evals/adk/` has both sets. A test checks that ADK's `TrajectoryEvaluator` accepts extra reads and fails a skipped `get_table_stats`.

```bash
adk eval release_copilot evals/adk/skill_behavior.evalset.json --config_file_path evals/adk/trajectory_config.json --num_runs 3
```

**The trigger harness is still the right tool for tuning descriptions**, because the method needs things a trajectory eval isn't built for: a per-query trigger rate thresholded across runs, a train/validation split that keeps validation out of the tuning loop, cheap early-stopped runs (20 queries × 3 runs × 5 iterations is 300 runs), and candidate descriptions swapped in without editing files.

**`adk optimize` doesn't optimize skill descriptions** (as of 2.16.1). It runs `GEPARootAgentPromptOptimizer`, which rewrites the **root agent's instruction** against your eval sets, and it warns that it won't touch sub-agents. That's still useful here: in LAZY mode, the agent instruction is what decides whether the model looks at skills at all. Optimize the instruction with `adk optimize`, and the descriptions with the loop above (or the `skill-creator` skill, which automates it).

---

## Part 6: Writing the body: what the model needs after it says yes

A skill that triggers and then gives vague advice is still a failure. The spec's [best-practices guide](https://agentskills.io/skill-creation/best-practices) is worth reading in full. Here's what mattered most for ours:

- **Add what the agent lacks; cut what it knows.** No paragraph about what an index is. A sharp paragraph about `CREATE INDEX CONCURRENTLY` failing *inside a transaction*, which Alembic, Django and Rails all open by default.
- **Gotchas are the highest-value content.** These are environment-specific facts that defy reasonable assumptions: "a failed `CREATE INDEX CONCURRENTLY` leaves an `INVALID` index behind." Every time you correct the agent, add a gotcha.
- **Use a checklist for multi-step work.** Our 7-step checklist stops the model from skipping the table-size check, which is exactly the step that turns a generic answer into a judgment.
- **Give defaults, not menus.** "Use expand/contract", not "you could use expand/contract, or a shadow table, or gh-ost, or…".
- **Prefer procedures over declarations.** Teach *how to review any migration*, not the answer for one.
- **Calibrate control.** Be prescriptive where mistakes are costly ("Never approve a migration you could not lint"). Leave room for judgment elsewhere.
- **Use templates for output.** `assets/review-comment.md` gives every review the same shape: verdict, findings table, safer SQL, rollout and rollback.
- **Write the hand-offs.** If your skill is likely to be loaded alongside another, say who goes first and what carries over (3.9).

---

## Part 7: Production concerns

### Lifecycle: how long a skill stays loaded

By default a loaded skill stays active for the rest of the session: its tools stay declared, and its instructions stay in the transcript. `SkillLifecycleConfig` changes that:

```python
from google.adk.tools.skill_toolset import (
    SkillLifecycleConfig, SkillLifecycleMode, SkillToolset)

SkillToolset(
    skills=skills,
    lifecycle_config=SkillLifecycleConfig(
        default_mode=SkillLifecycleMode.BOUNDED,   # at most N at once, LRU-evicted
        max_active_skills=3,
        skill_overrides={"release-notes": SkillLifecycleMode.EPHEMERAL},  # one turn only
    ),
)
```

- **PERSISTENT** (the default) stays until it's unloaded.
- **BOUNDED** counts toward `max_active_skills`. Loading past the cap evicts the least recently loaded skill, and the model is told in the `unloaded_skills` field of the `load_skill` response.
- **EPHEMERAL** is released when the turn ends, and the `load_skill` response says so in a `lifecycle_notice`. Great for one-shot skills like release notes.

**What the feature flag does and doesn't gate.** This is easy to get wrong, so here's what ADK 2.16.1 actually does (pinned by a test in the repo). The modes, the cap and `revalidate_skills` are all driven by `SkillLifecycleConfig` and work **without** `ADK_ENABLE_SKILL_LIFECYCLE=1`. The experimental flag adds two things:

- the **`unload_skill` tool**, so the model can release a skill it's done with;
- **pruning:** later requests replace a released skill's `load_skill` response with a short "this skill has been unloaded" notice. The stored session events keep the original.

Without the flag, a released skill's **tools** disappear but its **instructions** stay in the history. In long sessions, or anywhere a stale rule could mislead the model, turn the flag on alongside BOUNDED or EPHEMERAL.

### Skills that change while sessions are live

A loaded skill is a snapshot in the transcript. `SkillLifecycleConfig(revalidate_skills=True)` hashes each active skill at load time and, on every request, re-states any skill whose definition has changed. Like the modes, it doesn't need the feature flag. It costs a registry lookup per active skill per turn and changes the prompt when it fires, so turn it on when skills ship separately from the agent.

### Registries and remote skills

For skills shared across teams, implement `SkillRegistry` (`get_skill`, `search_skills`, and optionally `search_tool_description` to coach the model on query syntax), or use the built-in `GCPSkillRegistry`. The toolset adds a `search_skills` tool, fetches skills on demand with a per-turn cache, and gives local skills priority on name collisions. For simpler setups, `load_skill_from_gcs_dir` deploys skills to a bucket independently of the agent.

### Sandboxing and approval

To recap 3.7 as a deployment checklist:

- use a container or remote-sandbox executor that doesn't inherit host secrets;
- restrict network egress;
- set CPU, memory and time limits;
- gate every script that isn't known to be read-only with a `before_tool_callback` and ADK's tool confirmation;
- wrap mutating live tools as `FunctionTool(..., require_confirmation=...)`;
- review third-party skills like dependencies.

### Observability

ADK emits telemetry spans for skill loads, resource loads and script runs, named after the skill. They record whether the requested skill or path *actually existed*, which makes hallucinated skill names and paths easy to find in your traces.

### Test skills like code

The companion repo's `tests/test_skills.py` runs offline in about a second and covers the failures I hit most:

- **Loading:** every skill loads, and `list_skills_in_dir(on_error=...)` drops none of them silently.
- **Budgets:** descriptions and bodies fit the spec's limits.
- **Dangling paths:** every `references/…`, `assets/…` and `scripts/…` path that SKILL.md mentions actually exists.
- **State placeholders:** every one is optional (`{key?}`).
- **The script:** its success, quiet and error paths behave as documented.
- **Disclosure order:** no `get_table_stats` before `load_skill`, state rendered into the body, the script returning clean JSON.
- **Approval:** an unlisted script waits for approval and runs after it; the allowlisted linter runs without asking.
- **Lifecycle:** EPHEMERAL releases without the flag, and instructions linger without it.
- **Harness logic:** parallel calls, late loads, budget exhaustion, failed calls.
- **ADK's evaluator:** the trajectory evaluator scores the evalset as intended.

Most of these run through the real ADK runner with a **scripted model**, a 40-line `BaseLlm` subclass that replays fixed tool calls (including parallel ones). It's the cheapest way to regression-test skill wiring without paying for tokens or fighting nondeterminism. Keep the live trigger eval for description changes, `adk eval` for end-to-end behavior, and the offline suite for everything else.

---

## TL;DR: a checklist

1. **One skill = one coherent job.** Not "database stuff". "Review a migration for production safety."
2. **Write the description last, and test it.** Imperative, intent-first, a little pushy, with explicit boundaries. Under 1024 characters, and ideally under ~150 tokens.
3. **Build ~20 eval queries** with real near-misses, plus a few composition queries. Split 60/40 once. Optimize on train, choose on validation, confirm on fresh queries. Pin the model.
4. **In ADK, choose EAGER vs LAZY deliberately**, and evaluate in the mode you ship.
5. **Keep SKILL.md under 500 lines.** Workflow, gotchas, severity rules and hand-offs go in the body. Everything else goes in references, **with a condition for when to read each one**.
6. **Assets are for using, not reading:** templates for the model, data for scripts.
7. **Scripts are for agents:** no prompts, a closed `--help`, actionable errors, JSON on stdout, a quiet stderr, documented exit codes. They run next to the skill, not next to the user's code.
8. **Treat scripts as untrusted execution:** sandbox them without host secrets, bound their resources, close their flags, and put anything that isn't read-only behind human approval.
9. **Use `adk_additional_tools`** for live capabilities a skill unlocks, with `require_confirmation` on anything that mutates.
10. **Use `adk_inject_state`** for team context, with `{key?}` placeholders only.
11. **Plan for long sessions:** BOUNDED or EPHEMERAL lifecycles plus the `SKILL_LIFECYCLE` flag for pruning, or event compaction.
12. **Don't promise cache savings below the model's cache minimum.** Measure with real token counts.
13. **Test in three layers:** offline with a scripted model, `adk eval` for trajectories, and the trigger harness for descriptions.

---

## Resources

- Companion code (agent, skills, approval gate, trigger harness, ADK eval sets, trace tool, tests): the `cognetics-adk-skills` repository accompanying this article
- Agent Skills specification: https://agentskills.io/specification
- Optimizing skill descriptions: https://agentskills.io/skill-creation/optimizing-descriptions
- Best practices for skill creators: https://agentskills.io/skill-creation/best-practices
- Using scripts in skills: https://agentskills.io/skill-creation/using-scripts
- ADK Python source, `src/google/adk/skills/` and `src/google/adk/tools/skill_toolset.py`: https://github.com/google/adk-python
- ADK skills guide: `docs/guides/skills/skill/index.md` in the ADK Python repo

*Verified against google-adk 2.16.1 and google-genai 3.9.0. Token counts are from the google-genai local tokenizer for Gemini 3 (`gemini-3-flash-preview`); exact counts vary slightly by model, so use `client.models.count_tokens` for yours. The skills package is still marked experimental in its README, so check the changelog before you upgrade, then run the repo's offline tests.*
