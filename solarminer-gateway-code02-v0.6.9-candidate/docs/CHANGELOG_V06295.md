# Gateway 0.6.295

- Add layered local network discovery using Nmap TCP/UDP service and OS fingerprinting, HTTP title/server headers and TLS certificate details.
- Observe DHCP client broadcasts when visible to the Gateway and correlate client MAC, ARP/Nmap MAC, hostnames, OUI vendor and service evidence by IP.
- Keep one discovery row per responding IP when an extender/router presents a shared MAC; never infer a downstream client MAC from the proxy MAC.
- Provision Nmap on Gateway startup when package repositories are reachable; keep the service available with other discovery methods if installation fails, and report a partial-scan warning. Bound the scan time.
- Extend the PWA scan request timeout to allow the bounded multi-layer scan to complete.\n- Show per-IP discovery signals, MAC-source differences and candidate router/AP context in the Owner scan results.
