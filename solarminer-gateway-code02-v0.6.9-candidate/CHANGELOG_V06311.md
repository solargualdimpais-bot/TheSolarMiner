# SolarMiner Gateway 0.6.311

- Fixes restoration of device states when a bounded automation exits after an IF/ELSE branch was selected.
- Persists only the resolved switch actions needed to restore the scope baseline, so later evaluations and Gateway restarts do not select a different branch.
- Adds an integration regression test covering branch selection, persisted scope state, and restoration after the validity window ends.