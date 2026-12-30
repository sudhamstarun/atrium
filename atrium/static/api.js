// Atrium Control-Plane PWA — Authenticated API client & strict DOM helpers

export const TOKEN_KEY = "atrium_token";
const LEGACY_TOKEN_KEY = "atrium_bearer_token";
export const THEME_KEY = "atrium_theme";

let _onUnauthorized = null;

export function setUnauthorizedHandler(fn) {
  _onUnauthorized = typeof fn === "function" ? fn : null;
}

export function normalizeToken(raw) {
  let trimmed = (raw || "").trim();
  if ((trimmed.startsWith('"') && trimmed.endsWith('"')) || (trimmed.startsWith("'") && trimmed.endsWith("'"))) {
    trimmed = trimmed.slice(1, -1).trim();
  }
  if (trimmed.toLowerCase().startsWith("bearer ")) {
    trimmed = trimmed.slice(7).trim();
  }
  return trimmed;
}

export function getToken() {
  const current = localStorage.getItem(TOKEN_KEY);
  if (current && current.trim()) return normalizeToken(current);
  const legacy = localStorage.getItem(LEGACY_TOKEN_KEY);
  if (legacy && legacy.trim()) {
    const trimmed = normalizeToken(legacy);
    localStorage.setItem(TOKEN_KEY, trimmed);
    return trimmed;
  }
  return "";
}

export function setToken(token) {
  const trimmed = normalizeToken(token);
  if (trimmed) {
    localStorage.setItem(TOKEN_KEY, trimmed);
    localStorage.removeItem(LEGACY_TOKEN_KEY);
  } else {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(LEGACY_TOKEN_KEY);
  }
}

export class ApiError extends Error {
  constructor(status, message, body = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

export async function apiFetch(path, options = {}) {
  const {
    method = "GET",
    body = undefined,
    headers = {},
    skipAuthPrompt = false,
    stream = false,
  } = options;

  const finalHeaders = { ...headers };
  const token = getToken();
  if (token) {
    finalHeaders["Authorization"] = `Bearer ${token}`;
  }
  let encodedBody = undefined;
  if (body !== undefined) {
    finalHeaders["Content-Type"] = "application/json";
    encodedBody = typeof body === "string" ? body : JSON.stringify(body);
  }

  const res = await fetch(path, {
    method,
    headers: {
      ...finalHeaders,
      ...(method.toUpperCase() !== "GET" && method.toUpperCase() !== "HEAD"
        ? { "X-Atrium-CSRF": "1" }
        : {}),
    },
    body: encodedBody,
    credentials: "same-origin",
    cache: "no-store",
  });

  if (res.status === 401 && !skipAuthPrompt && _onUnauthorized) {
    _onUnauthorized("Session expired or missing. Please sign in with your Passkey.");
  }

  if (stream) {
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const data = await res.json();
        if (data && data.detail) msg = String(data.detail);
      } catch {
        const txt = await res.text().catch(() => "");
        if (txt) msg = txt;
      }
      throw new ApiError(res.status, msg);
    }
    return res;
  }

  const text = await res.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }

  if (!res.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data
        ? String(data.detail)
        : `HTTP ${res.status}`;
    throw new ApiError(res.status, detail, data);
  }

  return data;
}

/**
 * Strictly safe DOM element builder.
 * Text children are appended via document.createTextNode — never HTML parsing.
 */
export function el(tag, attrs = null, ...children) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [key, val] of Object.entries(attrs)) {
      if (val === undefined || val === null || val === false) continue;
      if (key === "className") {
        node.className = String(val);
      } else if (key === "dataset" && typeof val === "object") {
        for (const [dk, dv] of Object.entries(val)) {
          if (dv !== undefined && dv !== null) {
            node.dataset[dk] = String(dv);
          }
        }
      } else if (key === "text") {
        node.textContent = String(val);
      } else if (key.startsWith("on") && typeof val === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), val);
      } else if (key === "disabled" || key === "hidden" || key === "selected" || key === "checked" || key === "open") {
        node[key] = Boolean(val);
      } else if (key === "value") {
        node.value = String(val);
      } else if (key === "href") {
        const s = String(val).trim();
        if (s.startsWith("/") || s.startsWith("#") || s.toLowerCase().startsWith("https://")) {
          node.setAttribute("href", s);
        }
      } else {
        node.setAttribute(key, val === true ? "" : String(val));
      }
    }
  }

  const append = (child) => {
    if (child === undefined || child === null || child === false) return;
    if (Array.isArray(child)) {
      for (const nested of child) append(nested);
      return;
    }
    if (child instanceof Node) {
      node.appendChild(child);
    } else {
      node.appendChild(document.createTextNode(String(child)));
    }
  };
  for (const child of children) append(child);
  return node;
}

export function clearEl(node) {
  node.replaceChildren();
}

export function relativeTime(isoString) {
  if (!isoString) return "—";
  const ts = Date.parse(isoString);
  if (Number.isNaN(ts)) return isoString;
  const diffSec = Math.floor((Date.now() - ts) / 1000);
  if (diffSec < 0) return "just now";
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDay = Math.floor(diffHr / 24);
  if (diffDay < 7) return `${diffDay}d ago`;
  const d = new Date(ts);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function formatDuration(startedAt, finishedAt) {
  if (!startedAt) return "—";
  const s = Date.parse(startedAt);
  const e = finishedAt ? Date.parse(finishedAt) : Date.now();
  if (Number.isNaN(s) || Number.isNaN(e)) return "—";
  const ms = Math.max(0, e - s);
  if (ms < 1000) return `${ms}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return `${m}m ${rem}s`;
}

export function formatUptime(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return "—";
  const total = Math.max(0, Math.floor(Number(seconds)));
  const d = Math.floor(total / 86400);
  const h = Math.floor((total % 86400) / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

export function formatBytes(bytes) {
  if (!bytes || Number.isNaN(Number(bytes))) return "0 GB";
  const gb = Number(bytes) / (1024 ** 3);
  if (gb >= 1) return `${gb.toFixed(2)} GB`;
  const mb = Number(bytes) / (1024 ** 2);
  return `${mb.toFixed(0)} MB`;
}

export function formatInterval(seconds) {
  if (!seconds || seconds <= 0) return "Manual only";
  if (seconds % 3600 === 0) {
    const h = seconds / 3600;
    return h === 1 ? "Every 1h" : `Every ${h}h`;
  }
  if (seconds % 60 === 0) {
    const m = seconds / 60;
    return m === 1 ? "Every 1m" : `Every ${m}m`;
  }
  return `Every ${seconds}s`;
}

export function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

// ---------- WebAuthn base64url <-> ArrayBuffer helpers ----------

export function b64urlToBuffer(b64url) {
  const padded = String(b64url).replaceAll("-", "+").replaceAll("_", "/");
  const padLen = (4 - (padded.length % 4)) % 4;
  const bin = atob(padded + "=".repeat(padLen));
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) {
    bytes[i] = bin.charCodeAt(i);
  }
  return bytes.buffer;
}

export function bufferToB64url(buffer) {
  const bytes = new Uint8Array(buffer);
  let bin = "";
  for (let i = 0; i < bytes.byteLength; i += 1) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

export function serializeRegistrationCredential(cred) {
  const out = {
    id: cred.id,
    rawId: bufferToB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufferToB64url(cred.response.clientDataJSON),
      attestationObject: bufferToB64url(cred.response.attestationObject),
    },
  };
  if (typeof cred.response.getTransports === "function") {
    out.response.transports = cred.response.getTransports();
  }
  return out;
}

export function serializeAuthenticationCredential(cred) {
  const response = {
    clientDataJSON: bufferToB64url(cred.response.clientDataJSON),
    authenticatorData: bufferToB64url(cred.response.authenticatorData),
    signature: bufferToB64url(cred.response.signature),
  };
  if (cred.response.userHandle) {
    response.userHandle = bufferToB64url(cred.response.userHandle);
  }
  return {
    id: cred.id,
    rawId: bufferToB64url(cred.rawId),
    type: cred.type,
    response,
  };
}
