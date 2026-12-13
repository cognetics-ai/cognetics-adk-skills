# Agent Skills in Google ADK 2.x: How Progressive Disclosure Really Works, and How to Write Skills That Actually Get Used

*From your first SKILL.md to the internals of `SkillToolset`, with a real migration-review agent, measured token costs, and an eval harness for the one field that decides everything: the description.*

---

Every team that builds an agent hits the same wall. It starts with a clean system prompt. Then someone adds the database runbook, then the release checklist, then the incident template, then "oh, and never do X in prod." Six months later the prompt is 8,000 tokens, every request pays for all of it, and the model has trouble telling which of the 40 rules applies to the question in front of it.

**Agent Skills** are the open format built to fix this, and Google's Agent Development Kit (ADK) supports them natively in Python. A skill is a folder of expertise that the agent loads *only when the task calls for it*. The idea fits in one sentence. The details are where skills succeed or quietly fail. Why didn't my skill trigger? Why did the model invent a file path? Why did my prompt cache stop hitting?

This article starts with the basics and works down into the code. By the end you'll know:

- what the Agent Skills spec requires, and why it is shaped the way it is;
- exactly how ADK implements **progressive disclosure**, tier by tier, down to the tool responses the model receives;
- when to use **references**, **assets** and **scripts**, and what ADK does with each;
- how to **optimize a skill's description** with a train/validation eval, implemented in ADK;
- the production knobs: lifecycle, registries, sandboxes, caching and testing.

Everything here was checked against the `google-adk` 2.16.1 source, and every code sample comes from a companion repo you can run. Most of it runs without an API key.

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

`SKILL.md` is YAML frontmatter followed by Markdown:

```markdown
---
name: migration-safety-review
description: Review a database schema migration for production safety ... Use this skill whenever ...
---

# Migration safety review
Step-by-step instructions the agent follows once it decides to use the skill.
```

The [specification](https://agentskills.io/specification) is short. The fields that matter:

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

The model always pays for Tier 1 across all skills. It pays for Tier 2 only for the skill it picked, and for Tier 3 only for the specific files the current task needs. A catalog of twenty skills costs roughly what one runbook used to.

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

- It's **specialized**. The model knows SQL, but the lock semantics, the version-specific exceptions and your team's rollout rules are easy to get wrong.
- It's **occasional**. Most conversations with a dev-productivity agent aren't about migrations, so it shouldn't sit in every prompt.
- It has **all three kinds of resources**: engine-specific reference docs, a review template, and a linter worth running instead of re-deriving.

Our agent is **Release Copilot**, with two skills:

```
release_copilot/
├── agent.py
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

### Wiring it up in ADK

This is all the code it takes:

```python
import pathlib
from google.adk.agents import Agent
from google.adk.code_executors.unsafe_local_code_executor import UnsafeLocalCodeExecutor
from google.adk.skills import load_skills_from_dir
from google.adk.tools.skill_toolset import SkillDiscoveryMode, SkillToolset

from .tools import get_table_stats

skill_toolset = SkillToolset(
    skills=load_skills_from_dir(pathlib.Path(__file__).parent / "skills"),
    additional_tools=[get_table_stats],          # unlocked by a skill, see later
    discovery_mode=SkillDiscoveryMode.EAGER,     # small catalog: inline Tier 1
    code_executor=UnsafeLocalCodeExecutor(),     # local dev only!
)

root_agent = Agent(
    name="release_copilot",
    model="gemini-3.5-flash",
    instruction=(
        "You are Release Copilot, a pragmatic staff engineer who helps the team"
        " ship. When a skill applies, load it and follow it; otherwise answer"
        " from your own knowledge."
    ),
    tools=[skill_toolset],
)
```

Run `adk web`, paste the migration above, and the agent loads the skill, lints the SQL, reads the Postgres reference, checks the table size, and answers with a structured review that says **BLOCK**. The rest of this article explains how each of those steps happens and how to make them happen reliably.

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
- **`unload_skill(skill_name)`**: only with the experimental lifecycle feature.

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

- If no code executor is configured, or no skill has a `scripts/` folder, `run_skill_script` is **removed** from the tool list and the instruction tells the model it can read scripts but not run them.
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

Measured on Release Copilot (rough 4-characters-per-token estimates):

- Fixed skills preamble: about **510 tokens** (LAZY) or **580 tokens** (EAGER).
- Catalog for our two skills: about **330 tokens**. The migration description alone is ~170 tokens, so it's a long one. Keep yours lean.
- LAZY pays that catalog cost as a tool response, plus **one extra model round trip**, on every task that needs a skill.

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

- **The body arrives as a tool response, not in the system instruction.** The system prompt and tool list stay byte-identical across turns, so context caching keeps hitting. (Additional tools are the exception; see 3.7.)
- **A resource manifest is included.** The model sees the exact list of files it can request, which sharply cuts down on invented paths like `references/postgresql.md`.
- **State injection happens at load time.** Our SKILL.md contains `Database engine: {db_engine?}`, and the team's config in session state fills it in. The `?` makes it optional: a missing key becomes an empty string instead of an error.

> ⚠️ **Gotcha:** with `adk_inject_state: true`, every `{identifier}` in the body is treated as a state lookup, and a bare `{key}` whose key is missing **raises**. Use `{key?}`, keep JSON examples out of identifier-shaped braces, and add a test (the companion repo has one). Strings like `{"a": 1}` are left alone because they aren't identifiers.

### 3.5 Tier 3: `load_skill_resource`, plus guards against hallucinated paths

`load_skill_resource` routes on the path prefix: `references/...`, `assets/...` or `scripts/...` (the last returns the script source, for when the model needs to read it). Anything else returns `INVALID_RESOURCE_PATH`.

Two behaviors are worth knowing:

- **Binary files are shown, not dumped.** If the resource is `bytes` (say, `assets/architecture.png`), the tool returns a short status, and on the next request the toolset appends the file as `inline_data` with a guessed MIME type. A multimodal model can actually *look at* a diagram you ship with the skill.
- **Hallucinated paths fail fast.** ADK counts not-found lookups per invocation. The first returns `RESOURCE_NOT_FOUND`. The second, *whatever path it tries*, returns `RESOURCE_NOT_FOUND_FATAL` with "Do not retry any path — report the error to the user and stop." `run_skill_script` does the same with `SCRIPT_NOT_FOUND_FATAL`. Without this, a confused model can burn a whole turn guessing filenames.

### 3.6 Tier 3: how scripts actually run

Scripts are where skills go beyond prompt engineering. They're also where most of the surprises live. `run_skill_script` takes structured arguments, never a shell string:

```python
run_skill_script(
    skill_name="migration-safety-review",
    file_path="scripts/lint_migration.py",
    args={"dialect": "postgres", "sql": "ALTER TABLE ..."},   # → --dialect postgres --sql "ALTER TABLE ..."
    short_options={"v": "1"},                                  # → -v 1
    positional_args=["extra"],                                 # → -- extra
)
```

(ADK used to accept a free-form `command` in environment mode. Since 2.14 it's rejected with `INVALID_ARGUMENTS`, which closed a prompt-injection hole.) Only `.py`, `.sh` and `.bash` are supported.

There are **two execution backends**, and they behave differently.

**With a `code_executor`** (for example `UnsafeLocalCodeExecutor`, `ContainerCodeExecutor`, `VertexAiCodeExecutor`, `GkeCodeExecutor`), ADK generates a *self-extracting Python wrapper*:

- **The whole skill travels with every call.** All references, assets and scripts are embedded in the wrapper, written to a fresh temp directory (with path-traversal checks), and the working directory is set to that **skill root**.
- **Python scripts run via `runpy`** with your argv. Shell scripts run via `subprocess` with `script_timeout` (default 300 s). Per the docstring, the timeout doesn't apply to Python scripts on this path.
- **Status comes from the exit code.** Exit code ≠ 0 means `"status": "error"`. Here's the subtle bit: **any stderr output alongside stdout downgrades a successful run to `"status": "warning"`.** If your script writes progress messages to stderr (good CLI practice), the model sees "warning" on every clean run. Keep stderr for real problems.
- **With `save_output_artifacts=True`**, any file the script creates or modifies is saved through the artifact service: 5 MiB per file, 16 MiB total, 50 files. Your script can produce a chart or a CSV the user can download.
- **The payload is the whole skill.** Above 16 MB of resources ADK logs a warning. Keep big datasets out of skills.

**With an `environment`** (`LocalEnvironment`, or sandbox integrations such as E2B, Daytona, Agent Engine and OpenSandbox), the skill is **materialized once** under `<skills_folder>/<skill-name>/`, with a `.adk_skill_hash` marker so it's only rewritten when the skill changes. Each run is `cd <skill_dir> && python3 scripts/x.py ...` and returns `stdout`, `stderr`, `exit_code` and `timed_out`.

On both paths **the working directory is the skill root**, so a script can open `assets/lint-rules.json` with a relative path. That's how our linter keeps its rules as data, editable without touching code.

Here's the practical consequence most people learn the hard way: **the script runs where the skill is, not where the user's code is.** In a sandbox, `--sql-file migrations/0042.sql` points at nothing. Our linter accepts the SQL text itself (`--sql`) and, if someone does pass a file that isn't there, says so in a way the model can act on:

```
Error: --sql-file 'migrations/0042.sql' not found. This script runs in a sandbox
holding only the skill folder; pass the SQL text with --sql instead.
```

> 🔒 **Security:** a skill script is code you're executing. `UnsafeLocalCodeExecutor` runs it on your machine with your permissions. Use a container, a remote sandbox or an isolated environment in anything shared, and review third-party skills the way you'd review a dependency. ADK enforces neither `allowed-tools` nor any permission model for scripts. It stores the field and leaves it alone.

### 3.7 Tools that appear only when a skill is active

This is one of ADK's most useful extensions to the spec:

```yaml
metadata:
  adk_additional_tools:
    - get_table_stats
```

You pass the actual function to the toolset (`additional_tools=[get_table_stats]`). It's **not declared to the model** until a skill that names it is active. On every request, `SkillToolset.get_tools()` reads the activated skills from session state and adds their tools. That's why the toolset disables ADK's per-invocation tool cache: the tool list can change mid-turn.

Our trace shows it happening:

```
#  tools declared to the model                                     new content (tokens)
1  load_skill, load_skill_resource, run_skill_script               <user message>
2  get_table_stats, load_skill, load_skill_resource, run_...       load_skill (1252)
3  get_table_stats, load_skill, load_skill_resource, run_...       run_skill_script (299)
4  get_table_stats, load_skill, load_skill_resource, run_...       load_skill_resource (835)
5  get_table_stats, load_skill, load_skill_resource, run_...       get_table_stats (19)
6  get_table_stats, load_skill, load_skill_resource, run_...       load_skill_resource (174)
```

Things to know:

- **Names must match exactly.** A name that matches nothing you passed is skipped *without a warning*. A name that collides with a core skill tool is logged as an error and skipped.
- **It costs a cache miss.** Tool declarations are part of the cached prefix, so the request after a tool appears misses the context cache. ADK keeps the new tools in insertion order so it happens once, not every turn. A skill without additional tools costs nothing here.
- It works with `BaseTool`s, plain functions, whole `BaseToolset`s (for example an MCP toolset) and even workflow nodes.

### 3.8 The whole picture, in numbers

Put it together and here is our migration review, request by request, measured by `tools/trace_disclosure.py` in the companion repo. It uses a scripted stand-in for Gemini, so it needs no API key, while the real ADK runner, toolset, state and executor do the work:

- **Every request** carries the ~580-token skills preamble plus the ~330-token catalog. That's the price of having the skills available at all.
- **Tier 2** cost 1,252 tokens, once.
- **Tier 3** pulled 1,327 tokens across four calls: the lint output (299), `postgres.md` (835), the table stats (19) and the review template (174).
- **Never loaded:** `mysql.md`, `expand-contract.md`, `lint-rules.json` (read by the script, never by the model), the script source, and the entire `release-notes` skill. That's about 3,500 tokens that never entered the context window.

All the skill content together is about 5,700 tokens. Pasted into the system prompt, it would cost that on *every* request, including "what's our on-call rotation?" With skills, an unrelated request pays about 900 tokens, and a migration review pays for exactly what it used.

---

## Part 4: References, assets, or scripts? Choosing where knowledge lives

Since a single tool fetches all three, the difference is about *intent*, and getting it right keeps both the model and future maintainers on track.

**Keep it in SKILL.md** when the agent needs it on *every* run of the skill: the workflow, the severity rules, and above all the **gotchas**. Our "fast DDL is not safe DDL" warning lives in the body because the model won't know to go looking for it. Spec guidance: under 500 lines and about 5,000 tokens.

**Use `references/`** for knowledge only *some* runs need. The key is to **tell the model exactly when to read each file**:

```markdown
- [ ] 4. Read the engine reference that matches step 2 to explain each finding:
      - PostgreSQL: `references/postgres.md`
      - MySQL / MariaDB: `references/mysql.md`
      Do not read both.
- [ ] 6. If any finding is a rename, a drop, or a type change, read
      `references/expand-contract.md` and propose the multi-deploy sequence.
```

"See references/ for details" makes the model guess. A condition makes it load the right thing. Keep references one level deep and focused. Our Postgres reference has one section per linter rule ID, so the script's output points the model straight to the right paragraph.

**Use `assets/`** for things that are *used, not read*: output templates, schemas, lookup tables, images. Assets can have two audiences:

- `assets/review-comment.md` is a **template for the model**. A concrete skeleton beats a prose description of the format, because models pattern-match well.
- `assets/lint-rules.json` is **data for the script**. The model never needs to load it, and it doesn't.

**Use `scripts/`** for anything deterministic, fiddly or repeated. If you notice the agent re-deriving the same logic every run, write it once and test it. Design scripts for an agent caller, which is a different user from a human:

- **Never prompt for input.** The agent runs in a non-interactive shell, and a script waiting on stdin will hang.
- **Make `--help` the documentation.** Use `argparse` with clear choices.
- **Write errors that say what to do next.** The message is the model's only guide for its next attempt.
- **Put structured JSON on stdout.** Diagnostics go to stderr, and only when something is actually wrong (see 3.6).
- **Keep output size predictable.** Our linter caps findings with `--max-findings`.
- **Document exit codes.** Ours: 0 means the lint ran (findings or not), 2 means bad input. A linter that *found problems* didn't *fail*. Returning non-zero would show the model `status: error` and invite a retry.

**Use `adk_additional_tools`** when the capability is a live system call (a metrics query, a ticket lookup) rather than code bundled with the skill. `get_table_stats` turns "this takes a lock" into "this locks a 412M-row table taking 1,850 writes/sec", which is what separates a warning from a blocker.

**Use `adk_inject_state`** for per-user or per-team context the skill should adapt to: the database engine, the deploy style, the developer's seniority.

A note on portability: the spec says `metadata` is a string-to-string map, and its reference parser turns every value into a string. ADK's `adk_inject_state: true` (a bool) and `adk_additional_tools` (a list) are typed ADK extensions. Other clients will safely ignore them, which is why ADK prefixes its keys with `adk_`. Just don't expect another runtime to honor them.

---

## Part 5: The description is the whole game

Back to the catch from Part 1. Because the model chooses skills from Tier 1 alone, **the `description` carries the entire burden of triggering**. A vague description means the skill never loads. An overly broad one means it hijacks requests it shouldn't touch. The Agent Skills project publishes a method for getting this right, [Optimizing skill descriptions](https://agentskills.io/skill-creation/optimizing-descriptions). Here's that method, implemented for ADK.

### 5.1 How the description reaches the model in ADK

Know your pipeline before you tune it:

- In **EAGER** mode, the name and description sit in the system instruction inside `<available_skills>`, next to every other skill's. **Your description competes with its siblings.** It's judged alongside the `release-notes` description, not on its own.
- In **LAZY** mode, the model first has to decide to call `list_skills`, based only on the generic preamble and your agent's own instruction. Your description can't help with that first decision.
- In both modes, the default system instruction tells the model it "MUST" load a relevant skill, and the agent's own instruction can reinforce that ("When a skill applies, load it"). But models often skip skills for tasks they think they can handle alone. A one-line question like "Will `CREATE UNIQUE INDEX` block writes?" is exactly where a weak description loses.

### 5.2 Writing principles

From the spec guide, with our example:

- **Use imperative phrasing.** "Use this skill when…", not "This skill does…". The model is deciding whether to act, so tell it when to act.
- **Describe user intent, not implementation.** Users don't say "run a lint." They say "is this safe to merge?"
- **Be a little pushy.** List contexts where the skill applies even when the user doesn't name the domain: "even if they never say 'review' or 'migration'."
- **Draw the boundary.** Say what the skill is *not* for, especially where it borders a sibling skill.
- **Stay concise.** The hard limit is 1024 characters. ADK enforces it, and descriptions grow during optimization.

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

Make the queries realistic: file names like `V42__drop_legacy_columns.sql`, backstory ("last time someone added a NOT NULL column we had a 20 min outage"), lowercase and typos ("anything I should worry abt?").

Then **split them, once, and freeze the split**: about 60% train, 40% validation, each with the same mix of positives and negatives. The companion repo has 12 train and 8 validation queries in `evals/`, and a test enforces that the sets are balanced and disjoint.

### 5.4 The harness, in ADK

A query passes if its **trigger rate** over several runs (3 is a good start) is above 0.5 for should-trigger queries and below it for should-not. In ADK, "triggered" has a precise meaning: *the model called `load_skill` with this skill's name before answering or loading something else*. Here's the core of `evals/run_trigger_eval.py`:

```python
async def triggered_once(runner, query: str, skill: str) -> bool:
    session = await runner.session_service.create_session(
        app_name=runner.app_name, user_id="eval")
    events = runner.run_async(
        user_id="eval", session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text=query)]),
        run_config=RunConfig(max_llm_calls=3),   # list_skills + load_skill + spare
    )
    try:
        async for event in events:
            if event.error_code:                  # see the gotcha below
                raise RuntimeError(f"{event.error_code}: {event.error_message}")
            for call in event.get_function_calls():
                if call.name == "load_skill":     # decision made, stop here
                    return (call.args or {}).get("skill_name") == skill
            if event.is_final_response():         # answered without the skill
                return False
        return False
    finally:
        await events.aclose()
```

Three details make it fast and honest:

- **Stop early.** The function-call event is yielded *before* the tool runs, so breaking out right then means the skill never executes. Most runs cost one or two model calls. That matters: 20 queries × 3 runs × several iterations adds up.
- **Use a fresh session per run.** Otherwise the second run sees the first run's loaded skill in session state.
- **Never score a failure as a "no".** This one bit me while building the harness. When the model call fails (no API key, quota, a safety block), ADK yields an event with `error_code` set, and that event also counts as `is_final_response()`. A naive harness records "answered without the skill", every should-not query passes, and you get a reassuring and completely fake score. Check `error_code` first.

The harness also takes a `--description-file`, so you can test candidate descriptions without editing `SKILL.md`. It rebuilds the skill through `Frontmatter.model_validate`, so the 1024-character limit is enforced on every candidate. Use `--mode lazy` to test the way you deploy.

### 5.5 The optimization loop

Following the spec's procedure:

1. **Evaluate** the current description on both train and validation.
2. **Study only the train failures.** Which should-trigger queries missed? Which near-misses fired?
3. **Revise by generalizing, not by pasting keywords.** If "Rails `change_column`" missed, the lesson isn't "add `change_column`". It's "the description only recognizes raw SQL, not migrations written in ORM code."
4. **Repeat** until the train set passes or progress stalls. About five iterations is usually enough. If you're stuck, try a structurally different description rather than another tweak.
5. **Pick the best iteration by validation pass rate.** That might not be the last one.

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

**v2, intent first, with boundaries:**

```yaml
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
```

What changed, and why each change generalizes:

- **It leads with the outcome** the user cares about (production safety, broken deploys), so "is this ok to merge?" and "how do I not cause an outage" match on intent.
- **It names migration *sources* as a category** ("a migration file from Alembic, Django, … or similar") rather than copying tokens from failed queries. That's the line between generalizing and overfitting.
- **It's pushy where it should be:** "even if they never say 'review' or 'migration'".
- **The last sentence draws the boundary** against the nearest neighbors: query writing and tuning, schema design, ORM usage.
- **The sibling skill draws its side too.** `release-notes` ends with "Do not use it to write a single commit message … or to review code or migrations for safety." In EAGER mode the model reads both descriptions together, so boundaries work best when both sides state them.

At 686 characters it's well under the limit. It's also ~170 tokens, paid on every request, so don't let it grow into a manual.

Once you have a winner, write 5–10 **fresh** queries the optimization never saw and run them as a final sanity check.

---

## Part 6: Writing the body: what the model needs after it says yes

A skill that triggers and then gives vague advice is still a failure. The spec's [best-practices guide](https://agentskills.io/skill-creation/best-practices) is worth reading in full. Here's what mattered most for ours:

- **Add what the agent lacks; cut what it knows.** No paragraph about what an index is. A sharp paragraph about `CREATE INDEX CONCURRENTLY` failing *inside a transaction*, which Alembic, Django and Rails all open by default.
- **Gotchas are the highest-value content.** These are environment-specific facts that defy reasonable assumptions: "a failed `CREATE INDEX CONCURRENTLY` leaves an `INVALID` index behind." Every time you correct the agent, add a gotcha.
- **Use a checklist for multi-step work.** Our 7-step checklist stops the model from skipping the table-size check, which is exactly the step that turns a generic answer into a judgment.
- **Give defaults, not menus.** "Use expand/contract", not "you could use expand/contract, or a shadow table, or gh-ost, or…". Mention alternatives only where they apply.
- **Prefer procedures over declarations.** Teach *how to review any migration*, not the answer for one.
- **Calibrate control.** Be prescriptive where mistakes are costly ("Never approve a migration you could not lint"). Leave room for judgment elsewhere.
- **Use templates for output.** `assets/review-comment.md` gives every review the same shape: verdict, findings table, safer SQL, rollout and rollback.

---

## Part 7: Production concerns

### Lifecycle: how long a skill stays loaded

By default a loaded skill stays active for the rest of the session: its tools stay declared, and its instructions stay in the transcript. ADK 2.10+ adds an **experimental** lifecycle (`ADK_ENABLE_SKILL_LIFECYCLE=1`):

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
- **BOUNDED** counts toward `max_active_skills`. Loading past the cap evicts the least recently loaded skill, and the model is told in the `unloaded_skills` field of the response.
- **EPHEMERAL** is released when the turn ends. That's great for one-shot skills like release notes.

With the feature on, the model also gets an `unload_skill` tool. Later requests **rewrite the unloaded skill's `load_skill` response** into a short "this skill has been unloaded" notice, so the model stops following rules for tools that no longer exist. The stored session events keep the original.

### Skills that change while sessions are live

A loaded skill is a snapshot in the transcript. `SkillLifecycleConfig(revalidate_skills=True)` hashes each active skill at load time and, on every request, re-states any skill whose definition has changed. It costs a registry lookup per active skill per turn and invalidates the prompt cache when it fires, so turn it on when skills ship separately from the agent.

### Registries and remote skills

For skills shared across teams, implement `SkillRegistry` (`get_skill`, `search_skills`, and optionally `search_tool_description` to coach the model on query syntax), or use the built-in `GCPSkillRegistry`. The toolset adds a `search_skills` tool, fetches skills on demand with a per-turn cache, and gives local skills priority on name collisions. For simpler setups, `load_skill_from_gcs_dir` deploys skills to a bucket independently of the agent.

### Observability

ADK emits telemetry spans for skill loads, resource loads and script runs, named after the skill. They record whether the requested skill or path *actually existed*, which makes hallucinated skill names and paths easy to find in your traces.

### Test skills like code

The companion repo's `tests/test_skills.py` runs offline in under a second and catches the failures I hit most:

- every skill loads, and `list_skills_in_dir(on_error=...)` drops none of them silently;
- descriptions and bodies fit the spec's budgets;
- **every `references/…`, `assets/…` and `scripts/…` path that SKILL.md mentions actually exists**, which catches invented paths at the source;
- every state placeholder is optional (`{key?}`);
- the script's success, quiet and error paths behave as documented;
- the disclosure order holds: no `get_table_stats` before `load_skill`, state rendered into the body, the script returning clean JSON. This runs through the real ADK runner with a **scripted model**, a ~30-line `BaseLlm` subclass that replays fixed tool calls. It's the cheapest way to regression-test skill wiring without paying for tokens or fighting nondeterminism.

Keep the live trigger eval for description changes, and the offline suite for everything else.

---

## TL;DR: a checklist

1. **One skill = one coherent job.** Not "database stuff". "Review a migration for production safety."
2. **Write the description last, and test it.** Imperative, intent-first, a little pushy, with explicit boundaries. Under 1024 characters, and ideally under ~150 tokens.
3. **Build ~20 eval queries** with real near-misses. Split them 60/40 once. Optimize on train, choose on validation, confirm on fresh queries.
4. **In ADK, choose EAGER vs LAZY deliberately**, and evaluate in the mode you ship.
5. **Keep SKILL.md under 500 lines.** Workflow, gotchas and severity rules go in the body. Everything else goes in references, **with a condition for when to read each one**.
6. **Assets are for using, not reading:** templates for the model, data for scripts.
7. **Scripts are for agents:** no prompts, `--help`, actionable errors, JSON on stdout, a quiet stderr, documented exit codes. And remember they run next to the skill, not next to the user's code.
8. **Use `adk_additional_tools`** for live capabilities a skill unlocks, and accept one cache miss when they appear.
9. **Use `adk_inject_state`** for team context, with `{key?}` placeholders only.
10. **Sandbox script execution** outside local development.
11. **Test offline** with a scripted model, and fail your eval loudly on `error_code`.

---

## Resources

- Companion code (agent, skills, eval harness, trace tool, tests): the `cognetics-adk-skills` repository accompanying this article
- Agent Skills specification: https://agentskills.io/specification
- Optimizing skill descriptions: https://agentskills.io/skill-creation/optimizing-descriptions
- Best practices for skill creators: https://agentskills.io/skill-creation/best-practices
- Using scripts in skills: https://agentskills.io/skill-creation/using-scripts
- ADK Python source, `src/google/adk/skills/` and `src/google/adk/tools/skill_toolset.py`: https://github.com/google/adk-python
- ADK skills guide: `docs/guides/skills/skill/index.md` in the ADK Python repo

*Examples verified against google-adk 2.16.1. The skills package is still marked experimental in its README, and the lifecycle features are behind a feature flag, so check the changelog before you upgrade.*
