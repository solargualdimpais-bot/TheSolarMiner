# SolarMiner Gateway CODE02 v0.6.277

## Intelligence diagnostics

- Correlate Gateway, PWA, OpenClaude agent and Ollama boundaries with one Diagnostic ID in the Owner Gateway console.
- Record provider endpoint, HTTP status, response timing, stream byte/chunk counts, reasoning/content character counts, completion reason and SDK event/text counts.
- Mark agent timeout, provider transport/stream errors, SDK events, MCP calls and final answer stages separately.
- Keep short, redacted request/response previews behind a temporary service environment flag for this investigation.
- Ensure the persistent SDK error log creates its directory before writing and reports safe write failures.

## Compatibility

- Preserve the existing Ollama, Qwen, OpenClaude SDK and MCP behavior; diagnostics observe and pass through provider streams.
- Add the Intelligence service to Owner Gateway journal diagnostics and expose an Intelligence/Ollama filter.
