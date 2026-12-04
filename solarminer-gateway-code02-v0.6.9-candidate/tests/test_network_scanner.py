from solarminer_gateway import network_scanner
from pathlib import Path


def test_gateway_sandbox_allows_netlink_interface_enumeration_and_raw_arp():
    service = Path(__file__).parents[1] / "packaging" / "solarminer-gateway.service"
    contents = service.read_text(encoding="utf-8")
    families = next(line.partition("=")[2].split() for line in contents.splitlines()
                    if line.startswith("RestrictAddressFamilies="))
    assert {"AF_NETLINK", "AF_PACKET", "AF_INET", "AF_UNIX"}.issubset(families)
    assert "AmbientCapabilities=CAP_NET_RAW" in contents


def test_arp_request_is_an_ethernet_broadcast_for_target_ip():
    frame = network_scanner._build_arp_request(
        "02:11:22:33:44:55", "192.168.10.2", "192.168.10.5")
    assert frame[:6] == b"\xff" * 6
    assert frame[6:12] == bytes.fromhex("021122334455")
    assert frame[12:14] == b"\x08\x06"
    assert frame[20:22] == b"\x00\x01"
    assert frame[38:42] == bytes((192, 168, 10, 5))


def test_arp_reply_parser_returns_sender_mac_and_ip():
    ethernet = bytes.fromhex("001122334455aabbccddeeff0806")
    arp = bytes.fromhex("0001080006040002aabbccddeeffc0a80a05") + bytes.fromhex("001122334455c0a80a02")
    assert network_scanner._parse_arp_reply(ethernet + arp) == (
        "192.168.10.5", "AA:BB:CC:DD:EE:FF")


def test_active_arp_sweep_batches_and_retries_only_unanswered_targets(monkeypatch):
    import socket

    class FakeSocket:
        def __init__(self):
            self.attempts = {}
            self.pending = []
            self.closed = False

        def bind(self, _address):
            pass

        def sendto(self, frame, _address):
            ip = socket.inet_ntoa(frame[38:42])
            self.attempts[ip] = self.attempts.get(ip, 0) + 1
            if ip.endswith(".1") or (ip.endswith(".2") and self.attempts[ip] == 2):
                self.pending.append(ip.encode("ascii"))

        def recv(self, _size):
            return self.pending.pop(0)

        def close(self):
            self.closed = True

    fake = FakeSocket()
    clock = [0.0]
    monkeypatch.setattr(network_scanner.Path, "read_text", lambda *_args, **_kwargs: "02:11:22:33:44:55")
    monkeypatch.setattr(network_scanner.socket, "AF_PACKET", 17, raising=False)
    monkeypatch.setattr(network_scanner.socket, "socket", lambda *_args: fake)
    monkeypatch.setattr(network_scanner.select, "select",
                        lambda readers, _writers, _errors, timeout: ((readers, [], []) if fake.pending else (clock.__setitem__(0, clock[0] + timeout) or ([], [], []))))
    monkeypatch.setattr(network_scanner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(network_scanner, "ARP_BATCH_SIZE", 1)
    monkeypatch.setattr(network_scanner, "ARP_BATCH_SETTLE_SECONDS", 0.1)
    monkeypatch.setattr(network_scanner, "ARP_SETTLE_SECONDS", 0.1)
    monkeypatch.setattr(network_scanner, "_parse_arp_reply",
                        lambda packet: (packet.decode("ascii"), "AA:BB:CC:DD:EE:01"))

    found = network_scanner._active_arp_sweep(
        "eth0", "192.168.10.2", ["192.168.10.1", "192.168.10.2", "192.168.10.3"])

    assert found == {"192.168.10.1": "AA:BB:CC:DD:EE:01", "192.168.10.2": "AA:BB:CC:DD:EE:01"}
    assert fake.attempts == {"192.168.10.1": 1, "192.168.10.2": 2, "192.168.10.3": 2}
    assert fake.closed is True


def test_mdns_parser_maps_local_hostname_and_manufacturer_to_ipv4():
    import struct

    def name(value):
        return b"".join(bytes((len(label),)) + label.encode("ascii") for label in value.split(".")) + b"\x00"

    owner = name("logger.local")
    address = struct.pack("!HHIH", 1, 1, 120, 4) + bytes((192, 168, 10, 44))
    txt_value = b"manufacturer=Deye"
    txt = struct.pack("!HHIH", 16, 1, 120, len(txt_value) + 1) + bytes((len(txt_value),)) + txt_value
    packet = struct.pack("!HHHHHH", 0, 0x8400, 0, 2, 0, 0) + owner + address + owner + txt

    ips, descriptions = network_scanner._mdns_records(packet)
    assert ips == {"logger.local": "192.168.10.44"}
    assert descriptions["192.168.10.44"]["hostname"] == "logger.local"
    assert descriptions["192.168.10.44"]["manufacturer"] == "Deye"


def test_scan_reports_direct_arp_tcp_and_ping_without_scanning_gateway_address(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([
        {"interface": "eth0", "address": "192.168.10.2", "network": "192.168.10.0/29"},
    ], None))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: {"192.168.10.1"})
    monkeypatch.setattr(network_scanner, "_active_arp_sweep", lambda _interface, _source, _targets: {
        "192.168.10.1": "AA:BB:CC:DD:EE:01", "192.168.10.5": "AA:BB:CC:DD:EE:05",
    })
    monkeypatch.setattr(network_scanner, "_ssdp_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_mdns_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_neighbor_macs", lambda: {})
    monkeypatch.setattr(network_scanner.time, "sleep", lambda _seconds: None)

    def probe(ip, _ports, _timeout):
        return (ip, [80] if ip == "192.168.10.3" else []) if ip in {"192.168.10.1", "192.168.10.3"} else None

    monkeypatch.setattr(network_scanner, "_probe", probe)
    monkeypatch.setattr(network_scanner, "_ping", lambda ip: ip == "192.168.10.4")
    report = network_scanner.scan_attached_networks()

    assert report["scanned_count"] == 5
    assert [host["ip"] for host in report["hosts"]] == [
        "192.168.10.1", "192.168.10.3", "192.168.10.4", "192.168.10.5",
    ]
    assert report["hosts"][0]["is_router"] is True
    assert report["hosts"][0]["discovery_methods"] == ["arp_sweep", "tcp"]
    assert report["hosts"][1]["open_ports"] == [80]
    assert report["hosts"][2]["discovery_methods"] == ["icmp"]
    assert report["hosts"][3]["mac"] == "AA:BB:CC:DD:EE:05"
    assert report["mac_ip_conflicts"] == []
    assert report["discovery_counts"] == {"arp": 2, "announcements": 0, "nmap": 0, "dhcp": 0, "tcp": 1, "icmp": 1, "http_fingerprints": 0}


def test_scan_exposes_missing_interface_discovery(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([], "interface_discovery_failed"))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: set())
    report = network_scanner.scan_attached_networks()
    assert report["networks"] == []
    assert report["hosts"] == []
    assert report["scan_error"] == "interface_discovery_failed"


def test_raw_arp_socket_failure_recovers_mac_for_a_current_tcp_response_as_neighbor(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([
        {"interface": "eth0", "address": "192.168.10.2", "network": "192.168.10.0/30"},
    ], None))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: {"192.168.10.1"})
    monkeypatch.setattr(network_scanner, "_active_arp_sweep", lambda *_args: (_ for _ in ()).throw(OSError("raw socket denied")))
    monkeypatch.setattr(network_scanner, "_ssdp_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_mdns_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_neighbor_macs", lambda: {
        "192.168.10.1": "AA:BB:CC:DD:EE:01"})
    monkeypatch.setattr(network_scanner, "_probe", lambda ip, *_args: (ip, [80]) if ip == "192.168.10.1" else None)
    monkeypatch.setattr(network_scanner, "_ping", lambda _ip: False)
    monkeypatch.setattr(network_scanner.time, "sleep", lambda _seconds: None)

    report = network_scanner.scan_attached_networks()

    assert report["scan_warnings"] == ["active_arp_unavailable"]
    assert [host["ip"] for host in report["hosts"]] == ["192.168.10.1"]
    assert report["hosts"][0]["mac"] == "AA:BB:CC:DD:EE:01"
    assert report["hosts"][0]["mac_source"] == "neighbor_table"
    assert report["hosts"][0]["discovery_methods"] == ["arp_neighbor", "tcp"]


def test_stale_neighbor_is_not_shown_without_a_current_ip_response(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([
        {"interface": "eth0", "address": "192.168.10.2", "network": "192.168.10.0/29"},
    ], None))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: set())
    monkeypatch.setattr(network_scanner, "_active_arp_sweep", lambda *_args: {})
    monkeypatch.setattr(network_scanner, "_ssdp_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_mdns_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_probe", lambda ip, *_args: (ip, [80]) if ip == "192.168.10.5" else None)
    monkeypatch.setattr(network_scanner, "_ping", lambda _ip: False)
    monkeypatch.setattr(network_scanner, "_neighbor_macs", lambda: {
        "192.168.10.3": "AA:BB:CC:DD:EE:03", "192.168.10.5": "AA:BB:CC:DD:EE:05"})

    report = network_scanner.scan_attached_networks()

    assert [host["ip"] for host in report["hosts"]] == ["192.168.10.5"]
    assert report["hosts"][0]["mac"] == "AA:BB:CC:DD:EE:05"
    assert report["hosts"][0]["mac_source"] == "neighbor_table"
    assert report["hosts"][0]["discovery_methods"] == ["arp_neighbor", "tcp"]


def test_scan_reports_one_mac_observed_on_multiple_ips(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([
        {"interface": "eth0", "address": "192.168.10.2", "network": "192.168.10.0/29"},
    ], None))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: set())
    monkeypatch.setattr(network_scanner, "_active_arp_sweep", lambda *_args: {
        "192.168.10.3": "AA:BB:CC:DD:EE:33", "192.168.10.4": "AA:BB:CC:DD:EE:33",
    })
    monkeypatch.setattr(network_scanner, "_ssdp_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_mdns_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_neighbor_macs", lambda: {})
    monkeypatch.setattr(network_scanner, "_probe", lambda *_args: None)
    monkeypatch.setattr(network_scanner, "_ping", lambda _ip: False)
    report = network_scanner.scan_attached_networks()

    assert report["mac_ip_conflicts"] == [{"mac": "AA:BB:CC:DD:EE:33", "ips": ["192.168.10.3", "192.168.10.4"]}]
    assert len(report["hosts"]) == 2
    assert [host["ip"] for host in report["hosts"]] == ["192.168.10.3", "192.168.10.4"]
    assert all(host["mac"] == "AA:BB:CC:DD:EE:33" for host in report["hosts"])
    assert all(host["mac_ip_conflict"] and host["mac_ip_shared"] for host in report["hosts"])
    assert all(host["mac_identity_state"] == "router_or_intermediary_candidate" for host in report["hosts"])
    assert all(host["mac_identity_source"] == "active_arp" for host in report["hosts"])
    assert all(host["ip_candidates"] == ["192.168.10.3", "192.168.10.4"] for host in report["hosts"])


def test_interface_discovery_uses_ioctl_when_ip_returns_no_addresses(monkeypatch):
    expected = {("eth0", "192.168.8.0/24"): {
        "interface": "eth0", "address": "192.168.8.2", "network": "192.168.8.0/24"}}
    monkeypatch.setattr(network_scanner, "_run_ip_json", lambda *_args: [])
    monkeypatch.setattr(network_scanner, "_ioctl_ipv4_interfaces", lambda: expected)
    networks, error = network_scanner._attached_ipv4_networks()
    assert networks == list(expected.values())
    assert error is None


def test_interface_discovery_distinguishes_no_address_from_enumeration_failure(monkeypatch):
    monkeypatch.setattr(network_scanner, "_run_ip_json", lambda *_args: [])
    monkeypatch.setattr(network_scanner, "_ioctl_ipv4_interfaces", lambda: {})
    assert network_scanner._attached_ipv4_networks() == ([], "no_ipv4_address_on_interfaces")

    def fail_ip(*_args):
        raise OSError("ip command unavailable")

    monkeypatch.setattr(network_scanner, "_run_ip_json", fail_ip)
    assert network_scanner._attached_ipv4_networks() == ([], "interface_discovery_failed")


def test_large_networks_are_reported_as_skipped_without_materializing_all_hosts(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([
        {"interface": "eth0", "address": "10.0.0.2", "network": "10.0.0.0/8"},
    ], None))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: set())
    report = network_scanner.scan_attached_networks()
    assert report["scanned_count"] == 0
    assert report["skipped_networks"] == ["10.0.0.0/8"]


def test_nmap_parser_extracts_tcp_udp_http_and_os_fingerprints(monkeypatch):
    import subprocess
    xml = """<?xml version='1.0'?><nmaprun><host><status state='up'/>
      <address addr='192.168.10.20' addrtype='ipv4'/>
      <address addr='AA:BB:CC:DD:EE:20' addrtype='mac' vendor='Example Vendor'/>
      <hostnames><hostname name='device.local'/></hostnames><ports>
      <port protocol='tcp' portid='80'><state state='open'/><service name='http' product='Example' version='1.2'/>
      <script id='http-title' output='Welcome'/></port>
      <port protocol='udp' portid='5353'><state state='open'/><service name='mdns'/></port>
      </ports><os><osmatch name='Linux 5.x' accuracy='95'/></os></host></nmaprun>"""
    calls=[]
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=xml, stderr='')
    monkeypatch.setattr(network_scanner.subprocess, 'run', run)
    hosts, error = network_scanner._nmap_scan(['192.168.10.0/24'])
    assert error is None
    assert hosts['192.168.10.20']['mac'] == 'AA:BB:CC:DD:EE:20'
    assert hosts['192.168.10.20']['os_guess'] == 'Linux 5.x'
    assert hosts['192.168.10.20']['open_ports'] == [80, 5353]
    services=hosts['192.168.10.20']['service_details']['nmap_services']
    assert any(item.get('output') == 'Welcome' for item in services)
    assert '-sU' in calls[0][0] and '--script' in calls[0][0]
    assert calls[0][1]['timeout'] == network_scanner.NMAP_TIMEOUT_SECONDS


def test_full_scan_correlates_nmap_and_dhcp_by_each_private_ip(monkeypatch):
    monkeypatch.setattr(network_scanner, "_attached_ipv4_networks", lambda: ([
        {"interface": "eth0", "address": "192.168.10.2", "network": "192.168.10.0/29"},
    ], None))
    monkeypatch.setattr(network_scanner, "default_gateway_ips", lambda: {"192.168.10.1"})
    monkeypatch.setattr(network_scanner, "_active_arp_sweep", lambda *_args: {
        "192.168.10.3": "AA:BB:CC:DD:EE:33", "192.168.10.4": "AA:BB:CC:DD:EE:33"})
    monkeypatch.setattr(network_scanner, "_ssdp_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_mdns_discovery", lambda _source: {})
    monkeypatch.setattr(network_scanner, "_dhcp_discovery", lambda _interface: {
        "192.168.10.3": {"mac": "AA:BB:CC:DD:EE:03", "message_type": "request", "hostname": "lamp"}})
    monkeypatch.setattr(network_scanner, "_neighbor_macs", lambda: {})
    monkeypatch.setattr(network_scanner, "_probe", lambda *_args: None)
    monkeypatch.setattr(network_scanner, "_ping", lambda _ip: False)
    nmap_targets=[]
    def nmap(targets):
        nmap_targets.extend(targets)
        return {"192.168.10.5": {"mac": "AA:BB:CC:DD:EE:05", "open_ports": [80],
            "service_details": {"nmap_services": [{"port": 80, "name": "http"}]}, "os_guess": "Linux"}}, None
    monkeypatch.setattr(network_scanner, "_nmap_scan", nmap)

    report = network_scanner.scan_attached_networks(include_nmap=True)
    hosts = {host["ip"]: host for host in report["hosts"]}
    assert set(nmap_targets) == {"192.168.10.1", "192.168.10.3", "192.168.10.4", "192.168.10.5", "192.168.10.6"}
    assert hosts["192.168.10.3"]["mac"] == "AA:BB:CC:DD:EE:33"
    assert hosts["192.168.10.3"]["client_mac"] == "AA:BB:CC:DD:EE:03"
    assert hosts["192.168.10.3"]["network_correlation"]["dhcp_arp_agree"] is False
    assert hosts["192.168.10.5"]["discovery_methods"] == ["nmap"]
    assert hosts["192.168.10.5"]["os_guess"] == "Linux"
    assert report["discovery_counts"]["dhcp"] == 1
    assert report["discovery_counts"]["nmap"] == 1
