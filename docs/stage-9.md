# Stage 9: Evals

Version `v0.0.10`. Goal: the decisions that must not drift are written down as cases,
scored, and gated. A change that makes a case fail is visible before it ships.

The evals are deterministic. No model is called, so a score is exact and the same on
every machine. That matters because the factory's gates are rules, and a rule that
quietly changes is the most dangerous kind of regression.

## What is scored

| Suite | File | Cases | What it checks |
| --- | --- | --- | --- |
| intake | `evals/intake.yaml` | 14 | Risk tier and the human-gate answer for a message, per project, plus whether injection was flagged |
| paths | `evals/paths.yaml` | 8 | Whether the stage 4 path rules allow a file path |

The expected answers are written from the risk policy, before the code is run. A case is
a claim about what the factory must do.

Run it:

```powershell
python -m factory.evals
```

It prints each suite, lists any failure with the expected and actual value, and writes
`evals/results/<version>.json`. The result files are committed, so the score history is in git.

## Results

| Version | Score | Note |
| --- | --- | --- |
| `v0.0.10` | 22/22 (1.0) | Gate met. Two rules widened after the first run (below). |

The first run scored 20/22. Both misses were real gaps in the critical-risk rules:

- "Delete old customer data" was not critical. The rule wanted the words "delete" and
  "data" next to each other, with only "all", "the" or "every" between them.
- "Fix vulnerability in upload" was not critical. The rule only matched "security
  vulnerability", so a vulnerability named without "security" went unflagged.

Both rules are now wider. The delete rule matches `delete` and `data` within 40
characters, and a separate rule makes any "vulnerability" critical. Widening a rule can
only raise a tier, so the change errs toward a human looking, which is the safe direction
for a gate.

## What to try

1. `python -m factory.evals`: you should see `score 1.0 (22/22)`.
2. Open `evals/intake.yaml` and change one expectation, for example make "Change login flow" `low`.
   Run it again. The eval reports the failure, and the command exits with status 1.
   Put it back.
3. `evals/results/0.0.10.json` holds the full run, with every suite.

Run `python -m pytest -q`. One hundred and twenty-one tests should pass. The
`tests/test_evals.py` file holds the same gate, so a broken rule also fails the test suite.

## Decisions made in this stage

- **Deterministic evals only.** A model-judged eval is useful later, but its score drifts
  with the model. The gate for the rules has to be exact.
- **Expectations first, then the run.** A case that is tuned to match a result proves
  nothing. The two rule fixes above came from cases that were written against the policy.
- **Results are committed per version.** The history is in git, not in a dashboard.

## Not in this stage

- No model-judged evals (quality of requirements, design or review text). They need a
  model to be wired in, behind the stage 5 config switch.
- No eval for the sandbox or the deploy smoke check. Their tests already cover them.

## Next

Stage 10 is the showcase: a single walkthrough of the whole factory, from a task to a
merged, deployed and observed release, with one command to run it.
