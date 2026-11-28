# SolarMiner Gateway CODE02 v0.6.282

- Give the startup emblem dimensional lighting and shading: a convex, flat-based solar hemisphere on the front and the circular Solar Miner mark on the reverse.
- Keep the vertical flip animation and the three-second minimum startup display.
- During authenticated startup, fetch the Home energy, weather, equipment and site payload before dismissing the splash; show whether current readings were confirmed, absent, stale or failed. Abort this initial fetch after 12 seconds so startup cannot hang indefinitely.
- Do not interpret a successful endpoint probe as confirmation that Home data was loaded.
- Bump the static PWA cache identifier.
