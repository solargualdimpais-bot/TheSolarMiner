# Fing network discovery: public technical evidence

Research checked on 29 November 2026. Fing documents some of its observable inputs and products, but does not publish the complete implementation of Fing Desktop's discovery engine. The notes below distinguish published behavior from reasonable inference; they do not claim access to Fing's proprietary code or a byte-for-byte equivalent scanner.

## What Fing publicly documents

### Local link discovery and IP probes

Fing's CLI guide describes an adaptive discovery engine. When the scanner is on the same local network, Fing uses a dedicated data-link-layer approach; when scanning a non-local network it falls back to IP-layer ICMP and TCP. That distinction explains why a desktop connected directly to Wi-Fi/Ethernet can see neighbors that a router's DHCP client page omits. It also explains why an agent on another routed segment cannot learn downstream MAC addresses simply by scanning the router's IP.

Fing Desktop on Windows documents installation of Npcap, which supplies packet capture and link-layer access. This supports the role of a packet capture/low-level network driver, but Fing does not publicly specify every probe, retry, or packet schedule used in every OS/version.

### Protocol enrichment

Fing's device-recognition documentation and CLI/API guides identify protocol-derived fields and recognition sources that include:

- ARP/link-layer MAC observations and IEEE OUI manufacturer data.
- DHCPv4/v6 client data, including hostnames, vendor identifiers/classes and requested parameters/options.
- DNS names and NetBIOS information.
- Bonjour/mDNS service records and device metadata.
- SSDP/UPnP device descriptions, services, manufacturer/model and names.
- HTTP metadata, including User-Agent where the relevant FingKit/on-gateway capability is enabled.
- SNMP system identity and service information where available and configured.
- TCP/IP service and OS fingerprinting; Fing's deep scan help describes additional HTTP(S), SSH, Telnet, FTP and SMB information.

These inputs are evidence, not guarantees. A device may not advertise a service, may block probes, may be asleep, or may use a randomized/private MAC. Fing itself describes recognition as best effort and allows user correction.

### Recognition and correlation

Fing documents both network-protocol fingerprinting and a separate device-recognition database/engine. Its cloud API guide describes recognition based on correlations and machine-learning models. Public documentation describes the input categories and outcome, but not the full model, weights, or a reproducible local implementation. Fing's published offline database is large and contains manufacturer and protocol fingerprint data; reproducing its global device-name/model recognition exactly would require licensed data and implementation details that are not publicly available.

Fing Desktop also exposes a documented local API for applications to read the inventory of a running Fing Desktop agent. That is an integration option when the user's Fing Desktop instance and API access are present; it is not an independent discovery protocol and is not used by this Gateway.

## SolarMiner implementation and coverage

| Evidence source | Gateway behavior |
| --- | --- |
| Active ARP | Sends bounded Ethernet ARP sweeps on directly attached private IPv4 networks and records the IP/MAC pair from replies. |
| TCP/ICMP | Probes common TCP ports and uses ping as a fallback. A TCP refusal still counts as a responding host; open ports are kept separately. |
| DHCPv4 | Passively observes visible client Discover/Request/Inform broadcasts. Records client MAC, hostname, vendor class, requested parameter list and server identifier, then correlates by IP and MAC. It does not fabricate a DHCP client list from the router. |
| mDNS/Bonjour | Queries common DNS-SD service types and reads advertised host/service metadata. |
| SSDP/UPnP | Sends SSDP M-SEARCH, reads responder headers and fetches a small device description only from the same private IP that sent the response. |
| Nmap | Optional, bounded local scan for TCP/UDP services, light service versions and OS hints; selected read-only scripts gather HTTP title/header, TLS certificate, NetBIOS, SMB, SSH host-key and SNMP identity when exposed. If Nmap is unavailable or fails, other discovery methods continue. |
| HTTP/TLS | For open web ports only, makes a bounded unauthenticated GET of `/` and records status, server/content-type/auth headers, a short HTML title and TLS negotiation details. No credentials or cookies are sent. |
| MAC/OUI | Uses the system's IEEE/vendor prefix database when available. An OUI is a vendor hint, not proof of a device model or owner. |
| Cross-source correlation | Keeps a row per responding IP and reports ARP, Nmap and DHCP MAC evidence separately. Default-route and DHCP-server matches plus UPnP text can identify a router/AP candidate. Shared/proxy MACs remain marked as ambiguous; the Gateway never claims that a router's MAC is a downstream client's real MAC. |

## Limits that matter for extenders and routers

ARP only reveals the MAC that answered on the Gateway's own Ethernet broadcast domain. A wireless extender in bridge/repeater mode may proxy or rewrite client MAC addresses; a router in NAT mode separates its downstream subnet. In those cases, a scan from the Gateway cannot reliably recover each hidden client's real MAC. Correct client identity requires a client list/API from that router/extender, or a scanner attached to the downstream link. The Gateway currently does not log in to arbitrary routers or use their private admin APIs.

DHCP discovery is passive and only sees broadcasts that reach the Gateway's interface during the scan. It may miss a device that is already leased and silent. HTTP and Nmap fingerprints are likewise limited to reachable services and can be filtered. The discovery API is intended for the directly attached private LANs and has an address/time budget; it does not scan arbitrary public addresses.

## Sources

- Fing CLI User Guide (adaptive link-layer vs. IP-layer discovery; protocol enrichment fields): <https://get.fing.com/fing-business/devrecog/documentation/Fing_CLI.pdf>
- Fing Cloud API guide (network fingerprinting and separate recognition/correlation engine): <https://get.fing.com/fing-business/devrecog/documentation/Fing_Cloud_Api.pdf>
- Fing Device Recognition Database guide (MAC/OUI and DHCP/HTTP/DNS fingerprint categories): <https://get.fing.com/fing-business/devrecog/documentation/Fing_Device_Recognition_Database.pdf>
- Fing Desktop install guide (Npcap on Windows): <https://help.fing.com/hc/en-us/articles/27933352157468-How-to-Install-Fing-Desktop-on-Windows-and-macOS>
- Fing Device Recognition help (best-effort recognition and limits): <https://help.fing.com/hc/en-us/articles/26228162005916-Device-Recognition>
- Fing Network View / Deep Scan help (additional service details): <https://help.fing.com/hc/en-us/articles/26652272065820-Network-View>
- Fing DHCP Discovery help (DHCP server discovery tool): <https://help.fing.com/hc/en-us/articles/26046618609564-Tools-DHCP-Discovery>
- Fing Desktop Local API: <https://www.fing.com/integrations/local-api/>
