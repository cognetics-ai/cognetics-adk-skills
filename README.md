# Agent Skills with Google ADK: companion code

Runnable companion to the article
[**Agent Skills in Google ADK 2.x: how progressive disclosure really works, and how to write skills that actually get used**](article/agent-skills-with-google-adk.md).

The example is **Release Copilot**, an ADK agent whose expertise lives in two
[Agent Skills](https://agentskills.io/specification):

- `migration-safety-review` reviews a schema migration for locks, table rewrites and
  rolling-deploy breakage. It uses every part of a skill: references, assets,
  a script, an additional tool, and session-state injection.
- `release-notes` is a small sibling. Its job is to compete for the trigger, so
  the description evals have a realistic near-miss.

```
release_copilot/
  agent.py                         # SkillToolset + Agent
  tools.py                         # get_table_stats (exposed only when the skill is active)
  skills/
    migration-safety-review/
      SKILL.md                     # L1 frontmatter + L2 instructions
      references/                  # L3: postgres.md, mysql.md, expand-contract.md
      assets/                      # L3: review-comment.md (for the model), lint-rules.json (for the script)
      scripts/lint_migration.py    # L3: run via run_skill_script
    release-notes/
evals/
  run_trigger_eval.py              # description trigger-rate eval (needs a Gemini key)
  trigger_queries.{train,validation}.json
  description_v0.txt, description_v1.txt
tools/
  trace_disclosure.py              # request-by-request view of what the model sees (no key)
  scripted_model.py                # deterministic stand-in for Gemini
tests/test_skills.py               # offline checks (no key)
```

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

The offline checks and the disclosure trace need no API key:

```bash
pytest -q
```

```bash
python tools/trace_disclosure.py
```

To chat with the agent, set a Gemini key or the Vertex AI variables, then:

```bash
export GOOGLE_API_KEY=...
adk web
```

To measure how reliably each description triggers the skill:

```bash
python evals/run_trigger_eval.py
```

```bash
python evals/run_trigger_eval.py --description-file evals/description_v0.txt --out v0.json
```

Set `RELEASE_COPILOT_MODEL` to evaluate with a different Gemini model.

> `UnsafeLocalCodeExecutor` runs skill scripts on your machine. It is for local
> development only; see the article for sandboxed options.
