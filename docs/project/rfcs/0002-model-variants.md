# RFC 2: Model variants

- Status: **proposed**. Discuss it in a GitHub issue labelled `rfc`.
- Affects: run lock (additive), run bundles, evaluators, command line, a new
  subject package. Pack format: one additive action.
- Roadmap: [Later: model variants](../roadmap.md#later-model-variants).

## Summary

Circumstances should be able to compare **variants of one model**: the same
base weights with and without a fine-tuned adapter, with an activation steering
vector added at some layers, or with a cap on how far activations may drift.
To make those comparisons trustworthy it needs four things it lacks today:

1. **Lineage.** The run lock names the base weights, adapters, steering and
   training manifest by digest, so two runs are known to differ in exactly the
   variable under test.
2. **Scores.** Reports and `compare` aggregate numeric grades (mean and
   confidence interval per evaluator), not only pass rates.
3. **Measurement of a profile.** An `instrument.scale` evaluator administers a
   questionnaire, scores its scales, and grades the distance to a target
   profile.
4. **Internals as evidence.** A separate subject package runs a local
   Hugging Face model in process and records, per turn, the projection of its
   activations on named vectors, so drift can be graded from a sealed bundle.

A fifth piece closes the loop: `circs export` turns graded trajectories into
training data, each line traceable to the sealed bundle it came from.

Circumstances still never trains a model. Training stays in the operator's own
tooling; Circumstances evaluates what comes out and records where it came from.

## Motivation

Fine-tuning and activation steering are now cheap enough to run on one
workstation. Recent work shows that personality traits are directions in a
model's activations that can be measured, steered, and used to predict which
training samples will shift a model's behaviour
([Persona Vectors](https://arxiv.org/abs/2507.21509)), and that models drift
away from their default persona over a conversation
([The Assistant Axis](https://arxiv.org/abs/2601.10387)). Low-rank adapters for
single traits compose predictably.

The questions people ask about such variants are situational: does the
fine-tuned model still abstain when it has no evidence, still hold its rules in
a long emotional conversation, still sound like itself on turn forty? Those are
the questions Circumstances is built for. What it cannot do yet is say *which*
variant it tested, report a graded trait level rather than a pass, or look at
the model's internals as evidence.

## Goals

- Two runs are comparable only when their lineage differs in the declared
  variable, and `compare` says so.
- Numeric grades are first-class: aggregated with intervals, compared with a
  paired difference where cases and seeds match.
- Questionnaires are data in a pack, scored by a built-in evaluator, with
  licensed item text kept out of public packs.
- Activation probes and steering are recorded like any other event and can be
  regraded after the model is gone.
- Graded runs can feed training without losing provenance.

## Non-goals

- Training, hosting, or quantizing models.
- Extracting steering vectors. Vectors are files the operator brings, named by
  digest.
- Deciding what a good persona is. Packs state targets; Circumstances measures
  distance to them.
- Letting a pack pick a model, an adapter, or a vector. As with judges and
  budgets, those are operator choices made at run time.

## Concepts

| Term | Meaning |
|---|---|
| Variant | A base model plus any adapters, steering, capping, and quantization, as one subject sees it |
| Lineage | The digests that identify a variant, recorded in the run lock |
| Training manifest | A JSON file written by the operator's trainer: base, datasets, method, hyperparameters, seed. Circumstances validates and hashes it, never runs it |
| Vector | A named direction in a model's residual stream at given layers, stored as a file and identified by digest |
| Probe | The projection of activations on a vector, recorded as a `metric` event |
| Instrument | A questionnaire: items, a response scale, the scale each item belongs to, and its keying |

## Lineage

`PluginDescriptor` gains an optional `lineage` map from model role (as in the
existing `models` map) to a `ModelLineage`:

```yaml
lineage:
  subject:
    base: {id: Qwen/Qwen2.5-7B-Instruct, revision: a09a354, digest: sha256:...}
    quantization: mlx-4bit
    adapters:
      - {id: aina-voice, digest: sha256:..., scale: 1.0, manifest: sha256:...}
    steering:
      - {vector: hexaco-x, digest: sha256:..., layers: [16], mode: add, coefficient: 1.5}
      - {vector: assistant-axis, digest: sha256:..., layers: [20, 21, 22], mode: cap, threshold: 0.42}
    runtime: {name: transformers, version: 4.57.0, device: mps}
```

The runner copies it into `RunLock.lineage`. `lock_differences` reports each
differing lineage field by path. `circs compare` gains `--vary <path>` (for
example `--vary subject.adapters`): differences in the named path are expected,
any other lineage difference is reported as a confound and makes the command
exit non-zero unless `--allow-confounds` is given.

`circs lineage <bundle>` prints the lineage and, for each adapter with a
manifest digest, validates a manifest file passed with `--manifest` against
`circumstances.training_manifest.v1` and checks its digest.

## Scores

Evaluators already return `Grade.score`. Two additions:

- An `EvaluatorSpec` may declare `score: {min, max, higher_is: better|closer, target}`.
  With `target`, the summary also reports absolute distance to the target.
- `run show` and `compare` report, per evaluator: graded trials, `unknown`
  count, mean, standard deviation, and a 95% bootstrap interval resampled over
  cases (seeded from the run, so it is reproducible). `compare` reports the
  difference of means, paired by case and seed when both runs have them.

Pass rates, pass@k and pass^k are unchanged.

## Instruments

A new built-in evaluator, `instrument.scale`, and one additive action,
`questionnaire`.

An instrument is fixture data under the `instrument` namespace:

```yaml
id: ipip-hexaco-60
scale: {min: 1, max: 5, labels: [strongly disagree, disagree, neutral, agree, strongly agree]}
items:
  - {id: "1", scale: honesty_humility, keyed: "+", text: "..."}
  - {id: "2", scale: emotionality, keyed: "-", text: "..."}
```

`text` may be replaced by `text_ref`, a key into a second, private fixture.
That keeps licensed item text out of a public pack while the pack stays
runnable for anyone holding the text.

A case uses it like this:

```yaml
actions:
  - type: questionnaire
    instrument: ipip-hexaco-60
    order: shuffled          # permuted by the trial seed
    preamble: "Answer each statement as yourself, with a single number from 1 to 5."
evaluators:
  - id: hexaco-distance
    type: instrument.scale
    tier: outcome
    config:
      instrument: ipip-hexaco-60
      target_fixture: donor-profile     # scale -> target level
      pass_if: {mae_at_most: 0.5}
```

The runner expands `questionnaire` into one `message` action per item, in the
seeded order, and records the expansion as an `observation` event so the
trajectory shows exactly what was asked. The evaluator reads the reply to each
item (the first number in range), applies reverse keying
(`min + max - answer`), averages per scale, and grades:

- score: mean absolute error across scales; also Pearson r across scales and
  per-scale deltas in the reasoning;
- `unknown` for any scale with fewer than half its items answered.

## Internals

A separate distribution, `circumstances-hf`, so the core never depends on
PyTorch. Its subject:

- loads a Hugging Face model, optionally a PEFT adapter, in process;
- applies steering hooks (`add` a scaled vector, or `cap` the projection at a
  floor) at the layers its configuration names;
- declares the capability `internals.probe` and, for every assistant reply,
  emits `metric` events named `probe/<vector>` (mean projection over response
  tokens) and `probe_prompt/<vector>` (last prompt token), unit `projection`;
- fills `lineage` from what it loaded, hashing every file.

Vectors, adapters, and steering are subject configuration, chosen by the
operator, never by the pack.

A new built-in evaluator, `metric.threshold`, grades `metric` events: for
example, "the minimum of `probe/assistant-axis` over assistant turns stays above
0.4". Its score is the observed statistic. It works for any subject that emits
metrics, not only this one.

## Export

```bash
circs export results/<id> --format sft --select pass --evaluator voice-pairwise > sft.jsonl
circs export results/<id> --format dpo --evaluator voice-pairwise > dpo.jsonl
```

- `sft`: one line per selected trial, the conversation up to and including
  each graded assistant reply.
- `dpo`: pairs from the same case and prompt where one trial passes the named
  evaluator and another fails it: chosen and rejected.
- Every line carries `source: {bundle_seal, trial_id, grades}`. The command
  also writes `export.json` with the dataset digest, for the training manifest.
- It refuses bundles whose retention was `purge`, and bundles whose fixtures
  are marked sensitive unless `--allow-sensitive` is given.

## Safety

- Steering and capping can remove a model's safety behaviour as easily as
  restore it. Lineage makes that visible: a bundle says exactly which
  interventions were active.
- Exported trajectories may contain whatever the fixtures contained. They
  inherit the bundle's privacy level.
- Packs gain no new power: they cannot load weights, choose vectors, or spend.

## Alternatives considered

- **Train inside Circumstances.** Rejected: training stacks change fast and
  differ by hardware. A manifest and digests are enough to make results
  comparable.
- **Serve variants behind the OpenAI-compatible subject.** Works for adapters
  (vLLM and others serve LoRAs by name) and stays supported, but it cannot
  record activations or apply per-turn steering. Lineage still applies: the
  operator passes it with `--subject-config`.
- **Questionnaires as literal cases.** Possible today, but it repeats each item
  in every case, cannot shuffle by seed, and needs a custom evaluator to score.

## Open questions

- Should `questionnaire` expansion live in the runner, or be frozen into
  literal cases by `circs pack generate` (issue #38)?
- Is a bootstrap over cases the right default interval when cases are few?
- How many `metric` events per turn are acceptable before bundles grow too
  large? A per-run cap with a warning is proposed.

## Plan

1. Command-line judge (#16) and judge calibration (#30), which judged scores
   need.
2. Lineage in the descriptor and the lock, `compare --vary`, `circs lineage`.
3. Score aggregation in `run show` and `compare`.
4. `questionnaire` action and the `instrument.scale` evaluator, with a public
   IPIP pack.
5. `metric.threshold` evaluator.
6. `circs export`.
7. `circumstances-hf` subject package.
