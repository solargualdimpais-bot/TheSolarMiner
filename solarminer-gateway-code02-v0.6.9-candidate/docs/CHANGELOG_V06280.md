# SolarMiner Gateway CODE02 v0.6.280

- Reconcile the Tailscale HTTPS Nginx virtual host only after a successful start/reload; retry failed applies and restore prior config/certificates on failure.
- Preserve a still-valid Tailscale certificate when renewal is temporarily unavailable; report failure when no valid certificate remains.
- PWA connection startup probes saved endpoint candidates and retries transient transport failures once, without endpoint failover for authenticated sessions.
- Keep per-endpoint connectivity checks isolated and report browser transport failures without mutating native exceptions.
- Refresh the PWA static cache identifier.