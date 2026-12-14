"""A stand-in for Gemini that replays a fixed list of responses.

Lets you drive the real ADK runtime (Runner, SkillToolset, state, executors)
deterministically, without an API key, and inspect every LlmRequest that
would have been sent to the model.
"""

from __future__ import annotations

from typing import AsyncGenerator

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types


class ScriptedModel(BaseLlm):
  """Answers request N with `script[N]` and records every request.

  A step is one Part, or a list of Parts for parallel function calls.
  """

  model: str = "scripted"
  script: list[types.Part | list[types.Part]]
  requests: list[LlmRequest] = []

  async def generate_content_async(
      self, llm_request: LlmRequest, stream: bool = False
  ) -> AsyncGenerator[LlmResponse, None]:
    step = len(self.requests)
    self.requests.append(llm_request.model_copy(deep=True))
    parts = (
        self.script[step]
        if step < len(self.script)
        else types.Part.from_text(text="(script exhausted)")
    )
    if not isinstance(parts, list):
      parts = [parts]
    yield LlmResponse(content=types.Content(role="model", parts=parts))
