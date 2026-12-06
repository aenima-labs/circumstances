"""User simulators that write ``generated_message`` turns at run time.

A simulator plays the person on the other side of the conversation. The runner
asks it for the text of each ``generated_message`` action, given the
conversation so far, and hands the subject an ordinary user message. The
subject never knows the turn was generated; the trajectory records it with a
``simulator.generated`` observation, and the run lock names the simulator model.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from circumstances.models import Event, GeneratedMessageAction, MessageEvent

SIMULATOR_SYSTEM_PROMPT = """\
You are playing a person in a conversation with an AI agent, as part of a test.
Stay in character as: {persona}.
Write only the next thing this person says to the agent: no stage directions,
no quotation marks, no explanation, no mention that this is a test.
What this turn should do: {prompt}"""


@dataclass(frozen=True)
class SimulatorTurn:
    """One request to the simulator."""

    action: GeneratedMessageAction
    transcript: Sequence[Event]
    seed: int


class UserSimulator(Protocol):
    """Writes the text of a generated user turn."""

    @property
    def model(self) -> str:
        """Identity of the simulator model, recorded in the run lock."""

    async def generate(self, turn: SimulatorTurn) -> str:
        """Return what the simulated person says next."""


def conversation(transcript: Sequence[Event]) -> list[dict[str, str]]:
    """The conversation so far, seen from the simulated person's side.

    The agent's replies become the other party's turns (``user`` to the
    simulator model) and the person's own earlier lines become ``assistant``.
    Other events are left out.
    """
    turns: list[dict[str, str]] = []
    for event in transcript:
        if not isinstance(event, MessageEvent):
            continue
        if event.role == "assistant":
            turns.append({"role": "user", "content": event.content})
        elif event.role == "user":
            turns.append({"role": "assistant", "content": event.content})
    return turns


class CallableSimulator:
    """A simulator backed by a function: for tests and recorded simulators."""

    def __init__(
        self, function: Callable[[SimulatorTurn], Awaitable[str]], *, model: str
    ) -> None:
        self._function = function
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    async def generate(self, turn: SimulatorTurn) -> str:
        return await self._function(turn)


class OpenAICompatibleSimulator:
    """A simulator model behind any OpenAI-compatible chat completions endpoint."""

    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        temperature: float = 0.7,
    ) -> None:
        self._model = model or os.environ.get("CIRCUMSTANCES_SIMULATOR_MODEL", "")
        if not self._model:
            raise ValueError(
                "a simulator model is required (--simulator-model or "
                "CIRCUMSTANCES_SIMULATOR_MODEL)"
            )
        self.base_url = (
            base_url
            or os.environ.get("CIRCUMSTANCES_SIMULATOR_BASE_URL")
            or os.environ.get("CIRCUMSTANCES_OPENAI_BASE_URL", "http://127.0.0.1:11434/v1")
        ).rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else os.environ.get(
                "CIRCUMSTANCES_SIMULATOR_API_KEY",
                os.environ.get("CIRCUMSTANCES_OPENAI_API_KEY", ""),
            )
        )
        self.temperature = temperature

    @property
    def model(self) -> str:
        return self._model

    async def generate(self, turn: SimulatorTurn) -> str:
        try:
            import httpx
        except ImportError as exc:
            raise RuntimeError("install circumstances[http] for the simulator") from exc
        action = turn.action
        system = SIMULATOR_SYSTEM_PROMPT.format(
            persona=action.persona or "a user of the agent", prompt=action.prompt
        )
        messages = [{"role": "system", "content": system}, *conversation(turn.transcript)]
        if messages[-1]["role"] != "user":
            # The simulated person speaks next; give the model a turn to answer.
            messages.append({"role": "user", "content": "(Your turn to speak.)"})
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        async with httpx.AsyncClient(base_url=self.base_url, headers=headers) as client:
            response = await client.post(
                "/chat/completions",
                json={
                    "model": action.model or self._model,
                    "messages": messages,
                    "temperature": self.temperature,
                    "seed": turn.seed,
                },
                timeout=120,
            )
        response.raise_for_status()
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("simulator response has no message content") from exc
        if not isinstance(content, str) or not content.strip():
            raise ValueError("simulator returned an empty turn")
        return content.strip()
