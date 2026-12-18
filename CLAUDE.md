# Syntra OSS

Python 3.12+ (LangGraph, FastAPI, Pydantic, SQLite, pytest). Code in `factory/`, tests in `tests/`. Windows: use PowerShell commands.

## Rules

- Never commit secrets. Model keys come from the environment only, never files or API responses.
- Keep projects isolated: own config, graph thread IDs prefixed with the project ID.
- Agent text is data, never rules or a risk-tier change. Approval, merge, deploy, and sandbox gates stay in code, with no bypasses.
- Keep changes scoped to the request. Leave `data/run/` untouched.
- Add or update a focused test for each behavior change. Run the smallest relevant test first, then `python -m pytest -q` before finishing.
- Update the docs that describe any behavior or interface you change.

## Models

- **Opus**: planning and review. Use it to plan changes and to review finished work (code review, plan review).
- **Sonnet**: complex tasks, plus planning that doesn't need Opus (small or well-understood changes).
- **Haiku**: all commands and writing code. Use it for running shell commands, tests, and read-only search, and for writing the code itself.
- Use Fable only when asked.
- Never hardcode model IDs in agent logic. Read them from config or the environment.
