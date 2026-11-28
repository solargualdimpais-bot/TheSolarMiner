# SolarMiner Gateway CODE02 v0.6.288

- Return actionable Energy Engine status when the sunset 24/48-hour solar forecast is not ready.
- Distinguish missing site location or PV capacity, unavailable weather, missing sunset, and incomplete hourly coverage instead of showing an unexplained dash.
- Keep retrying incomplete captures; include coverage percentages in the Energy view so the cause is visible.
- Bump the embedded Owner PWA to 0.5.213 and invalidate the previous static cache.
