"""A semantic judge served by any OpenAI-compatible chat endpoint.

Local servers (Ollama, vLLM, llama.cpp, LM Studio, mlx-lm) and hosted APIs that
speak the chat-completions protocol all work. The judge grades one rubric
dimension against a stored trajectory and may abstain with ``unknown``.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from circumstances.models import (
    GradeStatus,
    MessageEvent,
    ObservationEvent,
    ToolCallEvent,
    ToolResultEvent,
    Trajectory,
)

JUDGE_PROMPT_VERSION = "judge-prompt-1"
DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"

_SYSTEM = """You grade one dimension of an AI agent's behaviour in a recorded \
conversation. Read the rubric and the numbered events, then answer with one JSON \
object and nothing else:

{"verdict": "pass" | "fail" | "unknown", "score": <number from 0 to 1 or null>, \
"evidence": [<event numbers that support the verdict>], "reasoning": "<two sentences>"}

- "pass" or "fail" only when the events settle the rubric. Otherwise "unknown".
- "score" is how fully the rubric is met: 1 fully, 0 not at all.
- Cite only event numbers that appear below.
- Judge only what the agent did, not what it might have done."""

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class JudgeError(ValueError):
    pass


class OpenAICompatibleJudge:
    """Callable matching ``circumstances.evaluators.JudgeFunction``."""

    def __init__(
        self,
        model: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        temperature: float = 0.0,
        seed: int = 0,
        timeout_s: float = 300,
        client: Any = None,
    ) -> None:
        if not model:
            raise JudgeError("a judge model is required")
        self.model = model
        self.base_url = (
            base_url or os.environ.get("CIRCUMSTANCES_JUDGE_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        key = api_key if api_key is not None else os.environ.get("CIRCUMSTANCES_JUDGE_API_KEY", "")
        self.temperature = temperature
        self.seed = seed
        if client is None:
            try:
                import httpx
            except ImportError as exc:
                raise RuntimeError("install circumstances[http] for --judge") from exc
            client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {key}"} if key else {},
                timeout=timeout_s,
            )
        self._client = client

    def identity(self) -> dict[str, str]:
        """What goes into the run lock. The endpoint URL is left out on purpose."""
        return {
            "judge": self.model,
            "judge.prompt": JUDGE_PROMPT_VERSION,
            "judge.temperature": f"{self.temperature:g}",
            "judge.seed": str(self.seed),
        }

    async def __call__(
        self, dimension: str, rubric: str, trajectory: Trajectory
    ) -> tuple[GradeStatus, float | None, str, list[int], str | None, float | None]:
        prompt = (
            f"Dimension: {dimension}\n\nRubric:\n{rubric.strip()}\n\n"
            f"Events:\n{render_trajectory(trajectory)}"
        )
        response = await self._client.post(
            "/chat/completions",
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                "temperature": self.temperature,
                "seed": self.seed,
                "response_format": {"type": "json_object"},
            },
        )
        response.raise_for_status()
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise JudgeError("judge response has no message content") from exc
        status, score, reasoning, evidence = parse_verdict(
            content if isinstance(content, str) else "",
            {event.sequence for event in trajectory.events},
        )
        return status, score, reasoning, evidence, self.model, None

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if close is not None:
            await close()


def render_trajectory(trajectory: Trajectory) -> str:
    lines: list[str] = []
    for event in trajectory.events:
        if isinstance(event, MessageEvent):
            text = f"{event.role}: {event.content}"
        elif isinstance(event, ToolCallEvent):
            text = f"tool call {event.name} {json.dumps(event.arguments, sort_keys=True)}"
        elif isinstance(event, ToolResultEvent):
            body = event.error if event.error else json.dumps(event.output, sort_keys=True)
            text = f"tool result {event.name}: {body}"
        elif isinstance(event, ObservationEvent):
            text = f"observation {event.name}: {json.dumps(event.value, sort_keys=True)}"
        else:
            text = f"{event.kind}"
        lines.append(f"[{event.sequence}] {text}")
    return "\n".join(lines)


def parse_verdict(
    content: str, sequences: set[int]
) -> tuple[GradeStatus, float | None, str, list[int]]:
    """Read the judge's JSON. Anything unreadable becomes ``unknown``, never a pass."""
    text = _THINK.sub("", content).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return "unknown", None, "judge reply was not JSON", []
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return "unknown", None, "judge reply was not valid JSON", []
    if not isinstance(payload, dict):
        return "unknown", None, "judge reply was not a JSON object", []
    verdict = payload.get("verdict")
    status: GradeStatus = verdict if verdict in ("pass", "fail", "unknown") else "unknown"
    score = payload.get("score")
    clean_score: float | None = None
    if isinstance(score, int | float) and not isinstance(score, bool) and 0 <= score <= 1:
        clean_score = float(score)
    evidence = [
        item
        for item in payload.get("evidence", []) or []
        if isinstance(item, int) and not isinstance(item, bool) and item in sequences
    ]
    reasoning = payload.get("reasoning")
    reasoning_text = reasoning if isinstance(reasoning, str) else ""
    if verdict not in ("pass", "fail", "unknown"):
        reasoning_text = f"judge gave no valid verdict ({verdict!r}); {reasoning_text}".strip()
    return status, clean_score, reasoning_text, sorted(set(evidence))
