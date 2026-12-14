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


GEMINI_3_CACHE_MIN = 4096  # ADK ContextCacheConfig docs: Gemini 3 minimum


class TokenCounter:
  """Real Gemini 3 token counts when the SDK's local tokenizer is installed.

  `pip install "google-genai[local-tokenizer]"`. The local tokenizer for
  Gemini 3 needs no API key. Falls back to a 4-chars-per-token estimate,
  and says so. For exact per-model numbers use client.models.count_tokens.
  """

  def __init__(self, model: str = "gemini-3-flash-preview"):
    self.method = "estimate (4 chars/token)"
    self._tok = None
    try:
      import warnings

      from google.genai import local_tokenizer

      warnings.filterwarnings("ignore", module="google.genai.local_tokenizer")
      self._tok = local_tokenizer.LocalTokenizer(model_name=model)
      self.method = f"google-genai local tokenizer ({model})"
    except Exception:  # missing sentencepiece, offline, ...
      pass

  def text(self, text: str) -> int:
    if not text:
      return 0
    if self._tok is None:
      return max(1, len(text) // 4)
    return self._tok.count_tokens(text).total_tokens

  def request(self, req: LlmRequest) -> int:
    """Whole prompt: system instruction + tool declarations + history."""
    if self._tok is None:
      tools = json.dumps(
          [t.model_dump(exclude_none=True) for t in req.config.tools or []]
      )
      return self.text(
          (req.config.system_instruction or "")
          + tools
          + "".join(c.model_dump_json() for c in req.contents)
      )
    return self._tok.count_tokens(
        req.contents,
        config=types.CountTokensConfig(
            system_instruction=req.config.system_instruction,
            tools=req.config.tools,
        ),
    ).total_tokens


def _last_tool_response(req: LlmRequest) -> tuple[str, str]:
  for part in reversed(req.contents[-1].parts or []):
    if part.function_response:
      body = json.dumps(part.function_response.response, ensure_ascii=False)
      return part.function_response.name, body
    if part.inline_data:
      return "<inline binary>", ""
  return "<user message>", ""


async def main(dump: pathlib.Path | None) -> None:
  count = TokenCounter()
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

  print(f"token counts: {count.method}\n")
  print(
      f"{'#':>2}  {'skill tools declared':<24} {'prompt':>7}  "
      f"{'new content (tokens)'}"
  )
  for i, req in enumerate(model.requests, start=1):
    extra = sorted(
        t for t in req.tools_dict
        if t not in ("load_skill", "load_skill_resource", "run_skill_script",
                     "list_skills")
    )
    name, body = _last_tool_response(req)
    total = count.request(req)
    flag = "  <- over Gemini 3 cache minimum" if total >= GEMINI_3_CACHE_MIN else ""
    print(
        f"{i:>2}  {'core' + (' + ' + ', '.join(extra) if extra else ''):<24} "
        f"{total:>7}  {name} ({count.text(body) if body else '-'}){flag}"
    )
    if dump:
      dump.mkdir(parents=True, exist_ok=True)
      (dump / f"request_{i:02d}.txt").write_text(
          "=== SYSTEM INSTRUCTION ===\n"
          + (req.config.system_instruction or "")
          + "\n\n=== TOOLS ===\n"
          + "\n".join(sorted(req.tools_dict))
          + "\n\n=== LAST CONTENT ===\n"
          + (body or str(req.contents[-1].parts)),
          encoding="utf-8",
      )

  # What each tier costs on its own.
  from google.adk.skills import load_skills_from_dir
  from google.adk.skills.prompt import format_skills_as_xml
  from google.adk.tools.skill_toolset import _build_skill_system_instruction

  from release_copilot.agent import SKILLS_DIR

  skills = load_skills_from_dir(SKILLS_DIR)
  core = {"load_skill", "load_skill_resource", "run_skill_script"}
  print("\nper-tier cost:")
  row = lambda label, n: print(f"  {label:<44}{n:>6}")
  row("skills preamble (EAGER)", count.text(
      _build_skill_system_instruction(allowed_tools=core)))
  row("skills preamble (LAZY)", count.text(
      _build_skill_system_instruction(allowed_tools=core | {"list_skills"})))
  row(f"catalog XML, {len(skills)} skills", count.text(format_skills_as_xml(skills)))
  for sk in skills:
    row(f"{sk.name}: description", count.text(sk.description))
    row(f"{sk.name}: SKILL.md body", count.text(sk.instructions))
    res = sk.resources
    for kind, names, get in (
        ("references", res.list_references(), res.get_reference),
        ("assets", res.list_assets(), res.get_asset),
        ("scripts", res.list_scripts(), lambda n: res.get_script(n).src),
    ):
      for n in sorted(names):
        row(f"  {kind}/{n}", count.text(get(n)))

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
