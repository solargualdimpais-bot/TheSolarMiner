# Gateway 0.6.302 / Owner PWA 0.5.223

- Persist the exact submitted Intelligence report request and Gateway rejection details in a bounded local outbox before delivery.
- Retry delivery diagnostics after Gateway connectivity returns, reconcile requests whose report was stored before a response was lost, and avoid duplicate private GitHub issues on repeated submissions.
- Expose failed report deliveries and their redacted submitted payloads in Owner → Intelligence → Reports.
- Preserve large submitted payloads within the request contract while redacting recognized credentials.
- Keep a configured Tuya MAC as the device identity when the extender makes its IP ambiguous; never select one of several ARP IPs or replace the saved MAC with the extender MAC.
