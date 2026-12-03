"""Retryable Ollama model pull with durable progress reporting."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

from .intelligence_bootstrap_state import update as update_bootstrap_status


def query_model_state(model: str, *, endpoint: str = "http://127.0.0.1:11434/api/tags",
                     timeout: int = 10, opener=urlopen) -> str:
    with opener(endpoint, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise RuntimeError("ollama_model_list_response_invalid")
    names = {item.get("name") for item in payload["models"] if isinstance(item, dict)}
    return "installed" if model in names else "missing"


def pull_model(model: str, status_path: Path, *, endpoint: str = "http://127.0.0.1:11434/api/pull",
               timeout: int = 900, attempts: int = 3, retry_delay: float = 5.0,
               opener=urlopen) -> None:
    layers: dict[str, tuple[int, int]] = {}
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            request = Request(endpoint,
                              data=json.dumps({"name": model, "stream": True}).encode("utf-8"),
                              headers={"Content-Type": "application/json"}, method="POST")
            finished = False
            with opener(request, timeout=timeout) as response:
                for raw_line in response:
                    if not raw_line.strip():
                        continue
                    event = json.loads(raw_line.decode("utf-8"))
                    if event.get("error"):
                        raise RuntimeError(str(event["error"])[:300])
                    digest = event.get("digest")
                    if isinstance(digest, str) and isinstance(event.get("total"), int):
                        layers[digest] = (max(0, int(event.get("completed") or 0)),
                                          max(0, int(event["total"])))
                    total_bytes = sum(value[1] for value in layers.values())
                    downloaded = sum(min(value[0], value[1]) for value in layers.values())
                    percent = min(100, int(downloaded * 100 / total_bytes)) if total_bytes else None
                    if event.get("status") == "success":
                        finished = True
                        update_bootstrap_status(status_path, "running", "downloading_model",
                                                "Download concluído; a validar modelo.", "100",
                                                str(total_bytes), str(total_bytes))
                    else:
                        update_bootstrap_status(status_path, "running", "downloading_model",
                                                "A descarregar o modelo Ollama.",
                                                str(percent) if percent is not None else "-",
                                                str(downloaded) if total_bytes else "-",
                                                str(total_bytes) if total_bytes else "-")
            if finished:
                return
            raise RuntimeError("ollama_pull_did_not_complete")
        except Exception as error:  # Network, interrupted stream, HTTP and malformed event errors are retried.
            last_error = error
            if attempt < attempts:
                update_bootstrap_status(status_path, "running", "downloading_model",
                                        f"Ligação interrompida; retomar download ({attempt}/{attempts}).")
                time.sleep(retry_delay * attempt)
    detail = f"{type(last_error).__name__}:{str(last_error)[:120]}" if last_error else "unknown_error"
    raise RuntimeError(f"QWEN_PULL_ERROR:{detail}") from last_error


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check-model":
        print(query_model_state(sys.argv[2]))
    elif len(sys.argv) == 3:
        pull_model(sys.argv[1], Path(sys.argv[2]))
    else:
        raise SystemExit("usage: intelligence_ollama_pull.py MODEL STATUS_FILE | --check-model MODEL")
