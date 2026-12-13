"""Shows, request by request, what the model sees while it uses a skill.

No API key needed: a scripted stand-in for the model replays the tool calls a
real model would make, while the real ADK runtime (Runner, SkillToolset,
session state, code executor) does everything else. Each request the runtime
would have sent to Gemini is captured and summarized.

  python tools/trace_disclosure.py            # summary table
  python tools/trace_disclosure.py --dump out # also write each request to out/
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
from google.adk.models.llm_request import LlmRequest
from google.adk.runners import InMemoryRunner
from google.genai import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from release_copilot.agent import build_agent  # noqa: E402
from tools.scripted_model import ScriptedModel  # noqa: E402

SKILL = "migration-safety-review"
MIGRATION = """\
ALTER TABLE orders ADD COLUMN shipped_at timestamptz DEFAULT now();
CREATE INDEX idx_orders_shipped_at ON orders (shipped_at);"""

USER_PROMPT = (
    "We're about to merge this Alembic migration. It's fine to run during"
    " business hours, right?\n\n" + MIGRATION
)

# What a well-behaved model does after reading SKILL.md.
SCRIPT: list[types.Part] = [
    types.Part.from_function_call(
        name="load_skill", args={"skill_name": SKILL}
    ),
    types.Part.from_function_call(
        name="run_skill_script",
        args={
            "skill_name": SKILL,
            "file_path": "scripts/lint_migration.py",
            "args": {"dialect": "postgres", "sql": MIGRATION},
        },
    ),
    types.Part.from_function_call(
        name="load_skill_resource",
        args={"skill_name": SKILL, "file_path": "references/postgres.md"},
    ),
    types.Part.from_function_call(
        name="get_table_stats", args={"table_name": "orders"}
    ),
    types.Part.from_function_call(
        name="load_skill_resource",
        args={"skill_name": SKILL, "file_path": "assets/review-comment.md"},
    ),
    types.Part.from_text(
        text="## Migration review: BLOCK\n... (final review elided) ..."
    ),
]


def _tokens(text: str) -> int:
  """Rough token estimate (4 chars per token) - good enough to compare."""
  return max(1, len(text) // 4)


def _last_tool_response(req: LlmRequest) -> tuple[str, str]:
  for part in reversed(req.contents[-1].parts or []):
    if part.function_response:
      body = json.dumps(part.function_response.response, ensure_ascii=False)
      return part.function_response.name, body
    if part.inline_data:
      return "<inline binary>", ""
  return "<user message>", ""


async def main(dump: pathlib.Path | None) -> None:
  model = ScriptedModel(script=SCRIPT)
  agent = build_agent(model=model)
  runner = InMemoryRunner(agent=agent, app_name="trace")
  session = await runner.session_service.create_session(
      app_name="trace",
      user_id="dev",
      # Team context the skill pulls in via adk_inject_state.
      state={"db_engine": "PostgreSQL", "db_version": "16"},
  )
  async for _ in runner.run_async(
      user_id="dev",
      session_id=session.id,
      new_message=types.Content(
          role="user", parts=[types.Part.from_text(text=USER_PROMPT)]
      ),
  ):
    pass

  print(
      f"{'#':>2}  {'tools declared to the model':<66} {'sys tok':>7} "
      f"{'new content (tokens)':<40}"
  )
  for i, req in enumerate(model.requests, start=1):
    tools = sorted(req.tools_dict)
    sys_text = req.config.system_instruction or ""
    name, body = _last_tool_response(req)
    print(
        f"{i:>2}  {', '.join(tools):<66} {_tokens(sys_text):>7} "
        f"{name} ({_tokens(body) if body else '-'})"
    )
    if dump:
      dump.mkdir(parents=True, exist_ok=True)
      (dump / f"request_{i:02d}.txt").write_text(
          "=== SYSTEM INSTRUCTION ===\n"
          + sys_text
          + "\n\n=== TOOLS ===\n"
          + "\n".join(tools)
          + "\n\n=== LAST CONTENT ===\n"
          + (body or str(req.contents[-1].parts)),
          encoding="utf-8",
      )

  state = (
      await runner.session_service.get_session(
          app_name="trace", user_id="dev", session_id=session.id
      )
  ).state
  print("\nsession state after the turn:")
  for k, v in state.items():
    print(f"  {k} = {v!r}")


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("--dump", type=pathlib.Path, default=None)
  asyncio.run(main(parser.parse_args().dump))
