"""Human-in-the-loop gate for skill scripts.

`run_skill_script` is one tool for every script in every skill, so ADK's
per-tool `FunctionTool(require_confirmation=...)` cannot tell a read-only
linter from a script that writes to production. This `before_tool_callback`
can: scripts on an allowlist run freely, and anything else pauses the turn
with ADK's tool-confirmation flow until a human approves or rejects it.

New scripts are gated by default, so adding one to a skill is safe until
someone reviews it and adds it to the allowlist.
"""

from __future__ import annotations

from typing import Any

from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

# (skill name, script path) pairs that only read their input.
READ_ONLY_SCRIPTS: frozenset[tuple[str, str]] = frozenset({
    ("migration-safety-review", "scripts/lint_migration.py"),
})


def _script_key(args: dict[str, Any]) -> tuple[str, str]:
  path = str(args.get("file_path") or "")
  if not path.startswith("scripts/"):
    path = f"scripts/{path}"  # run_skill_script accepts both spellings
  return str(args.get("skill_name") or ""), path


def make_script_approval_gate(
    read_only: frozenset[tuple[str, str]] = READ_ONLY_SCRIPTS,
):
  """Returns a before_tool_callback that gates non-allowlisted scripts."""

  def gate(
      tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
  ) -> dict | None:
    if not tool.name.endswith("run_skill_script"):
      return None
    skill_name, path = _script_key(args)
    if (skill_name, path) in read_only:
      return None

    confirmation = tool_context.tool_confirmation
    if confirmation is None:
      # First pass: ask, and don't run. ADK emits an
      # `adk_request_confirmation` call to the client; the turn resumes when
      # the client answers it with {"confirmed": true | false}.
      tool_context.request_confirmation(
          hint=(
              f"Allow the agent to run {path} from skill '{skill_name}'"
              f" with arguments {args.get('args')!r}?"
          ),
      )
      tool_context.actions.skip_summarization = True
      return {"error": f"Running {path} needs human approval."}
    if not confirmation.confirmed:
      return {"error": f"A human rejected running {path}. Do not retry it."}
    return None  # approved: let the tool run

  return gate
