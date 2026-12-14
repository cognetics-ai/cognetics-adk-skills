"""Measures how reliably a skill's description makes an ADK agent load it.

Implements the method from agentskills.io "Optimizing skill descriptions":
labelled should/should-not queries, several runs per query, a trigger-rate
threshold, and a fixed train/validation split.

Each run is a fresh session on the real agent. The run stops as soon as the
outcome is known (the model calls `load_skill` for the skill, answers without
it, or runs out of call budget), so a run usually costs one or two model calls
and never executes the skill. Parallel `load_skill` calls in one response are
all counted.

A third split, composition, holds queries that need two skills in one turn
(review a migration AND write its release notes). Those runs continue past the
first load until every expected skill is loaded, so the first skill's tools do
run.

  export GOOGLE_API_KEY=...            # or Vertex AI env vars
  python evals/run_trigger_eval.py                          # current SKILL.md
  python evals/run_trigger_eval.py --description-file evals/description_v1.txt
  python evals/run_trigger_eval.py --mode lazy --runs 5 --out report.json
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import pathlib
import sys
from typing import Callable

from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.agents.run_config import RunConfig
from google.adk.runners import InMemoryRunner
from google.adk.skills import Frontmatter
from google.adk.skills import Skill
from google.adk.skills import load_skills_from_dir
from google.adk.tools.skill_toolset import SkillDiscoveryMode
from google.genai import types

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from release_copilot.agent import MODEL  # noqa: E402
from release_copilot.agent import SKILLS_DIR  # noqa: E402
from release_copilot.agent import build_agent  # noqa: E402
from release_copilot.agent import build_skill_toolset  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_SKILL = "migration-safety-review"


@dataclasses.dataclass
class QueryResult:
  query: str
  should_trigger: bool
  triggers: int
  runs: int
  expected_skills: list[str]

  @property
  def trigger_rate(self) -> float:
    return self.triggers / self.runs

  def passed(self, threshold: float) -> bool:
    hit = self.trigger_rate > threshold
    return hit if self.should_trigger else not hit


def skills_with_description(skill_name: str, description: str | None):
  """Loads the skills, swapping in a candidate description for one of them."""
  skills = load_skills_from_dir(SKILLS_DIR)
  if description is None:
    return skills
  out = []
  for skill in skills:
    if skill.name == skill_name:
      fm = skill.frontmatter.model_dump(by_alias=True)
      fm["description"] = description.strip()
      # model_validate re-runs the spec checks (1-1024 chars, etc.).
      skill = Skill(
          frontmatter=Frontmatter.model_validate(fm),
          instructions=skill.instructions,
          resources=skill.resources,
      )
    out.append(skill)
  return out


async def skills_loaded(
    runner: InMemoryRunner,
    query: str,
    stop_when: set[str],
    max_llm_calls: int = 4,
) -> set[str]:
  """Runs one fresh turn and returns the skills the agent loaded in it.

  Stops as soon as every skill in `stop_when` is loaded (the decision is made,
  so nothing more needs to run), when the agent answers, or when it reaches
  `max_llm_calls`. Running out of budget is a legitimate outcome: the agent
  did not load the skill within it.
  """
  session = await runner.session_service.create_session(
      app_name=runner.app_name, user_id="eval"
  )
  events = runner.run_async(
      user_id="eval",
      session_id=session.id,
      new_message=types.Content(role="user", parts=[types.Part(text=query)]),
      run_config=RunConfig(max_llm_calls=max_llm_calls),
  )
  loaded: set[str] = set()
  try:
    async for event in events:
      # ADK reports a failed model call (no key, quota, safety) as an event
      # with error_code set that also counts as a final response. Without
      # this check it would be scored as "answered without the skill".
      if event.error_code == LlmCallsLimitExceededError.__name__:
        return loaded  # out of budget: whatever loaded so far is the answer
      if event.error_code:
        raise RuntimeError(f"{event.error_code}: {event.error_message}")
      # One response can carry several parallel calls: read all of them.
      for call in event.get_function_calls():
        if call.name == "load_skill":
          loaded.add(str((call.args or {}).get("skill_name")))
      if stop_when <= loaded or event.is_final_response():
        return loaded
  except LlmCallsLimitExceededError:  # some paths raise instead of yielding
    return loaded
  finally:
    await events.aclose()
  return loaded


async def triggered_once(
    runner: InMemoryRunner, query: str, skill: str, max_llm_calls: int = 4
) -> bool:
  """True if the agent loads `skill` in this turn, within the call budget."""
  return skill in await skills_loaded(runner, query, {skill}, max_llm_calls)


async def evaluate(
    queries: list[dict],
    make_runner: Callable[[], InMemoryRunner],
    skill: str,
    runs: int,
    concurrency: int,
    max_llm_calls: int,
) -> list[QueryResult]:
  """Scores each query over `runs` fresh sessions.

  A query is either {"query", "should_trigger"} (about `skill` alone) or
  {"query", "expected_skills": [...]} (composition: all must load).
  """
  sem = asyncio.Semaphore(concurrency)
  runner = make_runner()

  async def one(query: str, expected: set[str]) -> bool:
    # A crashed run (bad key, quota) is not a "did not trigger": let it raise
    # rather than quietly dragging the pass rate down.
    async with sem:
      loaded = await skills_loaded(runner, query, expected, max_llm_calls)
      return expected <= loaded

  results = []
  for q in queries:
    expected = set(q.get("expected_skills") or [skill])
    hits = await asyncio.gather(
        *(one(q["query"], expected) for _ in range(runs))
    )
    results.append(
        QueryResult(
            query=q["query"],
            should_trigger=q.get("should_trigger", True),
            triggers=sum(hits),
            runs=runs,
            expected_skills=sorted(expected),
        )
    )
  return results


def report(name: str, results: list[QueryResult], threshold: float) -> dict:
  passed = [r for r in results if r.passed(threshold)]
  pos = [r for r in results if r.should_trigger]
  neg = [r for r in results if not r.should_trigger]
  print(f"\n{name}: {len(passed)}/{len(results)} passed")
  for r in results:
    mark = "PASS" if r.passed(threshold) else "FAIL"
    want = "should   " if r.should_trigger else "shouldn't"
    if r.expected_skills != [DEFAULT_SKILL] and r.should_trigger:
      want = "+".join(r.expected_skills)
    print(f"  {mark}  {want} {r.trigger_rate:4.0%}  {r.query[:90]}")
  return {
      "pass_rate": len(passed) / len(results),
      "recall": sum(r.passed(threshold) for r in pos) / max(1, len(pos)),
      "specificity": sum(r.passed(threshold) for r in neg) / max(1, len(neg)),
      "queries": [dataclasses.asdict(r) | {"trigger_rate": r.trigger_rate}
                  for r in results],
  }


def main() -> None:
  p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  p.add_argument("--skill", default=DEFAULT_SKILL)
  p.add_argument("--description-file", type=pathlib.Path)
  p.add_argument("--train", type=pathlib.Path,
                 default=HERE / "trigger_queries.train.json")
  p.add_argument("--validation", type=pathlib.Path,
                 default=HERE / "trigger_queries.validation.json")
  p.add_argument("--composition", type=pathlib.Path,
                 default=HERE / "trigger_queries.composition.json",
                 help="Queries that need several skills; skip with ''.")
  p.add_argument("--runs", type=int, default=3)
  p.add_argument("--threshold", type=float, default=0.5)
  p.add_argument("--mode", choices=["eager", "lazy"], default="eager")
  p.add_argument("--model", default=MODEL)
  p.add_argument("--concurrency", type=int, default=4)
  p.add_argument("--max-llm-calls", type=int, default=4,
                 help="Budget per run for train/validation (composition x3).")
  p.add_argument("--out", type=pathlib.Path)
  args = p.parse_args()

  description = (
      args.description_file.read_text(encoding="utf-8")
      if args.description_file else None
  )
  skills = skills_with_description(args.skill, description)
  current = next(s for s in skills if s.name == args.skill).description
  print(f"description ({len(current)} chars): {current}")

  mode = SkillDiscoveryMode[args.mode.upper()]

  def make_runner() -> InMemoryRunner:
    toolset = build_skill_toolset(skills=skills, discovery_mode=mode)
    agent = build_agent(skill_toolset=toolset, model=args.model)
    return InMemoryRunner(agent=agent, app_name="trigger_eval")

  out = {"description": current, "mode": args.mode, "runs": args.runs}
  splits = [("train", args.train, args.max_llm_calls),
            ("validation", args.validation, args.max_llm_calls)]
  if args.composition and str(args.composition):
    # Composition runs go past the first load, so the first skill's tools
    # (scripts included) really execute. Give them a bigger budget.
    splits.append(("composition", args.composition, args.max_llm_calls * 3))
  for name, path, budget in splits:
    queries = json.loads(path.read_text(encoding="utf-8"))
    results = asyncio.run(
        evaluate(queries, make_runner, args.skill, args.runs,
                 args.concurrency, budget)
    )
    out[name] = report(name, results, args.threshold)

  if args.out:
    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nwrote {args.out}")


if __name__ == "__main__":
  main()
