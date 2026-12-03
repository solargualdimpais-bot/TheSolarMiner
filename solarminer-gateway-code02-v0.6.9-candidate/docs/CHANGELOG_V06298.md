# Gateway 0.6.298 / Owner PWA 0.5.222

- Show Intelligence scheduled-analysis status, last check, latest result, and next UTC analysis in the Owner PWA.
- Keep the model smoke-test status active for its full bounded ten-minute inference window.
- Record the Ollama smoke-test transport error in the protected bootstrap log for diagnosis.
- Persist completed bootstrap checkpoints and the latest failure reason; on retry, revalidate existing components and avoid repeating successful installs or model downloads.
- Add independent systemd recovery runs for Ollama, the Qwen model, and OpenClaude.
- Retry interrupted Ollama pulls through a separately tested pull helper and fail closed when model inventory cannot be read.
- Remove unmeasured hard CPU and memory ceilings from the resident SDK process; retain the bounded Ollama context and single-model/single-request policy.
