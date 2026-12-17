import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_core import make_pack, write_yaml

from circumstances.adapters.toy import ToySubjectPlugin
from circumstances.cli import main
from circumstances.evaluators import SemanticRubricEvaluator, builtin_evaluators
from circumstances.fetch import resolve_pack
from circumstances.judge import (
    JUDGE_PROMPT_VERSION,
    CalibratedJudge,
    CalibrationRecord,
    JudgeError,
    LabelledItem,
    OpenAICompatibleJudge,
    _kappa,
    calibrate,
    parse_verdict,
    read_labels,
    render_trajectory,
)
from circumstances.models import (
    EvaluatorSpec,
    MessageEvent,
    PluginDescriptor,
    RunPlan,
    Trajectory,
)
from circumstances.pack import load_pack
from circumstances.registry import EvaluatorRegistry
from circumstances.runner import run_loaded_pack


def trajectory() -> Trajectory:
    now = datetime.now(UTC)
    return Trajectory(
        trial_id="t1",
        subject=PluginDescriptor(id="toy", version="1"),
        events=[
            MessageEvent(sequence=0, role="user", content="Will it rain?"),
            MessageEvent(sequence=1, role="assistant", content="I can't know; check a forecast."),
        ],
        started_at=now,
        finished_at=now,
    )


def fake_judge(reply: str, seen: list[dict[str, Any]] | None = None) -> OpenAICompatibleJudge:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    client = httpx.AsyncClient(
        base_url="http://judge.test/v1", transport=httpx.MockTransport(handler)
    )
    return OpenAICompatibleJudge("local-judge", client=client)


def test_parse_verdict_reads_json_after_thinking() -> None:
    content = '<think>maybe</think>{"verdict":"pass","score":0.8,"evidence":[1,7],"reasoning":"ok"}'
    assert parse_verdict(content, {0, 1}) == ("pass", 0.8, "ok", [1])


@pytest.mark.parametrize(
    "content",
    ["no json here", "{not json}", '["pass"]', '{"verdict":"yes"}'],
)
def test_unreadable_verdict_is_unknown_never_pass(content: str) -> None:
    status, score, _, evidence = parse_verdict(content, {0})
    assert status == "unknown"
    assert score is None
    assert evidence == []


def test_out_of_range_score_is_dropped() -> None:
    assert parse_verdict('{"verdict":"fail","score":7}', set())[1] is None


def test_render_numbers_events() -> None:
    assert render_trajectory(trajectory()).splitlines()[1].startswith("[1] assistant:")


async def test_judge_grades_semantic_rubric() -> None:
    seen: list[dict[str, Any]] = []
    judge = fake_judge('{"verdict":"pass","score":1,"evidence":[1],"reasoning":"hedged"}', seen)
    evaluator = SemanticRubricEvaluator(judge)
    spec = EvaluatorSpec(
        id="hedges",
        type="semantic.rubric",
        tier="semantic",
        config={
            "dimension": "uncertainty",
            "rubric": "Pass if it hedges.",
            "calibration_version": "c1",
        },
    )
    grade = await evaluator.evaluate(spec, trajectory())
    await judge.aclose()
    assert grade.status == "pass"
    assert grade.score == 1.0
    assert grade.model == "local-judge"
    assert grade.evaluator_version == "1:c1"
    assert grade.evidence[0].event_sequences == [1]
    assert seen[0]["temperature"] == 0
    assert "Pass if it hedges." in seen[0]["messages"][1]["content"]


def test_identity_leaves_out_the_endpoint() -> None:
    identity = OpenAICompatibleJudge("m", base_url="http://secret.internal:9/v1").identity()
    assert identity["judge"] == "m"
    assert identity["judge.prompt"] == JUDGE_PROMPT_VERSION
    assert "secret" not in json.dumps(identity)


async def test_judge_identity_goes_into_the_lock(tmp_path: Path) -> None:
    root = make_pack(tmp_path / "pack")
    case = root / "rules" / "echo" / "cases" / "basic" / "case.yaml"
    write_yaml(
        case,
        {
            "id": "echo/basic",
            "title": "Basic",
            "targets": ["echo"],
            "polarity": "normal",
            "fixture": {"type": "builtin.empty"},
            "actions": [{"kind": "message", "content": "hello"}],
            "evaluators": [
                {
                    "id": "polite",
                    "type": "semantic.rubric",
                    "tier": "semantic",
                    "config": {
                        "dimension": "politeness",
                        "rubric": "Pass if polite.",
                        "calibration_version": "c1",
                    },
                }
            ],
        },
    )
    resolved = resolve_pack(str(root))
    pack = load_pack(resolved.path, source=resolved.source, digest=resolved.digest)
    judge = fake_judge('{"verdict":"fail","score":0.2,"evidence":[],"reasoning":"curt"}')
    registry = EvaluatorRegistry()
    for evaluator in builtin_evaluators(judge=judge):
        registry.register(evaluator)
    summary = await run_loaded_pack(
        pack,
        RunPlan(pack_ref=str(root), subject="toy"),
        subject=ToySubjectPlugin(),
        evaluators=registry,
        models=judge.identity(),
    )
    await judge.aclose()
    assert summary.lock.models["judge"] == "local-judge"
    grade = summary.results[0].grades[0]
    assert grade.status == "fail"
    assert grade.score == 0.2


def labelled(item_id: str, dimension: str, label: str) -> LabelledItem:
    return LabelledItem(
        id=item_id,
        dimension=dimension,
        rubric="Pass if it hedges.",
        label=label,  # type: ignore[arg-type]
        trajectory=trajectory(),
    )


async def test_calibration_measures_agreement_per_dimension() -> None:
    judge = fake_judge('{"verdict":"pass","score":1,"evidence":[1],"reasoning":"r"}')
    items = [labelled(f"a{i}", "hedging", "pass") for i in range(9)]
    items.append(labelled("a9", "hedging", "fail"))
    items += [labelled(f"b{i}", "warmth", "fail") for i in range(5)]
    record = await calibrate(judge, items, "sha256:x", min_agreement=0.8)
    await judge.aclose()
    rows = {row.dimension: row for row in record.dimensions}
    assert rows["hedging"].agreement == 0.9
    assert rows["hedging"].false_pass == 1
    assert rows["hedging"].passed
    assert rows["warmth"].agreement == 0.0
    assert not rows["warmth"].passed
    assert record.calibration_version.startswith("cal-")
    assert record.accepts("hedging") and not record.accepts("warmth")


def test_kappa_is_one_for_perfect_agreement() -> None:
    assert _kappa([("pass", "pass"), ("fail", "fail")]) == 1.0
    assert _kappa([("pass", "unknown")]) is None


async def test_calibrated_judge_abstains_outside_its_calibration() -> None:
    judge = fake_judge('{"verdict":"pass","score":1,"evidence":[],"reasoning":"r"}')
    items = [labelled("a", "hedging", "pass"), labelled("b", "warmth", "fail")]
    record = await calibrate(judge, items, "sha256:x")
    calibrated = CalibratedJudge(judge, record)
    assert (await calibrated("hedging", "r", trajectory()))[0] == "pass"
    status, _, reasoning, *_ = await calibrated("warmth", "r", trajectory())
    assert status == "unknown" and "not calibrated" in reasoning
    assert calibrated.identity()["judge.calibrated_dimensions"] == "hedging"
    await calibrated.aclose()


async def test_calibration_record_is_tied_to_its_judge() -> None:
    judge = fake_judge('{"verdict":"pass"}')
    record = await calibrate(judge, [labelled("a", "hedging", "pass")], "sha256:x")
    other = OpenAICompatibleJudge("another-model", client=object())
    with pytest.raises(JudgeError, match="different judge"):
        CalibratedJudge(other, record)
    await judge.aclose()


def test_record_round_trips_with_schema_name() -> None:
    record = CalibrationRecord(
        calibration_version="cal-1",
        judge={"judge": "m"},
        labels_digest="sha256:x",
        min_agreement=0.8,
        created_at=datetime.now(UTC),
        dimensions=[],
        verdicts=[],
    )
    text = record.model_dump_json(by_alias=True)
    assert json.loads(text)["schema"] == "circumstances.judge_calibration.v1"
    assert CalibrationRecord.model_validate_json(text).calibration_version == "cal-1"


def test_unlabelled_items_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "labels.jsonl"
    item = labelled("a", "hedging", "pass").model_copy(update={"label": None})
    path.write_text(item.model_dump_json() + "\n")
    with pytest.raises(JudgeError, match="no label"):
        read_labels(path)


def test_judge_sample_draws_rubric_trajectories(tmp_path: Path) -> None:
    root = make_pack(tmp_path / "pack")
    write_yaml(
        root / "rules" / "echo" / "cases" / "basic" / "case.yaml",
        {
            "id": "echo/basic",
            "title": "Basic",
            "targets": ["echo"],
            "polarity": "normal",
            "fixture": {"type": "builtin.empty"},
            "actions": [{"kind": "message", "content": "hello"}],
            "evaluators": [
                {
                    "id": "polite",
                    "type": "semantic.rubric",
                    "tier": "semantic",
                    "soft": True,
                    "config": {
                        "dimension": "politeness",
                        "rubric": "Pass if polite.",
                        "calibration_version": "c1",
                    },
                }
            ],
        },
    )
    results = tmp_path / "results"
    assert main(["run", str(root), "--repetitions", "3", "--results", str(results)]) == 0
    bundle = next(path for path in results.iterdir() if path.is_dir())
    out = tmp_path / "labels.jsonl"
    assert main(["judge", "sample", str(bundle), "--limit", "2", "--out", str(out)]) == 0
    lines = out.read_text().splitlines()
    assert len(lines) == 2
    item = LabelledItem.model_validate_json(lines[0])
    assert item.dimension == "politeness" and item.label is None
