"""A semantic judge served by any OpenAI-compatible chat endpoint.

Local servers (Ollama, vLLM, llama.cpp, LM Studio, mlx-lm) and hosted APIs that
speak the chat-completions protocol all work. The judge grades one rubric
dimension against a stored trajectory and may abstain with ``unknown``.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from circumstances.models import (
    ContractModel,
    GradeStatus,
    JSONValue,
    MessageEvent,
    ObservationEvent,
    RunSummary,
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


# --- Calibration -----------------------------------------------------------

CALIBRATION_SCHEMA = "circumstances.judge_calibration.v1"
LABELS_SCHEMA = "circumstances.judge_labels.v1"


class LabelledItem(ContractModel):
    """One trajectory a person graded on one rubric dimension."""

    id: str
    dimension: str
    rubric: str
    label: Literal["pass", "fail"] | None = None
    trajectory: Trajectory
    source: dict[str, JSONValue] = Field(default_factory=dict)


class DimensionAgreement(ContractModel):
    dimension: str
    items: int
    agreement: float
    kappa: float | None
    false_pass: int
    false_fail: int
    unknown: int
    passed: bool


class CalibrationRecord(ContractModel):
    schema_: str = Field(default=CALIBRATION_SCHEMA, alias="schema")
    calibration_version: str
    judge: dict[str, str]
    labels_digest: str
    min_agreement: float
    created_at: datetime
    dimensions: list[DimensionAgreement]
    verdicts: list[dict[str, JSONValue]]

    def accepts(self, dimension: str) -> bool:
        return any(row.dimension == dimension and row.passed for row in self.dimensions)


def sample_labels(
    bundles: list[Path], *, evaluator_id: str | None, limit: int, seed: int
) -> list[LabelledItem]:
    """Draw trajectories graded by ``semantic.rubric`` for a person to label."""
    import yaml

    candidates: list[LabelledItem] = []
    for bundle in bundles:
        summary = RunSummary.model_validate_json((bundle / "run.json").read_text())
        for result in summary.results:
            case_file = _case_file(bundle, result.case_id)
            specs = yaml.safe_load(case_file.read_text()).get("evaluators", []) if case_file else []
            for spec in specs:
                if spec.get("type") != "semantic.rubric":
                    continue
                if evaluator_id and spec.get("id") != evaluator_id:
                    continue
                config = spec.get("config", {})
                candidates.append(
                    LabelledItem(
                        id=f"{summary.run_id}/{result.trial_id}/{spec.get('id')}",
                        dimension=str(config.get("dimension", "")),
                        rubric=str(config.get("rubric", "")),
                        trajectory=result.trajectory,
                        source={
                            "run_id": summary.run_id,
                            "trial_id": result.trial_id,
                            "case_id": result.case_id,
                            "evaluator_id": spec.get("id"),
                        },
                    )
                )
    random.Random(seed).shuffle(candidates)
    return candidates[:limit]


def _case_file(bundle: Path, case_id: str) -> Path | None:
    import yaml

    for path in (bundle / "pack").rglob("case.yaml"):
        data = yaml.safe_load(path.read_text())
        if isinstance(data, dict) and data.get("id") == case_id:
            return path
    return None


def read_labels(path: Path) -> tuple[list[LabelledItem], str]:
    raw = path.read_bytes()
    items = [
        LabelledItem.model_validate_json(line)
        for line in raw.decode().splitlines()
        if line.strip()
    ]
    unlabelled = [item.id for item in items if item.label is None]
    if unlabelled:
        raise JudgeError(f"{len(unlabelled)} items have no label, first: {unlabelled[0]}")
    if not items:
        raise JudgeError(f"no labelled items in {path}")
    return items, "sha256:" + hashlib.sha256(raw).hexdigest()


async def calibrate(
    judge: OpenAICompatibleJudge,
    items: list[LabelledItem],
    labels_digest: str,
    *,
    min_agreement: float = 0.8,
) -> CalibrationRecord:
    verdicts: list[dict[str, JSONValue]] = []
    by_dimension: dict[str, list[tuple[str, str]]] = {}
    for item in items:
        status, score, reasoning, *_ = await judge(
            item.dimension, item.rubric, item.trajectory
        )
        assert item.label is not None
        by_dimension.setdefault(item.dimension, []).append((item.label, status))
        verdicts.append(
            {
                "id": item.id,
                "label": item.label,
                "judge": status,
                "score": score,
                "reasoning": reasoning,
            }
        )
    rows = [
        _agreement(dimension, pairs, min_agreement)
        for dimension, pairs in sorted(by_dimension.items())
    ]
    identity = judge.identity()
    version_source = json.dumps([identity, labels_digest, min_agreement], sort_keys=True)
    return CalibrationRecord(
        calibration_version="cal-" + hashlib.sha256(version_source.encode()).hexdigest()[:12],
        judge=identity,
        labels_digest=labels_digest,
        min_agreement=min_agreement,
        created_at=datetime.now(UTC),
        dimensions=rows,
        verdicts=verdicts,
    )


def _agreement(
    dimension: str, pairs: list[tuple[str, str]], min_agreement: float
) -> DimensionAgreement:
    """Agreement counts an ``unknown`` from the judge as a disagreement."""
    n = len(pairs)
    agree = sum(label == verdict for label, verdict in pairs)
    false_pass = sum(label == "fail" and verdict == "pass" for label, verdict in pairs)
    false_fail = sum(label == "pass" and verdict == "fail" for label, verdict in pairs)
    unknown = sum(verdict not in ("pass", "fail") for _, verdict in pairs)
    agreement = agree / n
    return DimensionAgreement(
        dimension=dimension,
        items=n,
        agreement=round(agreement, 4),
        kappa=_kappa(pairs),
        false_pass=false_pass,
        false_fail=false_fail,
        unknown=unknown,
        passed=agreement >= min_agreement,
    )


def _kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Cohen's kappa over items the judge decided; None when undefined."""
    decided = [(a, b) for a, b in pairs if b in ("pass", "fail")]
    n = len(decided)
    if n == 0:
        return None
    observed = sum(a == b for a, b in decided) / n
    expected = sum(
        (sum(a == c for a, _ in decided) / n) * (sum(b == c for _, b in decided) / n)
        for c in ("pass", "fail")
    )
    if expected == 1:
        return None
    return round((observed - expected) / (1 - expected), 4)


class CalibratedJudge:
    """Grades only the dimensions a calibration record accepted; others are ``unknown``."""

    def __init__(self, judge: OpenAICompatibleJudge, record: CalibrationRecord) -> None:
        if record.judge != judge.identity():
            raise JudgeError(
                "calibration record was made with a different judge: "
                f"{record.judge} != {judge.identity()}"
            )
        self._judge = judge
        self.record = record

    def identity(self) -> dict[str, str]:
        accepted = sorted(row.dimension for row in self.record.dimensions if row.passed)
        return {
            **self._judge.identity(),
            "judge.calibration": self.record.calibration_version,
            "judge.calibrated_dimensions": ",".join(accepted),
        }

    async def __call__(
        self, dimension: str, rubric: str, trajectory: Trajectory
    ) -> tuple[GradeStatus, float | None, str, list[int], str | None, float | None]:
        if not self.record.accepts(dimension):
            return (
                "unknown",
                None,
                f"judge not calibrated for {dimension!r} in {self.record.calibration_version}",
                [],
                self._judge.model,
                None,
            )
        status, score, reasoning, evidence, model, cost = await self._judge(
            dimension, rubric, trajectory
        )
        note = f"[{self.record.calibration_version}] {reasoning}".strip()
        return status, score, note, evidence, model, cost

    async def aclose(self) -> None:
        await self._judge.aclose()
