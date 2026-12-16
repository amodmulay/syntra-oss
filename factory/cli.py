"""One-command start: `uv run factory` launches the API on http://127.0.0.1:8000."""

from __future__ import annotations

import uvicorn


def main() -> None:
    uvicorn.run("factory.api:app", host="127.0.0.1", port=8000, reload=False)


if __name__ == "__main__":
    main()
