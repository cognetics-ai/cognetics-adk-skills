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

from .tools import get_table_stats

SKILLS_DIR = pathlib.Path(__file__).parent / "skills"
MODEL = os.environ.get("RELEASE_COPILOT_MODEL", "gemini-3.5-flash")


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
      # Local dev only. Use ContainerCodeExecutor, VertexAiCodeExecutor or an
      # Environment in production: skill scripts are code you are executing.
      code_executor=UnsafeLocalCodeExecutor(),
  )


def build_agent(skill_toolset: SkillToolset | None = None, model: str = MODEL):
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
  )


root_agent = build_agent()
