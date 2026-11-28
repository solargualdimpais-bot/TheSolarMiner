# SolarMiner Gateway CODE02 v0.6.278

- Adds persistent photovoltaic energy forecasts for the next 24 hours and cumulative next 48 hours.
- Captures one forecast after local sunset using the configured site coordinates, hourly Open-Meteo irradiance, configured PV capacity and the learned installation performance ratio.
- Keeps the saved forecast visible through the following day and refreshes it at the next sunset; the Gateway background task performs the capture even when the PWA is closed.
- Requires at least 95% hourly forecast coverage before saving a snapshot, so an incomplete weather response is retried instead of frozen.
- Does not change inverter control, EV charging, Ollama, OpenClaude, or MCP behavior.
