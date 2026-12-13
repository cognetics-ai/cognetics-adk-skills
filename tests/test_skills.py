"""Offline checks for the skills: no API key, no network.

Run: pytest -q
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
import subprocess
import sys

import pytest
from google.adk.runners import InMemoryRunner
from google.adk.skills import list_skills_in_dir
from google.adk.skills import load_skills_from_dir
from google.genai import types

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from evals.run_trigger_eval import skills_with_description  # noqa: E402
from evals.run_trigger_eval import triggered_once  # noqa: E402
from release_copilot.agent import SKILLS_DIR  # noqa: E402
from release_copilot.agent import build_agent  # noqa: E402
from tools.scripted_model import ScriptedModel  # noqa: E402

SKILL = "migration-safety-review"
LINTER = SKILLS_DIR / SKILL / "scripts" / "lint_migration.py"
FC = types.Part.from_function_call


# --- 1. The skills follow the spec and ADK's loader ---------------------------


def test_every_skill_loads_and_none_is_silently_skipped():
  problems = {}
  listed = list_skills_in_dir(SKILLS_DIR, on_error=problems.__setitem__)
  assert problems == {}
  assert set(listed) == {s.name for s in load_skills_from_dir(SKILLS_DIR)}


@pytest.mark.parametrize("skill", load_skills_from_dir(SKILLS_DIR),
                         ids=lambda s: s.name)
def test_skill_respects_spec_budgets(skill):
  assert len(skill.description) <= 1024
  # Spec guidance: keep SKILL.md under 500 lines / ~5k tokens.
  assert len(skill.instructions.splitlines()) < 500
  assert len(skill.instructions) / 4 < 5000


@pytest.mark.parametrize("skill", load_skills_from_dir(SKILLS_DIR),
                         ids=lambda s: s.name)
def test_every_file_the_instructions_mention_exists(skill):
  bundled = {
      *(f"references/{n}" for n in skill.resources.list_references()),
      *(f"assets/{n}" for n in skill.resources.list_assets()),
      *(f"scripts/{n}" for n in skill.resources.list_scripts()),
  }
  mentioned = set(
      re.findall(r"(?:references|assets|scripts)/[\w./-]+\w", skill.instructions)
  )
  assert mentioned <= bundled, f"dangling paths: {mentioned - bundled}"


def test_state_placeholders_are_all_optional():
  """With adk_inject_state, a bare {key} raises if the key is missing."""
  skill = next(s for s in load_skills_from_dir(SKILLS_DIR) if s.name == SKILL)
  assert skill.frontmatter.metadata["adk_inject_state"] is True
  for placeholder in re.findall(r"\{([A-Za-z_][\w:]*\??)\}", skill.instructions):
    assert placeholder.endswith("?"), f"{{{placeholder}}} should be optional"


# --- 2. The script behaves well for an agent ---------------------------------


def _lint(*args: str) -> subprocess.CompletedProcess:
  return subprocess.run(
      [sys.executable, str(LINTER), *args], capture_output=True, text=True
  )


def test_linter_flags_the_classic_outage():
  sql = (
      "ALTER TABLE orders ADD COLUMN shipped_at timestamptz DEFAULT now();\n"
      "CREATE INDEX idx ON orders (shipped_at);"
  )
  out = _lint("--dialect", "postgres", "--sql", sql)
  assert out.returncode == 0 and out.stderr == ""
  rules = {f["rule"] for f in json.loads(out.stdout)["findings"]}
  assert rules == {
      "pg-add-column-volatile-default",
      "pg-index-not-concurrent",
      "pg-lock-timeout-missing",
  }


def test_linter_is_quiet_on_a_safe_migration():
  sql = (
      "SET lock_timeout = '5s';\n"
      "ALTER TABLE orders ADD COLUMN note text;\n"
      "CREATE INDEX CONCURRENTLY idx ON orders (note);"
  )
  out = _lint("--dialect", "postgres", "--sql", sql)
  assert json.loads(out.stdout)["findings"] == []


def test_linter_errors_tell_the_agent_what_to_do():
  out = _lint("--dialect", "postgres", "--sql-file", "/nope.sql")
  assert out.returncode == 2
  assert "pass the SQL text with --sql" in out.stderr


# --- 3. Progressive disclosure, observed through the real runtime ------------


async def _run(script, state=None):
  model = ScriptedModel(script=script)
  runner = InMemoryRunner(agent=build_agent(model=model), app_name="t")
  session = await runner.session_service.create_session(
      app_name="t", user_id="u", state=state or {}
  )
  async for _ in runner.run_async(
      user_id="u",
      session_id=session.id,
      new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
  ):
    pass
  return model.requests


def test_disclosure_tiers():
  requests = asyncio.run(
      _run(
          [
              FC(name="load_skill", args={"skill_name": SKILL}),
              FC(
                  name="run_skill_script",
                  args={
                      "skill_name": SKILL,
                      "file_path": "scripts/lint_migration.py",
                      "args": {"dialect": "postgres", "sql": "DROP TABLE t;"},
                  },
              ),
              types.Part(text="done"),
          ],
          state={"db_engine": "PostgreSQL", "db_version": "16"},
      )
  )
  first, after_load, after_script = requests

  # L1: names + descriptions only; the body is not in the prompt.
  system = first.config.system_instruction
  assert "<name>\nmigration-safety-review\n</name>" in system
  assert "Migration safety review" not in system  # the H1 of the body
  # The skill's own tool is hidden until the skill is active.
  assert "get_table_stats" not in first.tools_dict

  # L2: load_skill returns the body (state injected) and a resource manifest.
  loaded = after_load.contents[-1].parts[0].function_response.response
  assert "- Database engine: PostgreSQL" in loaded["instructions"]
  assert "references/postgres.md" in loaded["resources"]
  assert "get_table_stats" in after_load.tools_dict

  # L3: the script ran next to its assets and returned clean JSON.
  ran = after_script.contents[-1].parts[0].function_response.response
  assert ran["status"] == "success", ran
  assert json.loads(ran["stdout"])["summary"]["blocker"] == 1


# --- 4. The trigger-eval harness detects triggering correctly ----------------


def _runner(script):
  model = ScriptedModel(script=script)
  return InMemoryRunner(agent=build_agent(model=model), app_name="t")


def test_harness_counts_a_load_as_a_trigger():
  runner = _runner([FC(name="load_skill", args={"skill_name": SKILL})])
  assert asyncio.run(triggered_once(runner, "q", SKILL)) is True


def test_harness_counts_a_direct_answer_as_no_trigger():
  runner = _runner([types.Part(text="Just add an index.")])
  assert asyncio.run(triggered_once(runner, "q", SKILL)) is False


def test_harness_counts_the_sibling_skill_as_no_trigger():
  runner = _runner([FC(name="load_skill", args={"skill_name": "release-notes"})])
  assert asyncio.run(triggered_once(runner, "q", SKILL)) is False


def test_harness_refuses_to_score_a_failed_model_call():
  from google.adk.models.llm_response import LlmResponse

  class BrokenModel(ScriptedModel):
    async def generate_content_async(self, llm_request, stream=False):
      yield LlmResponse(error_code="RESOURCE_EXHAUSTED", error_message="quota")

  runner = InMemoryRunner(
      agent=build_agent(model=BrokenModel(script=[])), app_name="t"
  )
  with pytest.raises(RuntimeError, match="RESOURCE_EXHAUSTED"):
    asyncio.run(triggered_once(runner, "q", SKILL))


def test_candidate_descriptions_are_validated():
  skills = skills_with_description(SKILL, "Reviews database migrations.")
  assert next(s for s in skills if s.name == SKILL).description == (
      "Reviews database migrations."
  )
  with pytest.raises(ValueError):
    skills_with_description(SKILL, "x" * 1025)


def test_eval_split_is_balanced_and_disjoint():
  evals = ROOT / "evals"
  train = json.loads((evals / "trigger_queries.train.json").read_text())
  val = json.loads((evals / "trigger_queries.validation.json").read_text())
  assert not {q["query"] for q in train} & {q["query"] for q in val}
  for split in (train, val):
    positives = sum(q["should_trigger"] for q in split)
    assert positives == len(split) - positives
