# Gateway 0.6.296 / Owner PWA 0.5.220

- Extend local network identification with bounded HTTP/HTTPS title, server, authentication-header and TLS fingerprints on discovered web ports.
- Defer UPnP description fetches until SSDP response collection finishes, so slow device pages do not prevent collecting other multicast responses.
- Correlate DHCPv4 hostname/vendor/requested-option/server evidence by IP and observed client MAC, including clients whose DHCP request did not carry an IPv4 address yet.
- Show HTTP/TLS, UPnP, DHCP and Nmap evidence in the Owner PWA scan results and device detail.
- Keep active ARP, DHCP-client, Nmap and neighbor-table MACs explicitly attributed; shared extender/proxy MACs remain ambiguous rather than being presented as downstream client identities.
- Preserve bounded, unauthenticated, read-only discovery behavior; failed or unavailable optional Nmap scans do not stop the other methods.
- See `docs/FING_DISCOVERY_RESEARCH.md` for the documented Fing mechanisms, SolarMiner coverage and network-topology limits.
