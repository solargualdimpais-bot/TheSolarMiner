# SolarMiner Gateway CODE02 v0.6.293

- Add persistent multi-condition automation rules with all/any trigger logic and device/weather validity conditions.
- Evaluate user rules every second without letting slow device actions or waits block other rules.
- Execute ordered automation tasks, delays, and activation changes to other automations with retryable failures.
- Support all-day, daytime, nighttime, and custom validity windows; bounded windows restore changed switch states at expiry, while all-day validity never auto-reverts.
- Support fixed and solar schedules with before/after offsets and recurrence.
- Bundle Owner PWA 0.5.217 with the automation rule builder and schedule, weather, validity, and task selectors.

Validation: focused Python and PWA suites pass locally. The official Linux release workflow runs the full Gateway suite, package verification, rollback checks, Ed25519 signing, and release publication before an update is offered.