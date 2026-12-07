import { parseInviteQr, verifyGatewayIdentityChallenge, signInviteRedemption, signGatewayLogin, validateGatewayUrl } from "./gateway-connection.js";

let bearerToken = null;
let currentUser = null;
let currentGateway = null;
let heartbeatTimer = null;
let lastPresence = { state: "unknown", reason: "not_authenticated" };
const DB_NAME = "solarminer-device-identity-v1";
const STORE_NAME = "identities";

function nonce() {
  const bytes = crypto.getRandomValues(new Uint8Array(24));
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}
function toBase64(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}
function pem(label, bytes) {
  const encoded = toBase64(bytes).match(/.{1,64}/g)?.join("\n") || "";
  return `-----BEGIN ${label}-----\n${encoded}\n-----END ${label}-----`;
}
function openIdentityDb() {
  if (!globalThis.indexedDB) throw new Error("Este browser não permite armazenamento seguro de identidade do dispositivo.");
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () => request.result.createObjectStore(STORE_NAME, { keyPath: "gatewayUrl" });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(new Error("Não foi possível abrir o armazenamento da identidade."));
  });
}
async function identityDbRequest(mode, operation) {
  const db = await openIdentityDb();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, mode);
      const store = tx.objectStore(STORE_NAME);
      const request = operation(store);
      request.onsuccess = () => resolve(request.result ?? null);
      request.onerror = () => reject(new Error("A operação de identidade não foi concluída."));
      tx.onabort = () => reject(new Error("O browser abortou a gravação da identidade."));
    });
  } finally { db.close(); }
}
async function createDeviceIdentity(gatewayUrl, gatewayFingerprint) {
  // Exportability is used only to derive the public key. The persisted private key
  // is immediately re-imported as non-extractable; the exported PKCS#8 buffer is zeroed.
  const generated = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const publicDer = new Uint8Array(await crypto.subtle.exportKey("spki", generated.publicKey));
  const privateDer = new Uint8Array(await crypto.subtle.exportKey("pkcs8", generated.privateKey));
  let privateKey;
  try { privateKey = await crypto.subtle.importKey("pkcs8", privateDer, { name: "Ed25519" }, false, ["sign"]); }
  finally { privateDer.fill(0); }
  return { gatewayUrl, gatewayFingerprint, publicKeyPem: pem("PUBLIC KEY", publicDer), privateKey, deviceId: null, createdAt: new Date().toISOString() };
}
export async function loadDeviceIdentity(gatewayUrl) {
  const normalized = validateGatewayUrl(gatewayUrl, { allowLocalHttp: ["localhost", "127.0.0.1", "::1"].includes(location.hostname.replace(/^\[|\]$/g, "")) }).origin;
  return identityDbRequest("readonly", store => store.get(normalized));
}
async function gatewayRequest(baseUrl, path, { method = "GET", body, authenticated = false, token = bearerToken, signal, diagnosticId } = {}) {
  const base = validateGatewayUrl(baseUrl, { allowLocalHttp: ["localhost", "127.0.0.1", "::1"].includes(location.hostname.replace(/^\[|\]$/g, "")) });
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (authenticated) {
    if (!token) throw new Error("É necessária uma sessão autenticada do Gateway.");
    headers.Authorization = `Bearer ${token}`;
  }
  if (diagnosticId) headers["X-SolarMiner-Diagnostic-ID"] = diagnosticId;
  let response;
  try {
    response = await fetch(new URL(path, base.origin), {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "omit", cache: "no-store", redirect: "error", signal,
    });
  } catch (error) {
    const normalized = normalizeGatewayTransportError(error);
    normalized.clientStage = "pwa_fetch_no_response_headers";
    throw normalized;
  }
  let data = null;
  try { data = await response.json(); } catch { /* HTTP error body may be empty or non-JSON. */ }
  if (response.status === 401 && authenticated) {
    bearerToken = null; currentUser = null; lastPresence = { state: "unknown", reason: "session_expired" };
    if (heartbeatTimer) clearInterval(heartbeatTimer); heartbeatTimer = null;
  }
  if (!response.ok) {
    const detail = typeof data?.detail === "string" ? data.detail : `HTTP_${response.status}`;
    const message = ({
      bootstrap_origin_not_allowed: "A origem desta PWA não está autorizada pelo Gateway.",
      bootstrap_token_invalid_or_expired: "O token de bootstrap expirou ou é inválido. No Gateway, renova-o localmente como root.",
      bootstrap_password_invalid: "A palavra-passe não corresponde à que foi definida na consola do Gateway durante a instalação.",
      bootstrap_attempts_limited: "Demasiadas tentativas. Aguarda 15 minutos antes de tentar novamente.",
      login_attempts_limited: "Demasiadas tentativas de início de sessão. Aguarda alguns minutos antes de tentar novamente.",
      bootstrap_unavailable: "O Gateway já não permite criar o primeiro Owner.",
      invalid_credentials_or_device: "Utilizador ou palavra-passe incorretos, ou este dispositivo não está associado à conta.",
      device_not_associated: "Este dispositivo ainda não está associado a essa conta. Confirma as credenciais ou remove a identidade antiga deste browser.",
      ev_tesla_not_configured: "Configura primeiro a ligação Tesla em Energia → Carregador EV.",
      ev_tesla_read_failed: "O Gateway não conseguiu ler o estado de carga Tesla. Confirma a região, a autorização Fleet e o veículo selecionado.",
      invalid_tesla_vehicle_ids: "Seleciona apenas um veículo Tesla para o carregamento.",
      deye_cloud_auth_rejected: "A Deye Cloud recusou a autenticação. Confirma App ID, App Secret, e-mail, palavra-passe e centro de dados.",
      deye_cloud_permission_denied: "A Deye Cloud autenticou o pedido, mas recusou o acesso a esta conta ou estação.",
      deye_cloud_endpoint_not_found: "A Deye Cloud não reconheceu o endpoint para este centro de dados. Confirma a região selecionada.",
      deye_cloud_rate_limited: "A Deye Cloud limitou os pedidos. Aguarda antes de tentar importar novamente.",
      deye_cloud_upstream_timeout: "A Deye Cloud demorou demasiado a responder ao pedido de histórico.",
      deye_cloud_connection_failed: "O Gateway não conseguiu estabelecer ligação à Deye Cloud.",
      deye_cloud_invalid_response: "A Deye Cloud devolveu uma resposta que o Gateway não conseguiu interpretar.",
      antminer_control_credentials_required: "O teste de ligação é independente do controlo. Para enviar comandos Braiins OS, configura e guarda o utilizador e a palavra-passe próprios do minerador."
    })[detail] || detail;
    const error = new Error(message);
    error.status = response.status;
    error.detail = detail;
    throw error;
  }
  return data;
}

export function normalizeGatewayTransportError(error) {
  // Browser fetch failures may be DOMException objects whose `code` property
  // is read-only. Never annotate the original exception: downstream analysis
  // handlers need a normal, mutable Error instance for Diagnostic ID fields.
  const message = typeof error?.message === "string" ? error.message : "Gateway request failed";
  const name = typeof error?.name === "string" && /^[A-Za-z][A-Za-z0-9]{0,63}$/.test(error.name)
    ? error.name : "Error";
  const normalized = new Error(message);
  normalized.name = name;
  normalized.code = name === "AbortError" ? "timeout" : "transport_error";
  return normalized;
}
async function startPresenceHeartbeat() {
  if (heartbeatTimer) clearInterval(heartbeatTimer);
  const send = async () => {
    if (!bearerToken || !currentGateway) return;
    try {
      lastPresence = await gatewayRequest(currentGateway, "/api/v1/presence/heartbeat", { method: "POST", body: {}, authenticated: true });
    } catch (error) {
      lastPresence = { state: "unknown", reason: error.status === 401 ? "session_expired" : "heartbeat_failed" };
      if (error.status === 401 && currentGateway) {
        try { await loginGateway({ gatewayUrl: currentGateway }); }
        catch { if (heartbeatTimer) clearInterval(heartbeatTimer); heartbeatTimer = null; }
      }
    }
  };
  await send();
  heartbeatTimer = setInterval(send, 60_000);
}
export function presenceInfo() { return { ...lastPresence }; }

export async function readGatewayBootstrapStatus(gatewayUrl) {
  return gatewayRequest(gatewayUrl, "/api/v1/bootstrap/status");
}

export async function bootstrapGatewayOwner({ gatewayUrl, username, password }) {
  const base = validateGatewayUrl(gatewayUrl, { allowLocalHttp: ["localhost", "127.0.0.1", "::1"].includes(location.hostname.replace(/^\[|\]$/g, "")) }).origin;
  const bootstrapStatus = await readGatewayBootstrapStatus(base);
  if (!["BOOTSTRAP_PENDING", "OWNER_SETUP_REQUIRED"].includes(bootstrapStatus.state)) throw new Error("O Gateway não está à espera da criação inicial do Owner.");
  const ts = Math.floor(Date.now() / 1000), challengeNonce = nonce();
  const challenge = await gatewayRequest(base, `/api/v1/gateway/identity?timestamp=${ts}&nonce=${challengeNonce}`);
  const identity = await createDeviceIdentity(base, challenge.fingerprint_sha256);
  const normalizedUsername = username.trim();
  const timestamp = Math.floor(Date.now() / 1000), requestNonce = nonce();
  const canonical = new TextEncoder().encode(`BOOTSTRAP\n${normalizedUsername}\n${timestamp}\n${requestNonce}`);
  const signatureBytes = new Uint8Array(await crypto.subtle.sign({ name: "Ed25519" }, identity.privateKey, canonical));
  const signature = Array.from(signatureBytes, b => b.toString(16).padStart(2, "0")).join("");
  const result = await gatewayRequest(base, "/api/v1/bootstrap/owner", { method: "POST", body: {
    username: normalizedUsername, password,
    public_key_pem: identity.publicKeyPem, signature, timestamp, nonce: requestNonce
  } });
  identity.deviceId = result.device_id;
  identity.userId = result.user_id;
  await identityDbRequest("readwrite", store => store.put(identity));
  const login = await loginGateway({ gatewayUrl: base });
  return { ...result, login, gatewayUrl: base, identityValidated: true, gatewayFingerprint: challenge.fingerprint_sha256 };
}

export async function redeemGatewayInvite({ qrText, username, password, mac }) {
  const invite = parseInviteQr(qrText, { allowLocalHttp: ["localhost", "127.0.0.1", "::1"].includes(location.hostname.replace(/^\[|\]$/g, "")) });
  let gatewayUrl = null, lastError = null;
  for (const endpoint of invite.gatewayUrls || [invite.gatewayUrl]) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 7000);
    try {
      const timestamp = Math.floor(Date.now() / 1000), challengeNonce = nonce();
      const challenge = await gatewayRequest(endpoint, `/api/v1/gateway/identity?timestamp=${timestamp}&nonce=${challengeNonce}`, { signal: controller.signal });
      await verifyGatewayIdentityChallenge(invite, challenge);
      gatewayUrl = endpoint;
      break;
    } catch (error) { lastError = error; }
    finally { clearTimeout(timeout); }
  }
  if (!gatewayUrl) throw new Error(`Não foi possível ligar ao Gateway pela LAN nem pelo Tailscale. ${lastError?.message || "Confirma a ligação à rede."}`);
  const identity = await createDeviceIdentity(gatewayUrl, invite.fingerprint);
  const payload = await signInviteRedemption({ privateKey: identity.privateKey, token: invite.token,
    username, password, mac, publicKeyPem: identity.publicKeyPem, timestamp: Math.floor(Date.now() / 1000), nonce: nonce() });
  const result = await gatewayRequest(gatewayUrl, "/api/v1/invites/redeem", { method: "POST", body: payload, authenticated: false });
  identity.deviceId = result.device_id;
  identity.userId = result.user?.id;
  await identityDbRequest("readwrite", store => store.put(identity));
  bearerToken = result.access_token;
  currentUser = result.user;
  currentGateway = gatewayUrl;
  await startPresenceHeartbeat();
  return { ...result, gatewayUrl, identityValidated: true, presence: presenceInfo() };
}
export async function loginGateway({ gatewayUrl }) {
  const base = validateGatewayUrl(gatewayUrl, { allowLocalHttp: ["localhost", "127.0.0.1", "::1"].includes(location.hostname.replace(/^\[|\]$/g, "")) }).origin;
  const identity = await loadDeviceIdentity(base);
  if (!identity?.privateKey || !identity?.deviceId || !identity?.publicKeyPem || !identity?.gatewayFingerprint) throw new Error("Este dispositivo ainda não foi registado neste Gateway. A configuração inicial deve ser feita no primeiro dispositivo.");
  const identityTimestamp = Math.floor(Date.now() / 1000), identityNonce = nonce();
  const challenge = await gatewayRequest(base, `/api/v1/gateway/identity?timestamp=${identityTimestamp}&nonce=${identityNonce}`);
  await verifyGatewayIdentityChallenge({ fingerprint: identity.gatewayFingerprint }, challenge);
  const timestamp = Math.floor(Date.now() / 1000), requestNonce = nonce();
  const canonical = new TextEncoder().encode(identity.userId
    ? `DEVICE-LOGIN\n${identity.userId}\n${identity.deviceId}\n${timestamp}\n${requestNonce}`
    : `DEVICE-LOGIN\n${identity.deviceId}\n${timestamp}\n${requestNonce}`);
  const signatureBytes = new Uint8Array(await crypto.subtle.sign({ name: "Ed25519" }, identity.privateKey, canonical));
  const signature = Array.from(signatureBytes, b => b.toString(16).padStart(2, "0")).join("");
  const result = await gatewayRequest(base, "/api/v1/auth/device-login", { method: "POST", body: { ...(identity.userId ? { user_id: identity.userId } : {}), device_id: identity.deviceId, timestamp, nonce: requestNonce, signature } });
  bearerToken = result.access_token;
  currentUser = result.user;
  currentGateway = base;
  await startPresenceHeartbeat();
  return { ...result, gatewayUrl: base, presence: presenceInfo() };
}
export async function loginGatewayWithPassword({ gatewayUrl, username, password }) {
  const base = validateGatewayUrl(gatewayUrl).origin;
  const normalizedUsername = String(username || "").trim();
  if (!normalizedUsername || !password) throw new Error("Introduz o utilizador e a palavra-passe do Gateway.");
  const timestamp = Math.floor(Date.now() / 1000), challengeNonce = nonce();
  const challenge = await gatewayRequest(base, `/api/v1/gateway/identity?timestamp=${timestamp}&nonce=${challengeNonce}`);
  let identity = await loadDeviceIdentity(base);
  if (identity && identity.gatewayFingerprint !== challenge.fingerprint_sha256) {
    throw new Error("A identidade Ed25519 do Gateway mudou. A ligação foi interrompida para proteger a conta.");
  }
  if (identity?.privateKey && identity?.deviceId && identity?.publicKeyPem) {
    const loginTimestamp = Math.floor(Date.now() / 1000), loginNonce = nonce();
    const payload = await signGatewayLogin({ privateKey: identity.privateKey, username: normalizedUsername,
      deviceId: identity.deviceId, timestamp: loginTimestamp, nonce: loginNonce });
    payload.password = password;
    const result = await gatewayRequest(base, "/api/v1/auth/login", { method: "POST", body: payload });
    bearerToken = result.access_token; currentUser = result.user; currentGateway = base;
    await startPresenceHeartbeat();
    return { ...result, gatewayUrl: base, presence: presenceInfo() };
  }
  if (!identity) identity = await createDeviceIdentity(base, challenge.fingerprint_sha256);
  const digestHex = async bytes => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), b => b.toString(16).padStart(2, "0")).join("");
  const publicDer = Uint8Array.from(atob(identity.publicKeyPem.replace(/-----BEGIN PUBLIC KEY-----|-----END PUBLIC KEY-----|\s/g, "")), c => c.charCodeAt(0));
  const passwordHash = await digestHex(new TextEncoder().encode(password));
  const publicHash = await digestHex(publicDer);
  const loginTime = Math.floor(Date.now() / 1000), loginNonce = nonce();
  const canonical = `PASSWORD-DEVICE-LOGIN\n${normalizedUsername}\n${loginTime}\n${loginNonce}\n${passwordHash}\n${publicHash}`;
  const signatureBytes = new Uint8Array(await crypto.subtle.sign({ name: "Ed25519" }, identity.privateKey, new TextEncoder().encode(canonical)));
  const signature = Array.from(signatureBytes, b => b.toString(16).padStart(2, "0")).join("");
  const result = await gatewayRequest(base, "/api/v1/auth/password-device-login", { method: "POST", body: {
    username: normalizedUsername, password, public_key_pem: identity.publicKeyPem,
    timestamp: loginTime, nonce: loginNonce, signature
  } });
  identity.deviceId = result.device_id; identity.userId = result.user.id;
  await identityDbRequest("readwrite", store => store.put(identity));
  bearerToken = result.access_token; currentUser = result.user; currentGateway = base;
  await startPresenceHeartbeat();
  return { ...result, gatewayUrl: base, presence: presenceInfo() };
}
export function sessionInfo() { return currentUser ? { user: { ...currentUser }, gatewayUrl: currentGateway, authenticated: Boolean(bearerToken) } : { authenticated: false }; }
export async function gatewayApi(path, options = {}) {
  if (!currentGateway) throw new Error("Não existe Gateway autenticado nesta sessão.");
  return gatewayRequest(currentGateway, path, { ...options, authenticated: true });
}
export async function readGatewayUpdateSource() {
  return gatewayApi("/api/v1/system/update/source");
}
export async function readGatewayTailscale() {
  return gatewayApi("/api/v1/system/tailscale");
}
export async function readGatewayConsole() {
  return gatewayApi("/api/v1/system/console");
}
export async function readGatewayIntelligenceProvider() {
  const timeoutMs = 45000;
  const diagnosticId = crypto.randomUUID();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await gatewayApi("/api/v1/intelligence/provider", { signal: controller.signal, diagnosticId });
  } catch (error) {
    error.operation = "status";
    error.timeoutMs = timeoutMs;
    error.requestId = diagnosticId;
    throw error;
  } finally { clearTimeout(timer); }
}
export async function readGatewayIntelligenceRequestDiagnostic(requestId) {
  if (typeof requestId !== "string" || !/^[0-9a-f-]{36}$/i.test(requestId)) return null;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3000);
  try {
    return await gatewayApi(`/api/v1/intelligence/provider/diagnostics/${encodeURIComponent(requestId)}`,
      { signal: controller.signal });
  } finally { clearTimeout(timer); }
}
async function intelligenceRequestTraceDiagnosis(requestId, diagnosticFetch = readGatewayIntelligenceRequestDiagnostic) {
  if (!requestId) return null;
  if (typeof requestId !== "string" || !/^[0-9a-f-]{36}$/i.test(requestId)) {
    return "O pedido não tem um Diagnostic ID válido; não é possível correlacionar os registos.";
  }
  const nginxEvidence = "Registo Nginx: /var/log/nginx/solarminer-intelligence-access.log; o formato regista $arg_diagnostic_id, pelo que OPTIONS e POST são correlacionáveis pelo parâmetro diagnostic_id da URL (o cabeçalho personalizado só segue no POST).";
  const safeFailureLabel = error => {
    const status = Number.isInteger(error?.status) ? `HTTP ${error.status}` : null;
    const name = typeof error?.name === "string" && /^[A-Za-z][A-Za-z0-9]{0,63}$/.test(error.name)
      ? error.name : "Error";
    const code = typeof error?.code === "string" && /^[A-Za-z0-9_-]{1,48}$/.test(error.code)
      ? error.code : null;
    const message = typeof error?.message === "string"
      ? error.message.replace(/[\r\n\t]+/g, " ").replace(/https?:\/\/\S+/gi, "[URL]")
        .replace(/Bearer\s+\S+/gi, "Bearer [redacted]").slice(0, 120)
      : "";
    return status || `${name}${message ? `: ${message}` : ""}${code ? ` (${code})` : ""}`;
  };
  try {
    const trace = await diagnosticFetch(requestId);
    const agentTrace = trace?.agent_trace;
    const agentState = agentTrace?.state === "running" ? "in_progress" : agentTrace?.state;
    const credentialStatus = agentTrace?.credential_status === "accepted"
      ? "Credencial Gateway → OpenClaude: aceite; coincide com a configuração do agente."
      : agentTrace?.credential_status === "rejected"
        ? "Credencial Gateway → OpenClaude: rejeitada; pode estar dessincronizada ou ausente no agente."
        : "Credencial Gateway → OpenClaude: não confirmada.";
    const providerEndpoint = ["/api/chat", "/v1/chat/completions"].includes(agentTrace?.provider_endpoint)
      ? agentTrace.provider_endpoint : null;
    const sdkEventSummary = agentTrace?.sdk_event_types && typeof agentTrace.sdk_event_types === "object"
      ? Object.entries(agentTrace.sdk_event_types).filter(([name, count]) => /^[a-z_]{1,32}$/.test(name) && Number.isInteger(count) && count > 0)
        .map(([name, count]) => `${name}:${count}`).slice(0, 7).join(", ") : "";
    const eventTrail = Array.isArray(agentTrace?.events)
      ? agentTrace.events.slice(-12).map(item => item?.event).filter(name => typeof name === "string" && /^[a-z0-9_]{1,48}$/.test(name)).join(" → ") : "";
    const gatewayTrail = Array.isArray(trace?.steps)
      ? trace.steps.slice(-8).map(item => item?.stage).filter(name => typeof name === "string" && /^[a-z0-9_]{1,48}$/.test(name)).join(" → ") : "";
    const providerStream = Number.isFinite(agentTrace?.provider_stream_bytes)
      ? `; stream recebido ${agentTrace.provider_stream_bytes} bytes em ${Number(agentTrace.provider_stream_chunks) || 0} blocos${Number.isFinite(agentTrace.provider_first_byte_ms) ? `, primeiro bloco em ${agentTrace.provider_first_byte_ms} ms` : ""}${Number.isFinite(agentTrace.provider_reasoning_chars) ? `, reasoning ${agentTrace.provider_reasoning_chars} caracteres` : ""}${Number.isFinite(agentTrace.provider_content_chars) ? `, conteúdo ${agentTrace.provider_content_chars} caracteres` : ""}${agentTrace.provider_finish_reason ? `, motivo de fim ${agentTrace.provider_finish_reason}` : ""}${typeof agentTrace.provider_done === "boolean" ? `, fim do fornecedor ${agentTrace.provider_done ? "confirmado" : "não confirmado"}` : ""}` : "";
    const agentSummary = agentTrace && typeof agentTrace === "object"
      ? ` ${credentialStatus} OpenClaude: ${String(agentState || "estado desconhecido")}${agentTrace.stage ? ` na etapa “${String(agentTrace.stage).replace(/_/g, " ")}”` : ""}` +
        `${Number.isInteger(agentTrace.timeout_ms) ? `; limite do agente ${Math.round(agentTrace.timeout_ms / 1000)} s` : ""}` +
        `${agentTrace.error_type ? ` (${String(agentTrace.error_type)})` : ""}` +
        `${typeof agentTrace.error_message === "string" && agentTrace.error_message ? `; detalhe: ${agentTrace.error_message.replace(/[\r\n\t]+/g, " ").replace(/Bearer\s+\S+/gi, "Bearer [redacted]").slice(0, 240)}` : ""}` +
        `${Number.isInteger(agentTrace.provider_http_status) ? `; resposta HTTP do fornecedor ${agentTrace.provider_http_status}` : ""}` +
        `${providerEndpoint ? `; endpoint do fornecedor ${providerEndpoint}${Number.isInteger(agentTrace.provider_request_ms) ? ` (${agentTrace.provider_request_ms} ms até aos cabeçalhos)` : ""}` : "; endpoint do fornecedor ainda não observado"}` +
        `${Number.isInteger(agentTrace.provider_http_status) ? `; tipo de resposta ${agentTrace.provider_content_type || "desconhecido"}` : ""}${providerStream}` +
        `${Number.isFinite(agentTrace.mcp_tool_calls) ? `; chamadas MCP iniciadas ${agentTrace.mcp_tool_calls}, resultados ${Number(agentTrace.mcp_tool_results) || 0}, falhas ${Number(agentTrace.mcp_tool_failures) || 0}` : ""}` +
        `${Number.isFinite(agentTrace.sdk_messages) ? `; SDK: ${agentTrace.sdk_messages} eventos, ${Number(agentTrace.sdk_assistant_text_blocks) || 0} blocos de texto do assistente (${Number(agentTrace.sdk_assistant_text_chars) || 0} caracteres), ${Number(agentTrace.sdk_non_assistant_text_blocks) || 0} blocos de texto de outros eventos` : ""}` +
        `${sdkEventSummary ? `; tipos de evento: ${sdkEventSummary}` : ""}${eventTrail ? `; sequência: ${eventTrail}` : ""}.`
      : ` ${credentialStatus} OpenClaude: sem registo correlacionado.`;
    const withAgent = message => `${message}${gatewayTrail ? ` Percurso Gateway: ${gatewayTrail.replace(/_/g, " ")}.` : ""}${agentSummary} ${nginxEvidence}`;
    if (trace?.state === "running") trace.state = "in_progress";
    if (trace?.state === "in_progress") {
      const stage = String(trace.stage || "etapa desconhecida").replace(/_/g, " ");
      return withAgent(`O Gateway recebeu o pedido, mas ainda está a processá-lo na etapa “${stage}” há ${Math.max(1, Math.ceil((trace.stage_elapsed_ms || 0) / 1000))} s. O estado dos componentes ainda não foi confirmado. Referência de diagnóstico: ${requestId}.`);
    }
    if (trace?.state === "failed") {
      const stage = String(trace.stage || "etapa desconhecida").replace(/_/g, " ");
      const reason = typeof trace.error_reason === "string" ? trace.error_reason.replace(/_/g, " ") : "";
      return withAgent(`O Gateway recebeu o pedido e registou uma falha na etapa “${stage}”${trace.error_type ? ` (${trace.error_type})` : ""}${reason ? `, motivo: ${reason}` : ""}. O estado dos componentes pode estar incompleto. Referência de diagnóstico: ${requestId}.`);
    }
    if (trace?.state === "completed" || trace?.state === "degraded") {
      const stage = String(trace.stage || "etapa desconhecida").replace(/_/g, " ");
      return withAgent(`O Gateway concluiu o pedido${trace.http_status ? ` com HTTP ${trace.http_status}` : ""}, na etapa “${stage}”, mas a resposta não chegou à PWA. Isto indica uma falha depois do processamento da rota. Referência de diagnóstico: ${requestId}.`);
    }
    if (trace?.state === "not_seen") {
      return withAgent(`O Gateway não registou este pedido. Se o ficheiro de acesso existir e não tiver linha com este ID, a falha foi antes do Nginx; OPTIONS sem POST aponta para preflight/CORS. Referência de diagnóstico: ${requestId}.`);
    }
    if (trace?.state === "rejected") {
      const status = Number.isInteger(trace.http_status) ? `HTTP ${trace.http_status}` : "sem código HTTP registado";
      const stage = String(trace.stage || "etapa desconhecida").replace(/_/g, " ");
      return withAgent(`O Gateway registou que recusou o pedido na etapa “${stage}” (${status}). Referência de diagnóstico: ${requestId}.`);
    }
    const state = typeof trace?.state === "string" ? trace.state : "resposta vazia";
    return withAgent(`O pedido tem Diagnostic ID, mas o Gateway devolveu um estado de diagnóstico não reconhecido (“${state}”). Referência de diagnóstico: ${requestId}.`);
  } catch (error) {
    return `Não foi possível consultar o registo do pedido (${safeFailureLabel(error)}). A falha original da pergunta continua por determinar. Referência de diagnóstico: ${requestId}. ${nginxEvidence}`;
  }
}
function appendIntelligenceRequestFailure(message, error) {
  const name = typeof error?.name === "string" && /^[A-Za-z][A-Za-z0-9]{0,63}$/.test(error.name)
    ? error.name : "Error";
  const code = typeof error?.code === "string" && /^[A-Za-z0-9_-]{1,48}$/.test(error.code)
    ? error.code : null;
  const status = Number.isInteger(error?.status) ? `HTTP ${error.status}` : null;
  const detail = typeof error?.detail === "string" && /^[a-zA-Z0-9_-]{1,100}$/.test(error.detail)
    ? ` (${error.detail})` : "";
  const errorMessage = typeof error?.message === "string"
    ? error.message.replace(/[\r\n\t]+/g, " ").replace(/https?:\/\/\S+/gi, "[URL]")
      .replace(/Bearer\s+\S+/gi, "Bearer [redacted]").slice(0, 120)
    : "";
  const original = status ? `${status}${detail}` : `${name}${errorMessage ? `: ${errorMessage}` : ""}${code ? ` (${code})` : ""}`;
  const clientStage = error?.clientStage === "pwa_fetch_no_response_headers"
    ? " A PWA iniciou o fetch, mas o browser não recebeu cabeçalhos HTTP; só este dado não confirma se o POST chegou ao Gateway." : "";
  return `${message} Falha original da pergunta: ${original}.${clientStage}`;
}
export async function diagnoseGatewayIntelligenceFailure(error, { gatewayUrl = currentGateway, fetchImpl = globalThis.fetch,
  diagnosticFetch = readGatewayIntelligenceRequestDiagnostic, timeoutMs = 3000 } = {}) {
  if (error?.code === "timeout" || error?.name === "AbortError") {
    const traceDiagnosis = ["status", "analysis"].includes(error.operation)
      ? await intelligenceRequestTraceDiagnosis(error.requestId, diagnosticFetch) : null;
    if (traceDiagnosis) return appendIntelligenceRequestFailure(traceDiagnosis, error);
    const seconds = Math.max(1, Math.ceil((Number(error.timeoutMs) || 15000) / 1000));
    return error.operation === "analysis"
      ? `Tempo limite: a análise excedeu ${seconds} segundos sem resposta. Verifica o estado do agente local e tenta novamente quando estiver disponível.`
      : `Tempo limite: a consulta do estado do Intelligence excedeu ${seconds} segundos. A API do Gateway não concluiu a leitura; isto não prova que os componentes estejam ausentes.`;
  }
  if (error?.requestId) {
    const traceDiagnosis = await intelligenceRequestTraceDiagnosis(error.requestId, diagnosticFetch);
    if (traceDiagnosis) return appendIntelligenceRequestFailure(traceDiagnosis, error);
  }
  if (error?.status === 401) return "A API do Gateway respondeu, mas a sessão Owner expirou ou foi rejeitada. Inicia sessão novamente.";
  if (error?.status === 403) return "A API do Gateway respondeu, mas esta sessão não tem permissão Owner para consultar o Intelligence.";
  if (error?.status === 404) return "O Gateway respondeu, mas não reconhece este endpoint. A PWA e a versão do Gateway podem estar dessincronizadas.";
  if (error?.status === 429) {
    if (error.detail === "intelligence_agent_busy") return "O agente local está ocupado com outra análise. Aguarda a análise atual terminar e tenta novamente.";
    if (error.detail === "intelligence_hourly_limit_reached") return "Foi atingido o limite de 30 perguntas por utilizador nesta hora. Tenta novamente quando a janela horária renovar.";
    return "O Gateway limitou temporariamente este pedido. Aguarda antes de tentar novamente.";
  }
  if (error?.status >= 500) {
    if (error.detail === "intelligence_bootstrap_unavailable") return "A API do Gateway respondeu, mas não conseguiu iniciar o broker de instalação do Intelligence.";
    if (error.detail === "intelligence_agent_unavailable") return "A API do Gateway respondeu, mas não conseguiu contactar o serviço local OpenClaude. O estado do Ollama pode ser consultado separadamente.";
    if (error.detail === "ollama_runtime_unavailable") return "O Gateway contactou o agente, mas o serviço local Ollama não respondeu. Isto não prova que o Ollama esteja desinstalado.";
    if (error.detail === "ollama_model_not_installed") return "O Ollama respondeu, mas o modelo local pedido não está instalado. Usa Instalar/atualizar componentes do Intelligence para o obter.";
    if (error.detail === "intelligence_credentials_not_configured") return "O agente respondeu, mas falta configurar a credencial do fornecedor selecionado.";
    if (error.detail === "intelligence_analysis_timeout") return "A análise local excedeu o limite de cinco minutos. O Ollama pode continuar ativo; tenta novamente com uma pergunta mais curta ou consulta os registos do agente.";
    if (error.detail === "intelligence_analysis_failed") return "O agente local respondeu, mas não conseguiu concluir a análise. A referência de diagnóstico identifica a etapa e o tipo de erro.";
    if (error.detail === "intelligence_permission_denied") return "O OpenClaude ou uma ferramenta local recebeu uma recusa de permissões. A referência de diagnóstico identifica a etapa e o tipo de erro, sem expor caminhos ou credenciais.";
    if (error.detail === "intelligence_provider_configuration_failed") return "O serviço de configuração do fornecedor não respondeu ao Gateway.";
    return `A API do Gateway respondeu com erro interno HTTP ${error.status}; isto não confirma que os modelos estejam ausentes.`;
  }
  if (!gatewayUrl) return "Não há um Gateway associado à sessão para verificar. O estado dos componentes é desconhecido.";
  const probe = async path => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetchImpl(new URL(path, gatewayUrl), {
        method: "GET", headers: { Accept: "application/json" }, credentials: "omit",
        cache: "no-store", redirect: "error", signal: controller.signal,
      });
      return { responded: true, ok: response.ok, status: response.status };
    } catch (probeError) {
      return { responded: false, ok: false, error: probeError?.name === "AbortError" ? "timeout" : "transport" };
    } finally { clearTimeout(timer); }
  };
  const [health, info] = await Promise.all([probe("/api/v1/health"), probe("/api/v1/info")]);
  if (!health.responded && !info.responded) {
    const timedOut = health.error === "timeout" || info.error === "timeout";
    return timedOut
      ? "A ligação HTTPS ao Gateway excedeu o tempo limite. A PWA não consegue confirmar se Ollama, modelo ou OpenClaude estão instalados."
      : "O browser não conseguiu estabelecer HTTPS com o Gateway. A causa pode ser rede/Tailscale, DNS ou certificado; o estado dos componentes é desconhecido.";
  }
  if (!health.responded || !info.responded) return "O Gateway responde, mas um endpoint público de saúde falhou. A API pode estar a iniciar ou com uma configuração incompleta.";
  if ([401, 403].includes(health.status) || [401, 403].includes(info.status)) return "O HTTPS e o servidor respondem, mas até um endpoint público está a exigir autenticação. Há uma configuração de acesso/API a verificar; o estado dos componentes continua desconhecido.";
  if (!health.ok || !info.ok) return "O HTTPS e a API respondem, mas um endpoint público foi recusado ou não existe. Há incompatibilidade/configuração do Gateway a verificar.";
  return error?.code === "transport_error"
    ? "O Gateway e o HTTPS respondem, mas o pedido autenticado ao Intelligence falhou antes de receber uma resposta HTTP. Pode ser uma falha transitória ou específica dessa rota; o browser não consegue apurar mais e os componentes continuam com estado desconhecido."
    : "O Gateway e o HTTPS respondem, mas a consulta autenticada do Intelligence falhou. Verifica a rota, sessão ou autorização; os componentes continuam com estado desconhecido.";
}
export async function startGatewayIntelligenceBootstrap() {
  return gatewayApi("/api/v1/intelligence/bootstrap", { method: "POST", body: {} });
}
export async function saveGatewayIntelligenceProvider(apiKey, model) {
  if (typeof apiKey !== "string" || typeof model !== "string") throw new Error("Configuração OpenAI inválida.");
  return gatewayApi("/api/v1/intelligence/provider", { method: "PUT", body: { api_key: apiKey, model } });
}
export async function revokeGatewayIntelligenceProvider() {
  return gatewayApi("/api/v1/intelligence/provider", { method: "DELETE" });
}
export async function askGatewayIntelligence(prompt, provider = "ollama") {
  if (typeof prompt !== "string" || !["ollama", "openai"].includes(provider)) throw new Error("Pergunta ou fornecedor inválido.");
  const timeoutMs = 320000;
  const diagnosticId = crypto.randomUUID();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const query = new URLSearchParams({ diagnostic_id: diagnosticId });
    return await gatewayApi(`/api/v1/intelligence/ask?${query}`, { method: "POST", body: { prompt, provider }, signal: controller.signal, diagnosticId });
  } catch (error) {
    error.operation = "analysis";
    error.timeoutMs = timeoutMs;
    error.requestId = diagnosticId;
    throw error;
  } finally { clearTimeout(timer); }
}
export async function readGatewayIntelligenceReviews(limit = 10) {
  const bounded = Math.max(1, Math.min(30, Number.isInteger(limit) ? limit : 10));
  return gatewayApi(`/api/v1/intelligence/analyses?limit=${bounded}`);
}
export async function readGatewayIntelligenceAnalysisSettings() {
  return gatewayApi("/api/v1/intelligence/analysis-settings");
}
export async function readGatewayIntelligenceAnalysisStatus() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try { return await gatewayApi("/api/v1/intelligence/analysis-status", { signal: controller.signal }); }
  catch (error) { error.operation = "intelligence_status"; error.timeoutMs = 5000; throw error; }
  finally { clearTimeout(timer); }
}
export async function saveGatewayIntelligenceAnalysisSettings(analyses) {
  return gatewayApi("/api/v1/intelligence/analysis-settings", { method: "PUT", body: { analyses } });
}
export async function decideGatewayIntelligenceProposal(proposalId, decision, rejectionReason = "") {
  if (!/^[0-9a-f-]{36}$/i.test(proposalId) || !["selected", "rejected"].includes(decision)) {
    throw new Error("Decisão da proposta inválida.");
  }
  return gatewayApi(`/api/v1/intelligence/proposals/${encodeURIComponent(proposalId)}/decision`, {
    method: "PATCH", body: { decision, rejection_reason: rejectionReason },
  });
}
export async function createGatewayIntelligenceUpdateBatch(proposalIds) {
  if (!Array.isArray(proposalIds) || proposalIds.length < 1 || proposalIds.length > 72 ||
      proposalIds.some(id => typeof id !== "string" || !/^[0-9a-f-]{36}$/i.test(id)) ||
      new Set(proposalIds).size !== proposalIds.length) throw new Error("Seleção de propostas inválida.");
  return gatewayApi("/api/v1/intelligence/update-batches", { method: "POST", body: { proposal_ids: proposalIds } });
}
export async function readGatewayIntelligenceUpdateBatch(batchId) {
  if (typeof batchId !== "string" || !/^[0-9a-f-]{36}$/i.test(batchId)) throw new Error("Lote de atualizações inválido.");
  return gatewayApi(`/api/v1/intelligence/update-batches/${encodeURIComponent(batchId)}`);
}
export async function readGatewayDiagnosticsUpload() {
  return gatewayApi("/api/v1/system/diagnostics-upload");
}
export async function sendGatewayDiagnosticsReport() {
  return gatewayApi("/api/v1/system/diagnostics-upload/send", { method: "POST", body: {} });
}
export async function setGatewayWatchdogEnabled(enabled) {
  if (typeof enabled !== "boolean") throw new Error("Estado do Watchdog inválido.");
  return gatewayApi("/api/v1/system/watchdog", { method: "PUT", body: { enabled } });
}
export async function reportGatewayClientDiagnostics(events) {
  if (!Array.isArray(events) || events.length < 1 || events.length > 20) return { events: 0 };
  return gatewayApi("/api/v1/system/client-diagnostics", { method: "POST", body: { events } });
}
export async function saveGatewayDiagnosticsUploadToken(token) {
  return gatewayApi("/api/v1/system/diagnostics-upload", { method: "PUT", body: { token } });
}
export async function disableGatewayDiagnosticsUpload() {
  return gatewayApi("/api/v1/system/diagnostics-upload", { method: "DELETE" });
}
export async function readGatewayTerminalDiagnostics() {
  return gatewayApi("/api/v1/system/terminal/diagnostics");
}
export async function openGatewayTerminalSocket(mode = "user") {
  if (!currentGateway || !bearerToken || currentUser?.role !== "owner") throw new Error("Inicia sessão como Owner para abrir o terminal.");
  if (!["user", "admin"].includes(mode)) throw new Error("Modo de terminal inválido.");
  // The saved Tailscale HTTPS endpoint is an explicit route choice for the
  // terminal too; otherwise an Owner session authenticated on another Gateway
  // origin keeps opening its WebSocket against that old origin.
  let socketBase = currentGateway;
  try {
    const access = await readGatewayTailscale();
    if (access?.https_ready === true && typeof access.endpoint === "string") {
      socketBase = validateGatewayUrl(access.endpoint).origin;
    }
  } catch { /* Keep the authenticated session endpoint if route lookup fails. */ }
  const socketUrl = new URL("/api/v1/system/terminal/ws", socketBase);
  socketUrl.protocol = socketUrl.protocol === "https:" ? "wss:" : "ws:";
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(socketUrl.toString());
    let settled = false;
    const timer = setTimeout(() => fail("O Gateway aceitou a ligação, mas não confirmou a sessão do terminal dentro do tempo esperado.", "timeout"), 10000);
    const cleanup = () => {
      clearTimeout(timer);
      socket.removeEventListener("open", onOpen);
      socket.removeEventListener("message", onMessage);
      socket.removeEventListener("close", onClose);
      socket.removeEventListener("error", onError);
    };
    const fail = (message, code) => {
      if (settled) return;
      settled = true;
      cleanup();
      const error = new Error(message);
      error.code = code;
      reject(error);
      socket.close();
    };
    const onOpen = () => {
      try { socket.send(JSON.stringify({ type: "authenticate", token: bearerToken, mode })); }
      catch { fail("A ligação abriu, mas não foi possível enviar a autenticação ao Gateway.", "send_failed"); }
    };
    const onMessage = event => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message?.type === "ready") {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(socket);
      } else if (message?.type === "error") {
        fail(typeof message.data === "string" ? message.data : "O serviço de terminal recusou a ligação.", "gateway_error");
      }
    };
    const onClose = event => {
      const reasons = {
        4401: ["A sessão Owner expirou ou não foi aceite pelo Gateway. Termina sessão e volta a entrar.", "unauthorized"],
        4403: ["O Gateway recusou o acesso Owner ou a origem da PWA para o terminal.", "forbidden"],
        1011: ["O Gateway aceitou a ligação, mas não conseguiu iniciar o terminal. A verificação de compatibilidade pode indicar a causa.", "gateway_failure"],
      };
      const [text, code] = reasons[event.code] || ["O WebSocket foi fechado antes de o Gateway confirmar o terminal.", `close_${event.code || 0}`];
      fail(text, code);
    };
    const onError = () => fail("O navegador não conseguiu concluir o handshake WebSocket com o Gateway.", "websocket_handshake_failed");
    socket.addEventListener("open", onOpen);
    socket.addEventListener("message", onMessage);
    socket.addEventListener("close", onClose);
    socket.addEventListener("error", onError);
  });
}
export async function configureGatewayTailscale(endpoint) {
  if (endpoint !== null && (typeof endpoint !== "string" || !endpoint.trim())) throw new Error("Indica um endereço Tailscale HTTPS ou deixa o campo vazio para deteção automática.");
  return gatewayApi("/api/v1/system/tailscale", { method: "PUT", body: { endpoint: endpoint === null ? null : endpoint.trim() } });
}
export async function startGatewayTailscale() {
  return gatewayApi("/api/v1/system/tailscale/connect", { method: "POST", body: {} });
}
export async function checkGatewayUpdate(repositoryUrl) {
  if (typeof repositoryUrl !== "string" || !repositoryUrl.trim()) throw new Error("Indica o URL do repositório GitHub.");
  const timeoutMs = 16 * 60 * 1000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try { return await gatewayApi("/api/v1/system/update/check", { method: "POST", body: { repository_url: repositoryUrl.trim() }, signal: controller.signal }); }
  catch (error) { error.operation = "update_check"; error.timeoutMs = timeoutMs; throw error; }
  finally { clearTimeout(timer); }
}
export async function readGatewayUpdateStatus() {
  const timeoutMs = 8000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try { return await gatewayApi("/api/v1/system/update/status", { signal: controller.signal }); }
  finally { clearTimeout(timer); }
}
export async function applyGatewayUpdate(version) {
  if (typeof version !== "string" || !version) throw new Error("Versão de atualização inválida.");
  const timeoutMs = 20000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try { return await gatewayApi("/api/v1/system/update/apply", { method: "POST", body: { version, confirm: true }, signal: controller.signal }); }
  catch (error) {
    error.operation = "update_apply";
    error.timeoutMs = timeoutMs;
    throw error;
  } finally { clearTimeout(timer); }
}
export async function createGatewayInvite({ role, label }) {
  const result = await gatewayApi("/api/v1/invites", { method: "POST", body: { role, label } });
  return result;
}
export async function listGatewayInvites() { return gatewayApi("/api/v1/invites"); }
export async function listGatewayUsers() { return gatewayApi("/api/v1/users"); }
export async function updateGatewayUserRole(userId, role, currentPassword) {
  if (!/^[0-9a-f-]{36}$/i.test(userId)) throw new Error("Identificador de utilizador inválido.");
  if (!['owner', 'admin', 'operator', 'viewer'].includes(role)) throw new Error("Papel inválido.");
  if (typeof currentPassword !== "string" || !currentPassword) throw new Error("Introduz a palavra-passe atual do Owner.");
  return gatewayApi(`/api/v1/users/${encodeURIComponent(userId)}/role`, { method: "PATCH", body: { role, current_password: currentPassword } });
}
export async function updateGatewayUserStatus(userId, status, currentPassword) {
  if (!/^[0-9a-f-]{36}$/i.test(userId)) throw new Error("Identificador de utilizador inválido.");
  if (!['active', 'revoked'].includes(status)) throw new Error("Estado inválido.");
  if (typeof currentPassword !== "string" || !currentPassword) throw new Error("Introduz a palavra-passe atual do Owner.");
  return gatewayApi(`/api/v1/users/${encodeURIComponent(userId)}/status`, { method: "PATCH", body: { status, current_password: currentPassword } });
}
export async function readGatewayEnergy(historyHours = 24, historyUntil = null, { signal } = {}) {
  const params = new URLSearchParams({ history_hours: String(historyHours) });
  if (historyUntil) params.set("history_until", historyUntil);
  const isOwner = sessionInfo().user?.role === "owner";
  const [status, categories, equipment, engine, siteProfile, configuration] = await Promise.all([
    gatewayApi("/api/v1/status",{signal}), gatewayApi("/api/v1/energy/categories",{signal}), gatewayApi("/api/v1/energy/equipment",{signal}),
    gatewayApi(`/api/v1/energy/engine?${params.toString()}`,{signal}), gatewayApi("/api/v1/site/profile",{signal}),
    isOwner ? gatewayApi("/api/v1/energy/engine/config",{signal}) : Promise.resolve(null)
  ]);
  const liveReadings = engine?.latest_readings || {};
  const liveEquipment = (equipment.equipment || []).map(item => {
    const isDeyeInverter = item.id?.startsWith("deye-inverter-");
    const isDeyeBattery = item.id?.startsWith("deye-battery-");
    if (!isDeyeInverter && !isDeyeBattery) return item;
    const fields = new Set(Object.entries(liveReadings)
      .filter(([, reading]) => reading && ((isDeyeInverter && !reading.field.startsWith("battery_")) || (isDeyeBattery && reading.field.startsWith("battery_"))))
      .map(([field]) => field));
    if (!fields.size) return item;
    const historical = (item.readings || []).filter(reading => !fields.has(reading.field));
    const current = [...fields].map(field => ({ ...liveReadings[field], id: `live-${field}` }));
    return { ...item, readings: [...historical, ...current], last_communication_at: engine.updated_at || item.last_communication_at };
  });
  if (isOwner && configuration) engine.configuration = configuration;
  return { status, categories: categories.categories || [], equipment: liveEquipment, engine, siteProfile, fetchedAt: new Date().toISOString() };
}
export async function readGatewaySiteProfile() {
  return gatewayApi("/api/v1/site/profile");
}
export async function saveGatewaySiteProfile(profile) {
  if (!profile || typeof profile !== "object") throw new Error("Perfil da propriedade inválido.");
  return gatewayApi("/api/v1/site/profile", { method: "PUT", body: profile });
}
export async function saveGatewaySitePhoto({ kind, floorId, roomId = "", photoDataUrl }) {
  if (!new Set(["house", "floor", "plan", "room"]).has(kind) || (kind !== "house" && !floorId) || (photoDataUrl !== null && typeof photoDataUrl !== "string")) throw new Error("Fotografia inválida.");
  return gatewayApi("/api/v1/site/profile/photo", { method: "PUT", body: { kind, floor_id: floorId, room_id: roomId, photo_data_url: photoDataUrl } });
}
export async function saveGatewayEnergyEngineConfig(config) {
  if (!config || typeof config !== "object") throw new Error("Configuração energética inválida.");
  return gatewayApi("/api/v1/energy/engine/config", { method: "PUT", body: config });
}
export async function readGatewayEnergyEngineConfig() {
  return gatewayApi("/api/v1/energy/engine/config");
}
export async function readGatewayUserAutomations() {
  return gatewayApi("/api/v1/automations");
}
export async function createGatewayUserAutomation(rule) {
  if (!rule || typeof rule !== "object") throw new Error("Automatismo inválido.");
  return gatewayApi("/api/v1/automations", { method: "POST", body: rule });
}
export async function updateGatewayUserAutomation(id, rule) {
  if (typeof id !== "string" || !/^[0-9a-f-]{36}$/i.test(id) || !rule || typeof rule !== "object") throw new Error("Automatismo inválido.");
  return gatewayApi(`/api/v1/automations/${encodeURIComponent(id)}`, { method: "PUT", body: rule });
}
export async function deleteGatewayUserAutomation(id) {
  if (typeof id !== "string" || !/^[0-9a-f-]{36}$/i.test(id)) throw new Error("Automatismo inválido.");
  return gatewayApi(`/api/v1/automations/${encodeURIComponent(id)}`, { method: "DELETE" });
}
export async function runGatewayUserAutomation(id) {
  if (typeof id !== "string" || !/^[0-9a-f-]{36}$/i.test(id)) throw new Error("Automatismo inválido.");
  return gatewayApi(`/api/v1/automations/${encodeURIComponent(id)}/run`, { method: "POST", body: {} });
}
export async function dryRunGatewayUserAutomation(rule) {
  if (!rule || typeof rule !== "object") throw new Error("Automatismo inválido.");
  return gatewayApi("/api/v1/automations/dry-run", { method: "POST", body: rule });
}
export async function readGatewayHardwareIntegrationConfig({ signal } = {}) {
  return gatewayApi("/api/v1/integrations/hardware", { signal });
}
export async function saveGatewayHardwareIntegrationConfig(config, { signal } = {}) {
  if (!config || typeof config !== "object") throw new Error("Configuração de equipamentos inválida.");
  return gatewayApi("/api/v1/integrations/hardware", { method: "PUT", body: config, signal });
}
export async function readGatewayDeyeCloudStations() {
  return gatewayApi("/api/v1/integrations/deye-cloud/stations", { method: "POST", body: {} });
}
export async function importGatewayDeyeCloudHistory(stationId, onProgress = () => {}) {
  if (!/^\d{1,32}$/.test(String(stationId ?? ""))) throw new Error("Seleciona uma estação Deye válida.");
  const job = await gatewayApi("/api/v1/integrations/deye-cloud/history/import", { method: "POST", body: { station_id: String(stationId) } });
  if (!job?.job_id) throw new Error("O Gateway não iniciou a importação do histórico.");
  const startedAt = Date.now();
  let current = job;
  while (Date.now() - startedAt < 15 * 60 * 1000) {
    onProgress(current);
    if (current.status === "completed") return current.result;
    if (current.status === "failed") {
      const error = new Error(current.error?.message || "deye_cloud_history_import_failed");
      error.status = current.error?.status;
      throw error;
    }
    await new Promise(resolve => setTimeout(resolve, 1200));
    current = await gatewayApi(`/api/v1/integrations/deye-cloud/history/import/${encodeURIComponent(job.job_id)}`);
  }
  const error = new Error("O Gateway continua a processar a importação, mas a PWA deixou de aguardar. Verifica o histórico antes de repetir.");
  error.status = 504;
  throw error;
}
export async function syncGatewayTuyaDevices({ signal } = {}) {
  return gatewayApi("/api/v1/integrations/tuya/sync", { method: "POST", body: {}, signal });
}
export async function syncGatewayTuyaSubdevices(gatewayId, { signal } = {}) {
  if (typeof gatewayId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(gatewayId)) throw new Error("Painel Tuya inválido.");
  return gatewayApi(`/api/v1/integrations/tuya/devices/${encodeURIComponent(gatewayId)}/sub-devices/sync`, { method: "POST", body: {}, signal });
}
export async function previewGatewayTuyaProductImport(source, { signal } = {}) {
  if (!source || typeof source !== "object" || (source.url && typeof source.url !== "string") || (source.content && typeof source.content !== "string") || (source.content_base64 && typeof source.content_base64 !== "string")) throw new Error("Origem do catálogo inválida.");
  return gatewayApi("/api/v1/integrations/tuya/product-catalog/preview", { method: "POST", body: source, signal });
}
export async function applyGatewayTuyaProductImport(profiles, excludedProductIds = [], { signal } = {}) {
  if (!profiles || typeof profiles !== "object" || !Array.isArray(excludedProductIds)) throw new Error("Revisão do catálogo inválida.");
  return gatewayApi("/api/v1/integrations/tuya/product-catalog/apply", { method: "POST", body: { profiles, excluded_product_ids: excludedProductIds }, signal });
}
export async function readGatewayHardwareIntegrations() {
  return gatewayApi("/api/v1/integrations/hardware/read", { method: "POST", body: {} });
}
export async function readGatewayHardwareProvider(provider, deviceId) {
  if (!["deye", "antminer", "tuya"].includes(provider)) throw new Error("Equipamento inválido.");
  const body = deviceId ? { device_id: deviceId } : {};
  return gatewayApi(`/api/v1/integrations/hardware/${provider}/read`, { method: "POST", body });
}
export async function controlGatewayAntminer(action, watt) {
  if (!["set_power_target", "pause", "stop", "start"].includes(action)) throw new Error("Ação Antminer inválida.");
  const body = { action };
  if (action === "set_power_target") {
    if (!Number.isInteger(watt) || watt < 1 || watt > 100000) throw new Error("O alvo tem de estar entre 1 e 100000 W.");
    body.watt = watt;
  }
  return gatewayApi("/api/v1/integrations/antminer/control", { method: "POST", body });
}
export async function testGatewayAntminerControl() {
  return gatewayApi("/api/v1/integrations/antminer/test-control", { method: "POST", body: {} });
}
export async function readGatewayAntminerManagement(operation) {
  if (typeof operation !== "string" || !/^[a-z_]{1,64}$/.test(operation)) throw new Error("Consulta da Mineradora inválida.");
  return gatewayApi("/api/v1/integrations/antminer/management", { method: "POST", body: { operation } });
}
export async function writeGatewayAntminerManagement(operation, payload = undefined, resourceId = undefined) {
  if (typeof operation !== "string" || !/^[a-z_]{1,64}$/.test(operation)) throw new Error("Operação da Mineradora inválida.");
  if (resourceId !== undefined && (typeof resourceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(resourceId))) throw new Error("Identificador da configuração inválido.");
  return gatewayApi("/api/v1/integrations/antminer/management", { method: "POST", body: { operation, ...(payload !== undefined ? { payload } : {}), ...(resourceId ? { resource_id: resourceId } : {}) } });
}
export async function controlGatewayTuyaSwitch(deviceId, on, code = undefined) {
  if (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId) || typeof on !== "boolean") throw new Error("Comando Tuya inválido.");
  if (code !== undefined && (typeof code !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(code))) throw new Error("Canal Tuya inválido.");
  return gatewayApi("/api/v1/integrations/tuya/switch", { method: "POST", body: { device_id: deviceId, on, ...(code ? { code } : {}) } });
}
export async function controlGatewayTuyaLevel(deviceId, percent) {
  if (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId) || !Number.isInteger(percent) || percent < 0 || percent > 100) throw new Error("Comando Tuya percentual inválido.");
  return gatewayApi("/api/v1/integrations/tuya/level", { method: "POST", body: { device_id: deviceId, percent } });
}
export async function controlGatewayTuyaSetting(deviceId, code, value) {
  if (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId) || typeof code !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(code) || !["boolean", "number", "string"].includes(typeof value) || (typeof value === "number" && !Number.isInteger(value))) throw new Error("Definição Tuya inválida.");
  return gatewayApi("/api/v1/integrations/tuya/setting", { method: "POST", body: { device_id: deviceId, code, value } });
}
export async function saveGatewayTuyaProductMetadata({ product_id, product_name_pt, device_kind }) {
  if (typeof product_id !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(product_id) ||
      typeof product_name_pt !== "string" || product_name_pt.trim().length > 160 ||
      typeof device_kind !== "string" || !["breaker", "switch", "multi_switch", "dimmer", "blind", "socket", "light", "sensor", "ev_charger", "unknown"].includes(device_kind)) {
    throw new Error("Metadados do produto Tuya inválidos.");
  }
  return gatewayApi("/api/v1/integrations/tuya/product-metadata", { method: "POST", body: {
    product_id, product_name_pt: product_name_pt.trim(), device_kind,
  } });
}
export async function saveGatewayTuyaProductDpsDescription(deviceId, dpsId, description, mapping = {}) {
  if (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId) || !Number.isInteger(dpsId) || dpsId < 1 || dpsId > 65535 || typeof description !== "string" || !description.trim() || description.trim().length > 80) throw new Error("Descrição DPS inválida.");
  const allowedSemantics = new Set(["voltage", "current", "power", "daily_accumulated_energy", "total_energy", "switch", "countdown", "child_lock", "custom_label"]);
  if (!mapping || typeof mapping !== "object" || Array.isArray(mapping) || Object.keys(mapping).some(key => !["semantic_code", "unit", "scale"].includes(key))) throw new Error("Mapa DPS inválido.");
  const body = { device_id: deviceId, dps_id: dpsId, description: description.trim() };
  if (mapping.semantic_code !== undefined) {
    if (typeof mapping.semantic_code !== "string" || !allowedSemantics.has(mapping.semantic_code)) throw new Error("Característica DPS inválida.");
    body.semantic_code = mapping.semantic_code;
  }
  if (mapping.unit !== undefined) {
    if (typeof mapping.unit !== "string" || mapping.unit.length > 16) throw new Error("Unidade DPS inválida.");
    body.unit = mapping.unit;
  }
  if (mapping.scale !== undefined) {
    if (typeof mapping.scale !== "number" || !Number.isFinite(mapping.scale) || mapping.scale < 1 || mapping.scale > 1_000_000_000) throw new Error("Escala DPS inválida.");
    body.scale = mapping.scale;
  }
  return gatewayApi("/api/v1/integrations/tuya/product-dps-description", { method: "POST", body });
}
export async function readGatewayTuyaDeviceEvents(deviceId, limit = 100) {
  if (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId) || !Number.isInteger(limit) || limit < 1 || limit > 500) throw new Error("Dispositivo inválido.");
  return gatewayApi(`/api/v1/integrations/tuya/${encodeURIComponent(deviceId)}/events?limit=${limit}`);
}
export async function runGatewayTuyaLanDiagnostics(rounds = 3, deviceId = undefined) {
  if (!Number.isInteger(rounds) || rounds < 1 || rounds > 5) throw new Error("O diagnóstico aceita entre uma e cinco rondas.");
  if (deviceId !== undefined && (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId))) throw new Error("Dispositivo Tuya inválido.");
  return gatewayApi("/api/v1/integrations/tuya/lan-diagnostics", { method: "POST", body: { rounds, ...(deviceId ? { device_id: deviceId } : {}) } });
}
export async function testGatewayTuyaLanReachability(deviceId) {
  if (typeof deviceId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(deviceId)) throw new Error("Dispositivo Tuya inválido.");
  return gatewayApi("/api/v1/integrations/tuya/lan-reachability", { method: "POST", body: { device_id: deviceId } });
}
export async function discoverGatewayTuyaLanDevices() {
  return gatewayApi("/api/v1/integrations/tuya/lan-discovery", { method: "POST", body: {} });
}
export async function scanGatewayLocalNetwork() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 120000);
  try {
    return await gatewayApi("/api/v1/network/scan", { method: "POST", body: {}, signal: controller.signal });
  } catch (error) {
    // Browsers hide the underlying cause of cross-origin TLS/network failures
    // behind generic errors such as "Load failed". Make it clear that no scan
    // report arrived, instead of presenting that wording as a scanner result.
    if (error instanceof TypeError) {
      const transportError = new Error("A PWA não recebeu resposta do Gateway; a pesquisa não confirmou se chegou a começar. Verifica a ligação segura ao Gateway e tenta novamente.");
      transportError.code = "network_scan_gateway_unreachable";
      throw transportError;
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}
export async function readGatewayDeviceInventory() {
  return gatewayApi("/api/v1/device-inventory");
}
export async function readGatewaySmartProductCatalog() {
  return gatewayApi("/api/v1/smart-products/catalog");
}
export async function saveGatewayTuyaPidDpsMap(productId, rows, { partial = false } = {}) {
  if (typeof productId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(productId) || !Array.isArray(rows)) throw new Error("Mapa DPS do produto inválido.");
  const acceptedFields = ["dps_id", "code", "label_pt", "source", "data_type", "unit", "scale", "details", "semantic_code", "write_supported"];
  const typeAliases = {"booleano":"bool","boolean":"bool","valor numérico":"value","valor numerico":"value","numérico":"value","numerico":"value","enumeração":"enum","enumeracao":"enum","falha":"fault","texto":"string","dados binários":"raw","dados binarios":"raw","desconhecido":"unknown"};
  const cleanRows = rows.map(row => Object.fromEntries(acceptedFields
    .filter(key => Object.prototype.hasOwnProperty.call(row || {}, key))
    .map(key => [key, key === "data_type" && typeof row[key] === "string" ? (typeAliases[row[key].trim().toLowerCase()] || row[key].trim().toLowerCase()) : row[key]])));
  return gatewayApi("/api/v1/integrations/tuya/product-dps-map", { method: "PUT", body: { product_id: productId, rows: cleanRows, ...(partial ? { partial: true } : {}) } });
}
export async function readGatewayDeviceCards() {
  return gatewayApi("/api/v1/device-cards");
}
export async function saveGatewayDeviceCard(cardCode, card) {
  if (typeof cardCode !== "string" || !/^[A-Za-z0-9_-]{2,32}$/.test(cardCode) || !card || typeof card !== "object") throw new Error("Cartão inválido.");
  return gatewayApi(`/api/v1/device-cards/${encodeURIComponent(cardCode)}`, { method: "PUT", body: card });
}
export async function readGatewayShellyProductProfiles() {
  return gatewayApi("/api/v1/smart-products/shelly-profiles");
}
export async function readGatewayShellyDevices() {
  return gatewayApi("/api/v1/integrations/shelly/read", { method: "POST", body: {} });
}
export async function readGatewayShellySettings(deviceId, section) {
  if (typeof deviceId !== "string" || !deviceId.startsWith("shelly:") || !["timer", "weekly_schedule", "night_mode", "actions", "settings", "internet_security", "charts_activity"].includes(section)) throw new Error("Definições Shelly inválidas.");
  return gatewayApi(`/api/v1/integrations/shelly/${encodeURIComponent(deviceId)}/settings?section=${encodeURIComponent(section)}`);
}
export async function saveGatewayShellySettings(deviceId, section, values) {
  if (typeof deviceId !== "string" || !deviceId.startsWith("shelly:") || !["timer", "weekly_schedule", "night_mode", "actions", "settings"].includes(section) || !values || typeof values !== "object" || Array.isArray(values)) throw new Error("Definições Shelly inválidas.");
  return gatewayApi(`/api/v1/integrations/shelly/${encodeURIComponent(deviceId)}/settings`, { method: "POST", body: { section, values } });
}
export async function discoverGatewayShellyDevices() {
  return gatewayApi("/api/v1/integrations/shelly/discover", { method: "POST", body: {} });
}
export async function registerGatewayShellyDevice({ name, host, mac = "", device_type = "smart", username = "", password = "" }) {
  if (typeof name !== "string" || !name.trim() || name.trim().length > 120) throw new Error("Indica um nome até 120 caracteres.");
  if (typeof host !== "string" || !host.trim()) throw new Error("Indica o IP local do equipamento Shelly.");
  if (typeof username !== "string" || username.length > 128 || typeof password !== "string" || password.length > 256) throw new Error("Credenciais Shelly inválidas.");
  if (mac && !/^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$/i.test(mac)) throw new Error("MAC inválido.");
  return gatewayApi("/api/v1/integrations/shelly/register", { method: "POST", body: { name: name.trim(), host: host.trim(), ...(mac ? { mac: mac.toUpperCase() } : {}), device_type, username, password } });
}
export async function renameGatewayShellyDevice(device_id, name, room) {
  if (typeof device_id !== "string" || device_id.length > 140 || typeof name !== "string" || !name.trim() || name.trim().length > 120 || (room !== undefined && (typeof room !== "string" || room.length > 120))) {
    throw new Error("Nome Shelly inválido.");
  }
  return gatewayApi("/api/v1/integrations/shelly/name", { method: "POST", body: { device_id, name: name.trim(), ...(room !== undefined ? { room: room.trim() } : {}) } });
}
export async function registerGatewayShellyBluDevice({ mac, name, device_type = "smart_sensor", bridge_mac }) {
  if (typeof mac !== "string" || !/^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$/i.test(mac)) throw new Error("MAC Bluetooth inválido.");
  if (typeof bridge_mac !== "string" || !/^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$/i.test(bridge_mac)) throw new Error("Ponte Bluetooth inválida.");
  if (typeof name !== "string" || !name.trim() || name.trim().length > 120) throw new Error("Indica um nome até 120 caracteres.");
  if (typeof device_type !== "string") throw new Error("Tipo de equipamento inválido.");
  return gatewayApi("/api/v1/integrations/shelly/blu/register", { method: "POST", body: { mac: mac.toUpperCase(), bridge_mac: bridge_mac.toUpperCase(), name: name.trim(), device_type } });
}
export async function discoverGatewayShellyBluDevices(deviceId) {
  if (typeof deviceId !== "string" || !deviceId.startsWith("shelly:")) throw new Error("Identificador da ponte Shelly inválido.");
  return gatewayApi(`/api/v1/integrations/shelly/${encodeURIComponent(deviceId)}/blu/discover`, { method: "POST", body: {} });
}
export async function controlGatewayShellySwitch(deviceId, channel, on) {
  if (typeof deviceId !== "string" || !deviceId.startsWith("shelly:")) throw new Error("Identificador Shelly inválido.");
  if (!Number.isInteger(channel) || channel < 0 || channel > 31 || typeof on !== "boolean") throw new Error("Comando Shelly inválido.");
  return gatewayApi(`/api/v1/integrations/shelly/${encodeURIComponent(deviceId)}/switch`, { method: "POST", body: { channel, on } });
}
export async function controlGatewayShellyLight(deviceId, component, channel, settings) {
  if (typeof deviceId !== "string" || !deviceId || !["light", "rgb", "rgbw", "cct", "color"].includes(component)) throw new Error("Shelly light component is invalid");
  if (!Number.isInteger(channel) || channel < 0 || channel > 31 || !settings || typeof settings !== "object") throw new Error("Shelly light settings are invalid");
  const body = { component, channel };
  if (typeof settings.on === "boolean") body.on = settings.on;
  if (settings.brightness !== undefined) { if (!Number.isInteger(settings.brightness) || settings.brightness < 0 || settings.brightness > 100) throw new Error("Brightness must be between 0 and 100"); body.brightness = settings.brightness; }
  if (settings.rgb !== undefined) { if (!Array.isArray(settings.rgb) || settings.rgb.length !== 3 || settings.rgb.some(value => !Number.isInteger(value) || value < 0 || value > 255)) throw new Error("RGB values must be between 0 and 255"); body.rgb = settings.rgb; }
  if (settings.white !== undefined) { if (!Number.isInteger(settings.white) || settings.white < 0 || settings.white > 255) throw new Error("White channel must be between 0 and 255"); body.white = settings.white; }
  if (settings.color_temperature !== undefined) { if (!Number.isInteger(settings.color_temperature) || settings.color_temperature < 2000 || settings.color_temperature > 10000) throw new Error("Color temperature is out of range"); body.color_temperature = settings.color_temperature; }
  if (Object.keys(body).length === 2) throw new Error("Choose a light setting first");
  return gatewayApi(`/api/v1/integrations/shelly/${encodeURIComponent(deviceId)}/light`, { method: "POST", body });
}
export async function applyGatewayLocalNetworkMatches() {
  return gatewayApi("/api/v1/network/scan/apply", { method: "POST", body: {} });
}
export async function saveGatewayLocalNetworkDevice({ mac, ip = "", name, device_type, manufacturer = "", model = "", product_id = "" }) {
  if (typeof mac !== "string" || !/^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$/i.test(mac)) throw new Error("MAC inválido.");
  if (typeof name !== "string" || !name.trim() || name.trim().length > 120) throw new Error("Indica um nome até 120 caracteres.");
  if (typeof device_type !== "string") throw new Error("Tipo de equipamento inválido.");
  if (ip && !/^\d{1,3}(?:\.\d{1,3}){3}$/.test(ip)) throw new Error("IP inválido.");
  return gatewayApi("/api/v1/network/devices/save", { method: "POST", body: { mac: mac.toUpperCase(), ...(ip ? { ip } : {}), name: name.trim(), device_type, manufacturer, model, product_id } });
}
export async function readGatewayTeslaEvConfig() {
  return gatewayApi("/api/v1/energy/ev/tesla");
}
export async function startGatewayTeslaOAuth(config) {
  if (!config || typeof config !== "object") throw new Error("Configuração Tesla OAuth inválida.");
  return gatewayApi("/api/v1/energy/ev/tesla/oauth/start", { method: "POST", body: config });
}
export async function completeGatewayTeslaOAuth(state) {
  if (typeof state !== "string" || !state) throw new Error("Sessão Tesla OAuth inválida.");
  return gatewayApi("/api/v1/energy/ev/tesla/oauth/complete", { method: "POST", body: { state } });
}
export async function saveGatewayTeslaRelay(config) {
  if (!config || typeof config !== "object") throw new Error("Configuração do relay Tesla inválida.");
  return gatewayApi("/api/v1/energy/ev/tesla/relay", { method: "PUT", body: config });
}
export async function saveGatewayTeslaEvConfig(config) {
  if (!config || typeof config !== "object") throw new Error("Configuração Tesla EV inválida.");
  return gatewayApi("/api/v1/energy/ev/tesla", { method: "PUT", body: config });
}
export async function readGatewayTeslaEvCharging() {
  return gatewayApi("/api/v1/energy/ev/tesla/read", { method: "POST", body: {} });
}
export async function readGatewayTeslaLocalPresence() {
  return gatewayApi("/api/v1/energy/ev/tesla/presence", { method: "POST", body: {} });
}
export async function revokeGatewayInvite(inviteId) {
  if (!/^[0-9a-f-]{36}$/i.test(inviteId)) throw new Error("Identificador de convite inválido.");
  return gatewayApi(`/api/v1/invites/${encodeURIComponent(inviteId)}/revoke`, { method: "POST", body: {} });
}
export async function logoutGateway() {
  try { if (bearerToken && currentGateway) await gatewayRequest(currentGateway, "/api/v1/auth/logout", { method: "POST", body: {}, authenticated: true }); }
  finally { bearerToken = null; currentUser = null; currentGateway = null; lastPresence = { state: "unknown", reason: "logged_out" }; if (heartbeatTimer) clearInterval(heartbeatTimer); heartbeatTimer = null; }
}
export function clearGatewaySession() { bearerToken = null; currentUser = null; currentGateway = null; lastPresence = { state: "unknown", reason: "session_cleared" }; if (heartbeatTimer) clearInterval(heartbeatTimer); heartbeatTimer = null; }
