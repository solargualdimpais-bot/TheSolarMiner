# SolarMiner Gateway 0.6.308

- Added nested AND, OR, and NOT conditions with bounded depth and node counts. NOT fails closed when the underlying reading is unavailable or stale.
- Added conditional action blocks in the Owner PWA. The Gateway evaluates the condition when a run starts, snapshots the selected branch, and resumes that same linear queue after retries or restarts.
- Conditional branches use only the existing authenticated local Tuya/Shelly action adapters and retain capability checks for both branches.
- Added regression tests for nested logic, stale evidence, branch selection, validation bounds, and the PWA authoring flow.
