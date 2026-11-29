# SolarMiner Gateway CODE02 v0.6.289

- Recover the daily 24/48-hour solar forecast after sunset when the scheduled capture was missed, anchoring the recovery horizon at the current time.
- Persist available partial forecasts instead of discarding them when the 48-hour weather horizon is incomplete; uncovered intervals are conservatively counted as zero.
- Show partial-coverage percentages and recovery status in the Energy view so the displayed estimate is clearly qualified.
- Add regression cases for partial persistence and missed-sunset recovery.
- Bump the embedded Owner PWA to 0.5.214 and invalidate the static cache.
