# SolarMiner Gateway 0.6.313

- Adds local Shelly Gen1/Gen2 state values as automation starters and conditions when a fresh, verified LAN reading exposes them.
- Preserves Shelly component status in the automation telemetry path, with the same fail-closed freshness checks used for local Tuya evidence.
- Extends the PWA automation editor to save and reopen Shelly starter types.
- Adds regression coverage for Shelly state triggers, conditions, stale readings and editor contracts.
