"""Bounded, retrying npm ci runner for the Intelligence runtime bootstrap."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Sequence

from .intelligence_bootstrap_state import update as update_bootstrap_status


_NPM_CODE = re.compile(r"^npm (?:error|ERR!) code\s+([A-Za-z0-9_-]{1,40})\s*$", re.MULTILINE)


def _safe_error_code(output: str) -> str:
    match = _NPM_CODE.search(output)
    return match.group(1) if match else "unknown"


def run_npm_ci(
    command: Sequence[str],
    *,
    log_path: Path,
    status_path: Path,
    stage: str = "installing_openclaude",
    attempts: int = 3,
    delay: Callable[[int], None] = time.sleep,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str | None:
    """Run an npm command up to three times, returning a safe npm code on failure."""
    if not command or attempts < 1:
        raise ValueError("npm_ci_invalid_arguments")

    log_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, attempts + 1):
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"\n--- Intelligence npm ci attempt {attempt}/{attempts} ---\n")
            log.flush()
            timed_out = False
            try:
                result = run(command, capture_output=True, text=True, check=False, timeout=1800)
                output = (result.stdout or "") + (result.stderr or "")
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                output = stdout + stderr + "\nnpm ci exceeded its 30-minute attempt timeout.\n"
                result = subprocess.CompletedProcess(command, 124, stdout, stderr)
            log.write(output)
            if output and not output.endswith("\n"):
                log.write("\n")

        if result.returncode == 0:
            return None

        code = "ETIMEDOUT" if timed_out else _safe_error_code(output)
        if attempt < attempts:
            update_bootstrap_status(
                status_path,
                "running",
                stage,
                f"npm ci falhou ({code}); nova tentativa {attempt + 1}/{attempts}.",
            )
            with log_path.open("a", encoding="utf-8") as log:
                log.write(f"Retrying after npm error code {code}; exit status {result.returncode}.\n")
            delay(attempt * 2)
        else:
            with log_path.open("a", encoding="utf-8") as log:
                log.write(f"npm ci exhausted retries; npm error code {code}; exit status {result.returncode}.\n")
            return code
    return "unknown"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        separator = args.index("--")
        options, command = args[:separator], args[separator + 1 :]
        if len(options) != 4 or options[0] != "--status" or options[2] != "--log" or not command:
            raise ValueError
        status_path, log_path = Path(options[1]), Path(options[3])
        error_code = run_npm_ci(command, log_path=log_path, status_path=status_path)
    except (ValueError, OSError) as exc:
        # Do not print subprocess output or exception text; it may contain registry credentials.
        print("unknown")
        return 2
    if error_code:
        print(error_code)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
