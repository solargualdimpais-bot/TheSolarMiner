# SolarMiner Gateway 0.6.310

- Treats an explicitly unconfirmed device command as an action failure.
- Enforces the configured stop/continue policy for unconfirmed actions, retaining the failed action for safe retry or recording it before continuing.
- Adds regression coverage for both error-policy paths.
