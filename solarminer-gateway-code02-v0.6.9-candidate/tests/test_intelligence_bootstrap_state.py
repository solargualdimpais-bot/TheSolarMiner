import importlib.util
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from subprocess import CompletedProcess


ROOT = Path(__file__).parents[1]
STATE_MODULE = ROOT / "src" / "solarminer_gateway" / "intelligence_bootstrap_state.py"
spec = importlib.util.spec_from_file_location("intelligence_bootstrap_state", STATE_MODULE)
bootstrap_state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap_state)
sys.path.insert(0, str(ROOT / "src"))
from solarminer_gateway.intelligence_ollama_pull import pull_model, query_model_state
from solarminer_gateway.intelligence_npm_ci import run_npm_ci


def test_bootstrap_state_persists_completed_stages_and_resumes_after_failure(tmp_path):
    status_path = tmp_path / "bootstrap-status.json"

    bootstrap_state.update(status_path, "running", "checking_prerequisites", "checking")
    bootstrap_state.update(status_path, "running", "starting_ollama", "starting")
    failed = bootstrap_state.update(status_path, "failed", "downloading_model", "network interrupted")

    assert failed["last_completed_stage"] == "starting_ollama"
    assert failed["completed_stages"] == ["checking_prerequisites", "starting_ollama"]
    assert failed["last_failure"]["stage"] == "downloading_model"
    assert failed["last_failure"]["message"] == "network interrupted"

    resumed = bootstrap_state.update(status_path, "running", "checking_prerequisites", "retrying")
    assert resumed["resume_from"] == "downloading_model"
    assert resumed["last_failure"]["stage"] == "downloading_model"
    assert resumed["completed_stages"] == ["checking_prerequisites", "starting_ollama"]
    resumed_in_ollama_check = bootstrap_state.update(status_path, "running", "starting_ollama", "rechecking")
    assert resumed_in_ollama_check["resume_from"] == "downloading_model"


def test_bootstrap_state_completes_final_stage_and_keeps_download_progress(tmp_path):
    status_path = tmp_path / "bootstrap-status.json"
    bootstrap_state.update(status_path, "running", "downloading_model", "downloading")
    downloading = bootstrap_state.update(status_path, "running", "downloading_model", "downloading", "43", "430", "1000")
    assert downloading["percent"] == 43
    assert downloading["downloaded_bytes"] == 430
    assert downloading["total_bytes"] == 1000

    completed = bootstrap_state.update(status_path, "completed", "model_component_complete", "model ready", "100")
    assert completed["last_completed_stage"] == "model_component_complete"
    assert "downloading_model" in completed["completed_stages"]
    assert "model_component_complete" in completed["completed_stages"]
    assert json.loads(status_path.read_text(encoding="utf-8"))["state"] == "completed"


def test_bootstrap_exposes_independent_component_recovery_modes_in_systemd_package():
    bootstrap = (ROOT / "packaging" / "solarminer-intelligence-bootstrap").read_text(encoding="utf-8")
    component_service = (ROOT / "packaging" / "solarminer-intelligence-component@.service").read_text(encoding="utf-8")
    builder = (ROOT / "packaging" / "build-deb.sh").read_text(encoding="utf-8")

    for component in ("ollama", "model", "openclaude"):
        assert component in bootstrap
    assert "--component %i" in component_service
    assert "solarminer-intelligence-component@.service" in builder
    assert "solarminer-intelligence-component@.service" in builder.split("chmod 0644", 1)[1]


def test_intelligence_sdk_service_does_not_apply_unverified_cpu_or_memory_hard_caps():
    service = (ROOT / "packaging" / "solarminer-intelligence.service").read_text(encoding="utf-8")
    assert "MemoryMax=" not in service
    assert "CPUQuota=" not in service
    assert "OLLAMA_NUM_PARALLEL=1" in (ROOT / "packaging" / "solarminer-intelligence-bootstrap").read_text(encoding="utf-8")


def test_openclaude_install_retries_transient_registry_failures_and_surfaces_safe_cause():
    bootstrap = (ROOT / "packaging" / "solarminer-intelligence-bootstrap").read_text(encoding="utf-8")
    assert "intelligence_npm_ci" in bootstrap
    assert "after three attempts" not in bootstrap
    assert "após três tentativas (npm: $NPM_ERROR_CODE)" in bootstrap
    assert "NPM_CONFIG_FETCH_RETRIES=2" in bootstrap
    assert "NPM_CONFIG_FETCH_TIMEOUT=120000" in bootstrap
    assert "--fetch-retries=2" in bootstrap


def test_openclaude_npm_ci_retries_transient_failure_and_keeps_registry_details_out_of_ui(tmp_path):
    status_path = tmp_path / "bootstrap-status.json"
    log_path = tmp_path / "bootstrap.log"
    responses = iter([
        CompletedProcess([], 1, "npm error code ECONNREFUSED\nnpm error request https://registry.npmjs.org/pkg?token=secret\n", ""),
        CompletedProcess([], 0, "installed\n", ""),
    ])
    delays = []

    error = run_npm_ci(
        ["npm", "ci"], log_path=log_path, status_path=status_path,
        run=lambda *_args, **_kwargs: next(responses), delay=delays.append,
    )

    assert error is None
    assert delays == [2]
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["message"] == "npm ci falhou (ECONNREFUSED); nova tentativa 2/3."
    assert "secret" not in status["message"]
    assert "token=secret" in log_path.read_text(encoding="utf-8")


def test_openclaude_npm_ci_stops_after_bounded_attempts_and_reports_error_code(tmp_path):
    status_path = tmp_path / "bootstrap-status.json"
    log_path = tmp_path / "bootstrap.log"
    calls = []
    delays = []

    error = run_npm_ci(
        ["npm", "ci"], log_path=log_path, status_path=status_path,
        run=lambda *_args, **_kwargs: calls.append(1) or CompletedProcess([], 1, "npm error code ETIMEDOUT\n", ""),
        delay=delays.append,
    )

    assert error == "ETIMEDOUT"
    assert len(calls) == 3
    assert delays == [2, 4]
    assert "ETIMEDOUT" in log_path.read_text(encoding="utf-8")


def test_openclaude_npm_ci_converts_attempt_timeout_to_explicit_failure(tmp_path):
    status_path = tmp_path / "bootstrap-status.json"
    log_path = tmp_path / "bootstrap.log"

    # subprocess.TimeoutExpired is the specific exception handled by the runner.
    import subprocess
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["npm", "ci"], 1800, output="partial output")

    error = run_npm_ci(
        ["npm", "ci"], log_path=log_path, status_path=status_path,
        attempts=1, run=timeout,
    )

    assert error == "ETIMEDOUT"
    assert "30-minute attempt timeout" in log_path.read_text(encoding="utf-8")


def test_openclaude_runtime_is_installed_from_signed_local_bundle_when_available():
    bootstrap = (ROOT / "packaging" / "solarminer-intelligence-bootstrap").read_text(encoding="utf-8")
    builder = (ROOT / "packaging" / "build-deb.sh").read_text(encoding="utf-8")
    workflow = (ROOT.parent / ".github" / "workflows" / "gateway-release.yml").read_text(encoding="utf-8")

    assert 'openclaude-node-modules.tar.xz' in bootstrap
    assert 'tar --extract --xz --file "$BUNDLED_NODE_MODULES"' in bootstrap
    assert 'npm ci OpenClaude/MCP falhou após três tentativas' in bootstrap
    assert 'openclaude-node-modules.tar.xz' in builder
    assert 'RUNTIME_NODE_MODULES_KB=$(du -sk "$RUNTIME_NODE_MODULES"' in builder
    assert 'npm ci --prefix "$SDK_ROOT"' in workflow
    assert '"$PWD/packaging/intelligence-runtime"' in workflow


def test_ollama_model_pull_retries_a_dropped_stream_and_finishes_from_cached_layers(tmp_path):
    state_path = tmp_path / "bootstrap-status.json"
    attempts = []
    first_event = json.dumps({"status": "pulling", "digest": "sha256:fixture", "total": 100, "completed": 40}).encode() + b"\n"
    completed_events = b"\n".join([
        json.dumps({"status": "pulling", "digest": "sha256:fixture", "total": 100, "completed": 100}).encode(),
        json.dumps({"status": "success"}).encode(), b"",
    ])

    class OllamaFixture(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            attempts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            if len(attempts) == 1:
                self.send_header("Content-Length", str(len(first_event) + 32))
                self.end_headers()
                self.wfile.write(first_event)
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            self.send_header("Content-Length", str(len(completed_events)))
            self.end_headers()
            self.wfile.write(completed_events)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), OllamaFixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        pull_model("qwen3.5:9b-q4_K_M", state_path,
                   endpoint=f"http://127.0.0.1:{server.server_port}/api/pull",
                   timeout=2, attempts=3, retry_delay=0)
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    assert len(attempts) == 2
    assert attempts[0] == {"name": "qwen3.5:9b-q4_K_M", "stream": True}
    status = json.loads(state_path.read_text(encoding="utf-8"))
    assert status["stage"] == "downloading_model"
    assert status["percent"] == 100
    assert status["downloaded_bytes"] == 100
    assert status["state"] == "running"


def test_ollama_model_detection_distinguishes_installed_missing_and_invalid_responses():
    class Response:
        def __init__(self, value):
            self.value = json.dumps(value).encode()
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass
        def read(self):
            return self.value

    model = "qwen3.5:9b-q4_K_M"
    present = {"models": [{"name": model, "size": 1}]}
    assert query_model_state(model, opener=lambda *_args, **_kwargs: Response(present)) == "installed"
    assert query_model_state(model, opener=lambda *_args, **_kwargs: Response({"models": []})) == "missing"
    try:
        query_model_state(model, opener=lambda *_args, **_kwargs: Response({"unexpected": []}))
    except RuntimeError as error:
        assert str(error) == "ollama_model_list_response_invalid"
    else:
        raise AssertionError("invalid model-list response must fail closed")


def test_ollama_model_detection_does_not_treat_connection_errors_as_missing():
    def unavailable(*_args, **_kwargs):
        raise ConnectionError("connection refused")

    try:
        query_model_state("qwen3.5:9b-q4_K_M", opener=unavailable)
    except ConnectionError:
        pass
    else:
        raise AssertionError("unavailable Ollama API must fail closed instead of prompting a pull")
