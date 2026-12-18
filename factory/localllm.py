"""Start a local model server (Ollama) from inside the project.

  status   is Ollama installed, is it answering, did this factory start it, is the model there
  start    run `ollama serve`, bound to localhost only, with its models stored in data/ollama/models
  stop     stop the server, but only one this factory started itself
  pull     download the configured model (FACTORY_OLLAMA_MODEL) into data/ollama/models

Nothing here takes a command, a path or a host from the caller. The program is the `ollama`
binary found on PATH, the arguments are fixed, the host is the configured FACTORY_OLLAMA_URL and
must be this machine, and the model name is the configured one. If Ollama is already running
(started by something else), `start` leaves it alone and `stop` will not touch it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from factory import llm, store

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
INSTALL_HINT = "Install Ollama from https://ollama.com/download, then press Start again."
START_WAIT_SECONDS = 20

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_pull: dict = {"running": False, "model": None, "ok": None, "detail": ""}


class LocalLLMError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def models_dir():
    return store.data_dir() / "ollama" / "models"


def _url() -> str:
    return os.environ.get("FACTORY_OLLAMA_URL", llm.DEFAULT_OLLAMA_URL)


def _model() -> str:
    return os.environ.get("FACTORY_OLLAMA_MODEL", llm.DEFAULT_OLLAMA_MODEL)


def _host_port() -> str:
    parsed = urlparse(_url())
    if parsed.hostname not in LOCAL_HOSTS:
        raise LocalLLMError(f"FACTORY_OLLAMA_URL points at {parsed.hostname}; only this machine can be started", 400)
    return f"{parsed.hostname}:{parsed.port or 11434}"


def _env() -> dict:
    env = dict(os.environ)
    env["OLLAMA_HOST"] = _host_port()
    env["OLLAMA_MODELS"] = str(models_dir())
    return env


def _installed_models() -> list[str]:
    try:
        with urllib.request.urlopen(f"{_url().rstrip('/')}/api/tags", timeout=1.0) as response:
            return [m.get("name", "") for m in json.loads(response.read().decode("utf-8")).get("models", [])]
    except (urllib.error.URLError, OSError, ValueError):
        return []


def _managed() -> bool:
    return _proc is not None and _proc.poll() is None


def status() -> dict:
    exe = shutil.which("ollama")
    reachable = llm.ollama_reachable(_url())
    present = _installed_models() if reachable else []
    model = _model()
    return {
        "installed": exe is not None,
        "install_hint": None if exe else INSTALL_HINT,
        "url": _url(),
        "reachable": reachable,
        "started_by_factory": _managed(),
        "pid": _proc.pid if _managed() else None,
        "model": model,
        "model_present": model in present or f"{model}:latest" in present,
        "models_dir": str(models_dir()),
        "pull": dict(_pull),
    }


def start() -> dict:
    global _proc
    with _lock:
        if llm.ollama_reachable(_url()):
            return {**status(), "note": "a local model server is already running; nothing to start"}
        exe = shutil.which("ollama")
        if exe is None:
            raise LocalLLMError(f"Ollama is not installed. {INSTALL_HINT}", 424)
        env = _env()  # also checks the host is this machine
        models_dir().mkdir(parents=True, exist_ok=True)
        logfile = (models_dir().parent / "serve.log").open("ab")
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0
        _proc = subprocess.Popen([exe, "serve"], env=env, stdout=logfile, stderr=logfile,
                                 stdin=subprocess.DEVNULL, creationflags=flags)
        logfile.close()
    deadline = time.time() + START_WAIT_SECONDS
    while time.time() < deadline:
        if _proc.poll() is not None:
            raise LocalLLMError(f"ollama exited with code {_proc.returncode}; see {models_dir().parent / 'serve.log'}")
        if llm.ollama_reachable(_url()):
            return status()
        time.sleep(0.4)
    return {**status(), "note": f"started, but not answering yet after {START_WAIT_SECONDS}s"}


def stop() -> dict:
    global _proc
    with _lock:
        if not _managed():
            if llm.ollama_reachable(_url()):
                raise LocalLLMError("the local model server was not started by the factory, so it is left running")
            _proc = None
            return status()
        _proc.terminate()
        try:
            _proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _proc.kill()
        _proc = None
    return status()


def pull() -> dict:
    """Download the configured model in the background. One pull at a time."""
    exe = shutil.which("ollama")
    if exe is None:
        raise LocalLLMError(f"Ollama is not installed. {INSTALL_HINT}", 424)
    model = _model()
    if not MODEL_NAME.match(model):
        raise LocalLLMError(f"'{model}' is not a valid model name", 400)
    if not llm.ollama_reachable(_url()):
        raise LocalLLMError("start the local model server first")
    env = _env()
    with _lock:
        if _pull["running"]:
            raise LocalLLMError("a model download is already running")
        _pull.update(running=True, model=model, ok=None, detail="downloading")

    def work() -> None:
        try:
            result = subprocess.run([exe, "pull", model], env=env, capture_output=True, text=True,
                                    timeout=3600, stdin=subprocess.DEVNULL)
            _pull.update(ok=result.returncode == 0,
                         detail="done" if result.returncode == 0 else (result.stderr or result.stdout)[-300:])
        except (OSError, subprocess.TimeoutExpired) as exc:
            _pull.update(ok=False, detail=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            _pull["running"] = False

    threading.Thread(target=work, name="ollama-pull", daemon=True).start()
    return status()
