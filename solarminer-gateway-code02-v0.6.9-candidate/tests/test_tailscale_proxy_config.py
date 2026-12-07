from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_nginx_proxies_verify_backend_using_certificate_dns_san():
    nginx_config = (ROOT / "packaging/solarminer-gateway-nginx.conf").read_text()
    tailscale_script = (ROOT / "packaging/solarminer-tailscale-cert").read_text()
    tailscale_service = (ROOT / "packaging/solarminer-tailscale-cert.service").read_text()
    assert "ProtectSystem=strict" in tailscale_service
    assert "ReadWritePaths=/etc/solarminer /etc/nginx/conf.d /var/log /run" in tailscale_service
    assert "systemctl start nginx.service" in tailscale_script
    assert 'nginx_diagnostic=$(nginx -t 2>&1)' in tailscale_script
    assert "printf '%s\\n' \"$nginx_diagnostic\" | tee -a \"$LOG\"" in tailscale_script
    postinst = (ROOT / "packaging/postinst").read_text()
    usb_installer = (ROOT / "packaging/install-from-usb.sh").read_text()

    # postinst provisions DNS:localhost in the backend certificate. Nginx
    # must verify that DNS identity, rather than treating the upstream IP as a
    # DNS name when it validates the TLS certificate.
    assert 'DNS:localhost' in postinst
    # The API, static PWA, Owner console, terminal, Intelligence, and
    # long-running Deye history import each use a TLS-verified backend location.
    assert nginx_config.count("proxy_ssl_name localhost;") == 8
    assert "location = /api/v1/integrations/deye-cloud/history/import" in nginx_config
    assert "proxy_read_timeout 600s;" in nginx_config
    update_start = nginx_config.index("location = /api/v1/system/update/check {")
    update_end = nginx_config.index("\n    }", update_start)
    update_location = nginx_config[update_start:update_end]
    assert "proxy_read_timeout 900s;" in update_location
    assert "proxy_send_timeout 900s;" in update_location
    assert "proxy_ssl_verify on;" in update_location
    assert "proxy_ssl_name localhost;" in update_location
    ask_start = nginx_config.index("location = /api/v1/intelligence/ask {")
    ask_end = nginx_config.index("\n    }", ask_start)
    ask_location = nginx_config[ask_start:ask_end]
    assert "proxy_read_timeout 315s;" in ask_location
    assert "proxy_send_timeout 315s;" in ask_location
    assert "access_log /var/log/nginx/solarminer-intelligence-access.log solarminer_intelligence;" in ask_location
    assert '"diagnostic_id":"$arg_diagnostic_id"' in nginx_config
    assert 'location = /api/v1/intelligence/ask' in tailscale_script
    assert 'access_log /var/log/nginx/solarminer-intelligence-access.log solarminer_intelligence;' in tailscale_script
    assert 'proxy_set_header Host \\$host;' in tailscale_script
    assert 'proxy_set_header X-Real-IP \\$remote_addr;' in tailscale_script
    assert 'proxy_set_header X-Forwarded-For \\$remote_addr;' in tailscale_script
    assert '"upstream_status":"$upstream_status"' in nginx_config
    assert 'location = /api/v1/intelligence/ask {' in tailscale_script
    assert 'access_log /var/log/nginx/solarminer-intelligence-access.log solarminer_intelligence;' in tailscale_script
    assert "proxy_ssl_name localhost;" in ask_location
    gateway_app = (ROOT / "src/solarminer_gateway/app.py").read_text(encoding="utf-8")
    agent_service = (ROOT / "tools/solarminer_intelligence_mcp/agent-service.mjs").read_text(encoding="utf-8")
    pwa_auth = (ROOT / "web/pwa/gateway-auth.js").read_text(encoding="utf-8")
    assert 'request.query_params.get("diagnostic_id")' in gateway_app
    assert 'new URLSearchParams({ diagnostic_id: diagnosticId })' in pwa_auth
    assert 'HTTPConnection("127.0.0.1", 8765, timeout=305)' in gateway_app
    assert "development ? 20 * 60 * 1000 : 300000" in agent_service
    assert "const timeoutMs = 320000;" in pwa_auth
    assert "location = /api/v1/intelligence/workspace-tests" in nginx_config
    assert "proxy_ssl_name 127.0.0.1;" not in nginx_config
    assert "proxy_ssl_name localhost;" in tailscale_script
    assert "proxy_ssl_name 127.0.0.1;" not in tailscale_script

    # A no-op is safe only after Nginx is active and the exact candidate was
    # previously applied successfully. Failed reloads must be retried.
    assert 'APPLIED=/run/solarminer-tailscale-cert.applied' in tailscale_script
    assert 'candidate_fingerprint=$(cat "$work/nginx.conf" "$CERT" "$KEY" | sha256sum' in tailscale_script
    assert 'systemctl is-active --quiet nginx.service && [ -r "$APPLIED" ]' in tailscale_script
    assert 'mv -f "$APPLIED.new" "$APPLIED"' in tailscale_script
    assert 'fail "certificate_request_failed_and_no_valid_certificate"' in tailscale_script
    assert 'if [ "$certificate_changed" -eq 0 ] && cmp -s "$work/nginx.conf" "$CONFIG";' not in tailscale_script
    assert 'if [ "$cert_valid" -ne 1 ]; then' in tailscale_script
    assert "systemctl enable --now solarminer-tailscale-cert.timer" in postinst
    assert "systemctl disable --now solarminer-public-tls-renew.timer" in postinst
    assert "systemctl enable --now solarminer-public-tls-renew.timer" not in postinst
    # A clean USB install must verify the same HTTPS MagicDNS/SNI route used by
    # the PWA after the local Gateway health check has passed.
    assert 'systemctl start solarminer-tailscale-cert.service' in usb_installer
    assert '--resolve "$TAILSCALE_DNS:443:127.0.0.1"' in usb_installer
    assert '"https://$TAILSCALE_DNS/api/v1/health"' in usb_installer
    assert 'payload.get("status") != "ok"' in usb_installer
    assert 'if ! systemctl start solarminer-tailscale-cert.service;' in usb_installer
    assert 'AVISO: o teste HTTPS Tailscale ainda falha' in usb_installer
    assert 'ERRO TLS/Nginx (curl):' in usb_installer
    assert '|| fail "O HTTPS do endereço Tailscale não passou' not in usb_installer
    cert_timer = (ROOT / "packaging/solarminer-tailscale-cert.timer").read_text()
    assert "OnBootSec=30s" in cert_timer
    assert "OnUnitInactiveSec=2min" in cert_timer
