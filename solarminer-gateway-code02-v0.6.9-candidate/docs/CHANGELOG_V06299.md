# Gateway 0.6.299

- Retry deterministic OpenClaude/MCP `npm ci` up to three times with bounded npm fetch retries, backoff, and per-attempt timeout.
- Surface npm's safe error code and retry progress in the Intelligence bootstrap status; keep full npm diagnostics in the protected Gateway log.
- Preserve the validated Ollama and Qwen installation while retrying OpenClaude dependencies.
