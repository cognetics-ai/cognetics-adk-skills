"""Release Copilot: an ADK agent whose expertise lives in Agent Skills.

Run it with `adk web` (or `adk run release_copilot`) from the repo root.
"""

from __future__ import annotations

import os
import pathlib

from google.adk.agents import Agent
from google.adk.code_executors.unsafe_local_code_executor import UnsafeLocalCodeExecutor
from google.adk.skills import load_skills_from_dir
from google.adk.tools.skill_toolset import SkillDiscoveryMode
from google.adk.tools.skill_toolset import SkillToolset

from .guards import make_script_approval_gate
from .tools import get_table_stats

SKILLS_DIR = pathlib.Path(__file__).parent / "skills"
# Pin the model you tuned and evaluated the skill descriptions against: a
# different model, or a "-latest" alias that moves, can trigger differently.
MODEL = os.environ.get("RELEASE_COPILOT_MODEL", "gemini-3.6-flash")


def build_skill_toolset(
    skills=None,
    discovery_mode: SkillDiscoveryMode = SkillDiscoveryMode.EAGER,
) -> SkillToolset:
  """Builds the toolset. Split out so evals can swap in edited skills."""
  return SkillToolset(
      # Fails loudly at import time if any SKILL.md is invalid.
      skills=skills if skills is not None else load_skills_from_dir(SKILLS_DIR),
      # Tools a skill can switch on via `metadata.adk_additional_tools`.
      additional_tools=[get_table_stats],
      # Small, stable catalog: put L1 straight into the system instruction.
      discovery_mode=discovery_mode,
      # LOCAL DEV ONLY. Scripts run as a child process of this one, with this
      # process's environment variables (API keys included) and network.
      # Use ContainerCodeExecutor, AgentEngineSandboxCodeExecutor or a
      # sandboxed environment anywhere shared. The timeout bounds every
      # script, Python included (SkillToolset's own `script_timeout` only
      # covers shell scripts on this path).
      code_executor=UnsafeLocalCodeExecutor(timeout_seconds=60),
  )


def build_agent(skill_toolset: SkillToolset | None = None, model=MODEL):
  return Agent(
      name="release_copilot",
      model=model,
      description="Helps engineers ship safely: migrations and release notes.",
      instruction=(
          "You are Release Copilot, a pragmatic staff engineer who helps the"
          " team ship. Be direct and concrete. When a skill applies, load it"
          " and follow it; otherwise answer from your own knowledge."
      ),
      tools=[skill_toolset or build_skill_toolset()],
      # Any skill script not known to be read-only waits for a human.
      before_tool_callback=make_script_approval_gate(),
  )


root_agent = build_agent()
