# SolarMiner Gateway CODE02 v0.6.290

- Pace active ARP discovery into batches and retry only IP addresses that did not respond, improving capture on busy LANs and low-power Wi-Fi devices.
- Report discovery signal counts for ARP, SSDP/mDNS announcements, TCP, and ICMP in the Gateway scan result and Owner PWA.
- Bump the embedded Owner PWA to 0.5.215 and invalidate the previous static cache.
