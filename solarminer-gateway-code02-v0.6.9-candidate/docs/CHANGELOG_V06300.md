# Gateway 0.6.300

- Bundle the lockfile-installed OpenClaude/MCP runtime in the signed Debian release so Gateway installation does not need to reach the npm registry.
- Install the bundled runtime locally after validating the archive and preserve the existing bounded npm retry as a compatibility fallback.
- Account for the expanded runtime in the package's disk-space estimate.
