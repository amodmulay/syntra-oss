# Stage 12: The agent runtime

Version `v0.0.13`. Goal: a model can drive the factory's model-driven phases, inside
limits the factory sets. The runtime is a bounded loop: the model asks for one tool or
gives a final answer, the runtime checks the request, runs it or refuses it, and records
each step.

This is the factory's own harness. Claude Code builds the factory; the factory's agents
run on this runtime.

## The loop

```
task text + system prompt (spec body, allowed tools, reply format)
   |
   v
 model reply (one JSON object)
   |-- {"final": {...}}            -> done (status: final)
   |-- {"tool": n, "args": {...}}  -> n in the spec's allowlist? run it : refuse it
   |-- anything else               -> retry, up to 2 times, then invalid_output
   |
 budgets checked on every turn: spec.max_steps, spec.max_tokens -> budget_exhausted
   |
 every step is recorded (kind, tool, ok) and passed to on_step (for tracing, stage 13)
```

## Where the rules live

| Rule | Where | Set by |
| --- | --- | --- |
| Which tools an agent may use | `tools:` in the agent's spec | a person, in `agents/*.md` |
| Step and token budgets | `max_steps:`, `max_tokens:` in the spec | a person |
| Which model tier | `model_tier:` in the spec, mapped by `factory/llm.py` | a person |
| Path rules for writes | `factory/workspace.py` (stage 4) | code |
| Tools available at all | `TOOLS` in `factory/agent.py` | code |

An agent cannot grant itself a tool, a step, or a token. A tool outside the allowlist is
refused, and the model is told so.

## The agents

| Agent | Phase | Tools | Budget | What it does |
| --- | --- | --- | --- | --- |
| `architect` | design | none | 3 steps, 6000 tokens | Drafts a short design; added to the plan's design note |
| `coder` | code | none | 3 steps, 12000 tokens | Proposes file changes; checked, then run through the code graph and the sandbox |
| `intake-triage` | intake | none | (stage 1 spec) | Not model-driven yet |

The reviewer and the fixer are not model-driven yet. Their steps are still rules, and
they say so in the stage 5 and stage 4 docs.

When no model is ready, the architect's design falls back to the rules, and the design
note records `designed_by: rules`. The coder refuses: `POST .../code/generate` returns 503.
Nothing is guessed.

## Structured output

A model that writes code is asked for JSON, and a small model often breaks that JSON.
Two measures:

1. **A schema.** `CODER_SCHEMA` and `ARCHITECT_SCHEMA` (in `factory/coder.py`) are passed
   to Ollama as the `format`, which constrains decoding to that shape.
2. **Stop tokens and a cap.** `<|im_end|>`, `<|im_start|>` and `<|endoftext|>` end a reply,
   and one reply is capped at 2048 tokens.

Even with both, the parser checks the reply. A reply that does not parse counts as a step,
and the runtime retries up to twice.

## Measured on this machine

Ollama 0.20.4, CPU only, one coder request (the same prompt each time), 3 runs per model.

| Model | Valid coder JSON | Mean time | Mean output tokens | Decision |
| --- | --- | --- | --- | --- |
| `qwen2.5-coder:1.5b` | 0 of 3 | 4 s | 76 | Not used. Unclosed strings in the code it wrote. |
| `qwen2.5-coder:3b` | 3 of 3 | 6 s | 37 | **Default** |
| `qwen3:4b` | not measured | timed out | | Not used. The run did not finish within the timeout. |

The 1.5B model failed in a way the schema did not stop: the reply ended after an unclosed
string and extra braces. The 3B model produced valid answers every time, but its answers
are short (37 tokens on average), so they cover little.

One end-to-end coder run on `demo-alpha` with the 3B model produced `greeting.py` with a
`greet` function that meets the requirement. It did **not** write the test file the
prompt asks for, so the only test that ran was the project's existing one. This is the
main gap in the coder today. The fix is in the prompt and in a check that a change list
includes a test file. Neither is done yet.

## Try it

1. `ollama list`: `qwen2.5-coder:3b` must be present. `ollama pull qwen2.5-coder:3b` if not.
2. `python -m pytest -q`. The suite runs with no model (`tests/conftest.py` sets the
   provider to `none`), except the one test that calls the real model, which runs when
   Ollama is up.
3. In PowerShell, with Ollama running:

   ```powershell
   $env:FACTORY_LLM_PROVIDER = "ollama"
   python -c "from factory import coder; print(coder.draft_design({'title':'Add polite greeting'}, ['greets by name'])[1])"
   ```

   The printed summary shows `status: final`, the steps and the tokens used.
4. Turn the model off, and the coder refuses:
   `$env:FACTORY_LLM_PROVIDER = "none"`, then `POST /projects/demo-alpha/tasks/{id}/code/generate`
   returns 503.

## What the runtime does not do yet

- **No tool-calling coder.** The coder receives the project snapshot in the prompt and
  answers with changes. It does not explore the code with tools. The `tools` mechanism
  exists and is tested, but no spec uses a tool yet.
- **No Langfuse traces.** `on_step` is the hook. Stage 14 (Langfuse) attaches to it.
- **Reviewer and fixer are rules.** They are next in line for the runtime.
- **No external coding harness.** The coordinator's research note recommends keeping this
  runtime and making the coder swappable, with Aider (Apache-2.0) as the default
  alternative and mini-swe-agent (MIT) as a second. That would need a check of how each
  behaves with a local model on this machine first. It is not built.

## Decisions made in this stage

- **Thin runtime, not a framework.** About 250 lines, every step visible, budgets enforced
  in one loop. A framework's agent would hide the limits this factory must enforce.
- **Budgets count failures too.** A bad reply uses a step. A run cannot retry forever.
- **Refuse, don't guess.** No model means 503 on the coder route and rules in the
  architect's place, recorded in the design note.
- **The default is a model we measured.** 3B, because it gave valid output every time here,
  not because it is the largest model we could run.

## Next

Stage 13 became OpenTelemetry (see docs/stage-13.md): a span for every agent run and every model call, with tokens and cost. A self-hosted viewer such as Langfuse can still be attached by pointing an OTLP collector at it.
Stage 14 is Postgres for state. Stage 15 is the router, wired to Ollama and Anthropic.
