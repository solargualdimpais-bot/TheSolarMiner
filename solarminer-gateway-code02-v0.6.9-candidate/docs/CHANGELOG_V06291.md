# SolarMiner Gateway CODE02 v0.6.291

- Retry the 24/48-hour solar forecast after sunset whenever the saved snapshot is absent or incomplete.
- Replace invalid saved snapshots instead of treating their database row as a completed forecast.
- Keep the scheduled sunset capture and preserve a valid snapshot until the next capture.
