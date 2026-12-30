// Atrium Control-Plane PWA — Zero-dependency vanilla ES module app

import {
  THEME_KEY,
  apiFetch,
  b64urlToBuffer,
  clearEl,
  el,
  formatBytes,
  formatDuration,
  formatInterval,
  formatUptime,
  getToken,
  relativeTime,
  serializeAuthenticationCredential,
  serializeRegistrationCredential,
  setToken,
  setUnauthorizedHandler,
} from "/static/api.js";
import { renderMarkdown } from "/static/markdown.js";

const CATEGORIES = [
  { key: "", label: "All", cls: "cat-all" },
  { key: "needs_attention", label: "Needs Attention", cls: "cat-needs_attention" },
  { key: "security_otp", label: "Security / OTP", cls: "cat-security_otp" },
  { key: "paper_trail", label: "Paper Trail", cls: "cat-paper_trail" },
  { key: "reading", label: "Reading", cls: "cat-reading" },
  { key: "noise", label: "Noise", cls: "cat-noise" },
];

const EDITABLE_CATEGORIES = CATEGORIES.filter((c) => c.key !== "");

const AUDIT_FILTERS = [
  { key: "all", label: "All" },
  { key: "mcp", label: "MCP" },
  { key: "scheduler", label: "Scheduler" },
  { key: "chat", label: "Chat" },
  { key: "mail", label: "Mail" },
];

const TAB_TITLES = {
  inbox: "Inbox",
  jobs: "Jobs",
  activity: "Activity",
  chat: "Chat",
};

const state = {
  activeTab: "inbox",
  theme: localStorage.getItem(THEME_KEY) || "auto",
  user: null,
  sessionId: null,
  inviteToken: null,
  tailscaleAuth: false,
  tailscaleUser: null,
  health: null,
  mail: {
    summary: null,
    items: [],
    category: "",
    accountId: "",
    query: "",
    includeDismissed: false,
    expandedIds: new Set(),
    expandedAccountErrorId: null,
    syncingJobId: null,
    syncPollTimer: null,
    searchTimer: null,
    loaded: false,
    sendersRulesOpen: false,
    senders: [],
    rules: [],
    alwaysSenderIds: new Set(),
  },
  draft: {
    item: null,
    current: null,
  },
  jobs: {
    registered: [],
    runs: [],
    pollTimer: null,
    loaded: false,
  },
  activity: {
    approvals: [],
    audit: [],
    filter: "all",
    loaded: false,
  },
  chat: {
    conversations: [],
    conversationId: null,
    streaming: false,
    loaded: false,
  },
};

const $ = (id) => document.getElementById(id);

const ui = {
  themeColorMeta: $("themeColorMeta"),
  viewHeading: $("viewHeading"),
  healthPill: $("healthPill"),
  healthDot: $("healthDot"),
  healthLabel: $("healthLabel"),
  themeBtn: $("themeBtn"),
  tokenBtn: $("tokenBtn"),
  activityBadge: $("activityBadge"),

  accountStrip: $("accountStrip"),
  accountErrorPanel: $("accountErrorPanel"),
  mailSearch: $("mailSearch"),
  mailAccountFilter: $("mailAccountFilter"),
  mailShowDismissed: $("mailShowDismissed"),
  sendersRulesBtn: $("sendersRulesBtn"),
  sendersRulesPanel: $("sendersRulesPanel"),
  srRefreshBtn: $("srRefreshBtn"),
  noisySendersList: $("noisySendersList"),
  mailRulesList: $("mailRulesList"),
  syncNowBtn: $("syncNowBtn"),
  categoryChips: $("categoryChips"),
  bulkBar: $("bulkBar"),
  mailList: $("mailList"),

  jobsRefreshBtn: $("jobsRefreshBtn"),
  jobsRegistered: $("jobsRegistered"),
  jobsPollNote: $("jobsPollNote"),
  jobsRuns: $("jobsRuns"),

  activityRefreshBtn: $("activityRefreshBtn"),
  approvalsList: $("approvalsList"),
  auditFilterChips: $("auditFilterChips"),
  auditList: $("auditList"),

  drawerScrim: $("drawerScrim"),
  convDrawer: $("convDrawer"),
  drawerToggleBtn: $("drawerToggleBtn"),
  drawerCloseBtn: $("drawerCloseBtn"),
  newChatBtn: $("newChatBtn"),
  chatQuickNewBtn: $("chatQuickNewBtn"),
  convList: $("convList"),
  chatTitleLabel: $("chatTitleLabel"),
  chatMessages: $("chatMessages"),
  chatComposer: $("chatComposer"),
  chatInput: $("chatInput"),
  chatSendBtn: $("chatSendBtn"),

  tokenModal: $("tokenModal"),
  tokenModalHint: $("tokenModalHint"),
  tokenModalClose: $("tokenModalClose"),
  tokenInput: $("tokenInput"),
  tokenClearBtn: $("tokenClearBtn"),
  tokenSaveBtn: $("tokenSaveBtn"),
  accountDoneBtn: $("accountDoneBtn"),
  accountProfileTile: $("accountProfileTile"),
  addPasskeyBtn: $("addPasskeyBtn"),
  accountPasskeysList: $("accountPasskeysList"),
  newTokenNameInput: $("newTokenNameInput"),
  createPatBtn: $("createPatBtn"),
  createdTokenSecretBox: $("createdTokenSecretBox"),
  accountTokensList: $("accountTokensList"),
  accountSessionsList: $("accountSessionsList"),
  adminSection: $("adminSection"),
  adminInviteEmail: $("adminInviteEmail"),
  adminInviteName: $("adminInviteName"),
  adminCreateInviteBtn: $("adminCreateInviteBtn"),
  adminInviteLinkBox: $("adminInviteLinkBox"),
  adminUsersList: $("adminUsersList"),

  authOverlay: $("authOverlay"),
  authTitle: $("authTitle"),
  authSubtitle: $("authSubtitle"),
  authLoginView: $("authLoginView"),
  loginEmailInput: $("loginEmailInput"),
  passkeyLoginBtn: $("passkeyLoginBtn"),
  toggleLegacyTokenBtn: $("toggleLegacyTokenBtn"),
  legacyTokenBox: $("legacyTokenBox"),
  loginTokenInput: $("loginTokenInput"),
  loginTokenSaveBtn: $("loginTokenSaveBtn"),
  authErrorBox: $("authErrorBox"),
  authInviteView: $("authInviteView"),
  inviteInfoTile: $("inviteInfoTile"),
  inviteDeviceName: $("inviteDeviceName"),
  inviteCreatePasskeyBtn: $("inviteCreatePasskeyBtn"),
  inviteCancelBtn: $("inviteCancelBtn"),
  inviteErrorBox: $("inviteErrorBox"),

  statusModal: $("statusModal"),
  statusModalClose: $("statusModalClose"),
  statusModalBody: $("statusModalBody"),
  statusRefreshBtn: $("statusRefreshBtn"),
  statusDoneBtn: $("statusDoneBtn"),

  draftModal: $("draftModal"),
  draftModalClose: $("draftModalClose"),
  draftContext: $("draftContext"),
  draftInstructions: $("draftInstructions"),
  draftGenerateBtn: $("draftGenerateBtn"),
  draftStatusRow: $("draftStatusRow"),
  draftToInput: $("draftToInput"),
  draftSubjectInput: $("draftSubjectInput"),
  draftBodyInput: $("draftBodyInput"),
  draftCancelBtn: $("draftCancelBtn"),
  draftSaveLocalBtn: $("draftSaveLocalBtn"),
  draftPushBtn: $("draftPushBtn"),

  confirmModal: $("confirmModal"),
  confirmModalTitle: $("confirmModalTitle"),
  confirmModalBody: $("confirmModalBody"),
  confirmModalClose: $("confirmModalClose"),
  confirmCancelBtn: $("confirmCancelBtn"),
  confirmOkBtn: $("confirmOkBtn"),

  toastContainer: $("toastContainer"),
};

// ---------- Toasts & Confirm Modal ----------

function toast(message, kind = "info") {
  const node = el("div", { className: `toast ${kind}`, text: message });
  ui.toastContainer.appendChild(node);
  setTimeout(() => {
    node.remove();
  }, 3600);
}

let _confirmResolver = null;

function openConfirm({ title, message, confirmLabel = "Confirm", danger = true }) {
  ui.confirmModalTitle.textContent = title;
  clearEl(ui.confirmModalBody);
  ui.confirmModalBody.appendChild(el("p", { style: "margin:0;", text: message }));
  ui.confirmOkBtn.textContent = confirmLabel;
  ui.confirmOkBtn.className = danger ? "btn btn-danger" : "btn btn-primary";
  ui.confirmModal.hidden = false;
  return new Promise((resolve) => {
    _confirmResolver = resolve;
  });
}

function closeConfirm(accepted) {
  ui.confirmModal.hidden = true;
  if (_confirmResolver) {
    const fn = _confirmResolver;
    _confirmResolver = null;
    fn(Boolean(accepted));
  }
}

// ---------- Theme Switcher (Auto / Mocha / Latte) ----------

const lightMediaQuery = window.matchMedia("(prefers-color-scheme: light)");

function effectiveTheme() {
  if (state.theme === "mocha" || state.theme === "latte") return state.theme;
  return lightMediaQuery.matches ? "latte" : "mocha";
}

function applyTheme(mode) {
  const normalized = mode === "mocha" || mode === "latte" ? mode : "auto";
  state.theme = normalized;
  localStorage.setItem(THEME_KEY, normalized);

  const root = document.documentElement;
  if (normalized === "auto") {
    root.removeAttribute("data-theme");
  } else {
    root.setAttribute("data-theme", normalized);
  }

  const resolved = effectiveTheme();
  ui.themeColorMeta.setAttribute("content", resolved === "latte" ? "#e6e9ef" : "#181825");

  const labels = { auto: "Auto", mocha: "Mocha", latte: "Latte" };
  ui.themeBtn.textContent = labels[normalized];
}

function cycleTheme() {
  const order = ["auto", "mocha", "latte"];
  const next = order[(order.indexOf(state.theme) + 1) % order.length];
  applyTheme(next);
}

lightMediaQuery.addEventListener("change", () => {
  if (state.theme === "auto") applyTheme("auto");
});

// ---------- Passkey Auth, Invite Onboarding & Account Modal ----------

function updateHeaderAccountButton() {
  if (state.user) {
    ui.tokenBtn.textContent = state.user.display_name || state.user.slug || "Account";
    ui.tokenBtn.title = `${state.user.email} (${state.user.role} · ${state.user.auth_method})`;
  } else if (state.tailscaleAuth && !getToken()) {
    ui.tokenBtn.textContent = "Tailscale";
    ui.tokenBtn.title = `Signed in via Tailscale (${state.tailscaleUser || "verified"})`;
  } else {
    ui.tokenBtn.textContent = "Account";
    ui.tokenBtn.title = "Account, Passkeys & Tokens";
  }
}

function showAuthError(box, message) {
  if (!message) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  box.textContent = message;
  box.hidden = false;
}

function openAuthOverlay(message = null) {
  ui.authLoginView.hidden = false;
  ui.authInviteView.hidden = true;
  ui.authTitle.textContent = "Sign in to Atrium";
  ui.authSubtitle.textContent = "Passwordless · Passkey protected";
  showAuthError(ui.authErrorBox, message);
  ui.authOverlay.hidden = false;
}

function closeAuthOverlay() {
  ui.authOverlay.hidden = true;
  showAuthError(ui.authErrorBox, null);
  showAuthError(ui.inviteErrorBox, null);
}

async function fetchAuthMe() {
  try {
    const data = await apiFetch("/auth/me", { skipAuthPrompt: true });
    if (data && data.authenticated && data.user) {
      state.user = data.user;
      state.sessionId = data.session_id || null;
      if (data.user.auth_method === "tailscale") {
        state.tailscaleAuth = true;
        state.tailscaleUser = data.user.email;
      }
    } else {
      state.user = null;
      state.sessionId = null;
    }
  } catch {
    state.user = null;
    state.sessionId = null;
  }
  updateHeaderAccountButton();
  return state.user;
}

function toRequestOptions(options) {
  const pub = { ...options };
  pub.challenge = b64urlToBuffer(options.challenge);
  if (Array.isArray(options.allowCredentials)) {
    pub.allowCredentials = options.allowCredentials.map((c) => ({
      ...c,
      id: b64urlToBuffer(c.id),
    }));
  }
  return pub;
}

function toCreationOptions(options) {
  const pub = { ...options };
  pub.challenge = b64urlToBuffer(options.challenge);
  pub.user = { ...options.user, id: b64urlToBuffer(options.user.id) };
  if (Array.isArray(options.excludeCredentials)) {
    pub.excludeCredentials = options.excludeCredentials.map((c) => ({
      ...c,
      id: b64urlToBuffer(c.id),
    }));
  }
  return pub;
}

async function handlePasskeyLogin() {
  showAuthError(ui.authErrorBox, null);
  if (!window.PublicKeyCredential || !navigator.credentials) {
    showAuthError(ui.authErrorBox, "This browser does not support Passkeys (WebAuthn). Use an API Token instead.");
    return;
  }
  ui.passkeyLoginBtn.disabled = true;
  ui.passkeyLoginBtn.textContent = "Waiting for Passkey…";
  try {
    const emailHint = ui.loginEmailInput.value.trim() || null;
    const optResp = await apiFetch("/auth/login/options", {
      method: "POST",
      body: { email: emailHint },
      skipAuthPrompt: true,
    });
    const opts = optResp.options;
    const cred = await navigator.credentials.get({ publicKey: toRequestOptions(opts) });
    if (!cred) throw new Error("Passkey sign-in cancelled.");

    const verifyResp = await apiFetch("/auth/login/verify", {
      method: "POST",
      body: {
        challenge: opts.challenge,
        credential: serializeAuthenticationCredential(cred),
      },
      skipAuthPrompt: true,
    });
    setToken("");
    state.user = verifyResp.user;
    state.sessionId = verifyResp.session_id || null;
    closeAuthOverlay();
    await fetchAuthMe();
    toast(`Welcome back, ${state.user.display_name}!`, "ok");
    await refreshAll();
  } catch (err) {
    showAuthError(ui.authErrorBox, err.message || "Passkey sign-in failed.");
  } finally {
    ui.passkeyLoginBtn.disabled = false;
    ui.passkeyLoginBtn.textContent = "Sign in with Passkey";
  }
}

function getInviteTokenFromHash() {
  const hash = window.location.hash || "";
  const match = hash.match(/invite=([^&]+)/);
  return match ? decodeURIComponent(match[1]) : null;
}

async function openInviteOnboarding(rawToken) {
  state.inviteToken = rawToken;
  ui.authLoginView.hidden = true;
  ui.authInviteView.hidden = false;
  showAuthError(ui.inviteErrorBox, null);
  clearEl(ui.inviteInfoTile);
  ui.inviteCreatePasskeyBtn.disabled = true;
  ui.authOverlay.hidden = false;

  try {
    const resp = await apiFetch(`/auth/invite/${encodeURIComponent(rawToken)}`, {
      skipAuthPrompt: true,
    });
    const inv = resp.invite;
    ui.authTitle.textContent = inv.is_recovery ? "Recover Your Passkey" : "Welcome to Atrium";
    ui.authSubtitle.textContent = inv.is_recovery
      ? "Enroll a new Passkey for your existing account"
      : "Create your Passkey to finish onboarding";
    ui.inviteInfoTile.appendChild(el("div", { className: "kv-label", text: inv.is_recovery ? "Account Recovery" : "Invited Account" }));
    ui.inviteInfoTile.appendChild(el("div", { className: "kv-value", text: `${inv.display_name} (${inv.role})` }));
    ui.inviteInfoTile.appendChild(el("div", { className: "muted", style: "font-size:12px;", text: inv.email }));
    ui.inviteCreatePasskeyBtn.disabled = false;
  } catch (err) {
    showAuthError(ui.inviteErrorBox, err.message || "Invite link is invalid or expired.");
  }
}

async function handleInviteCreatePasskey() {
  if (!state.inviteToken) return;
  showAuthError(ui.inviteErrorBox, null);
  if (!window.PublicKeyCredential || !navigator.credentials) {
    showAuthError(ui.inviteErrorBox, "This browser does not support Passkeys (WebAuthn).");
    return;
  }
  ui.inviteCreatePasskeyBtn.disabled = true;
  ui.inviteCreatePasskeyBtn.textContent = "Creating Passkey…";
  try {
    const optResp = await apiFetch(
      `/auth/invite/${encodeURIComponent(state.inviteToken)}/register/options`,
      { method: "POST", body: {}, skipAuthPrompt: true }
    );
    const opts = optResp.options;
    const cred = await navigator.credentials.create({ publicKey: toCreationOptions(opts) });
    if (!cred) throw new Error("Passkey creation cancelled.");

    const deviceName = ui.inviteDeviceName.value.trim() || "Passkey";
    const verifyResp = await apiFetch(
      `/auth/invite/${encodeURIComponent(state.inviteToken)}/register/verify`,
      {
        method: "POST",
        body: {
          challenge: opts.challenge,
          device_name: deviceName,
          credential: serializeRegistrationCredential(cred),
        },
        skipAuthPrompt: true,
      }
    );
    setToken("");
    state.inviteToken = null;
    history.replaceState(null, "", window.location.pathname);
    state.user = verifyResp.user;
    state.sessionId = verifyResp.session_id || null;
    closeAuthOverlay();
    await fetchAuthMe();
    toast(`Passkey created! Welcome, ${state.user.display_name}.`, "ok");
    await refreshAll();
  } catch (err) {
    showAuthError(ui.inviteErrorBox, err.message || "Could not create Passkey.");
  } finally {
    ui.inviteCreatePasskeyBtn.disabled = false;
    ui.inviteCreatePasskeyBtn.textContent = "Create Your Passkey";
  }
}

function openTokenModal(hintText = null) {
  if (!hasAuth()) {
    openAuthOverlay(hintText);
    return;
  }
  if (hintText) ui.tokenModalHint.textContent = hintText;
  ui.tokenInput.value = getToken();
  ui.createdTokenSecretBox.hidden = true;
  ui.adminInviteLinkBox.hidden = true;
  ui.tokenModal.hidden = false;
  loadAccountModalData();
}

function closeTokenModal() {
  ui.tokenModal.hidden = true;
}

async function loadAccountModalData() {
  await fetchAuthMe();
  clearEl(ui.accountProfileTile);
  if (state.user) {
    ui.accountProfileTile.appendChild(el("div", { className: "kv-label", text: `${state.user.role.toUpperCase()} · ${state.user.auth_method}` }));
    ui.accountProfileTile.appendChild(el("div", { className: "kv-value", text: `${state.user.display_name} (${state.user.slug})` }));
    ui.accountProfileTile.appendChild(el("div", { className: "muted", style: "font-size:12px;", text: state.user.email }));
  }

  try {
    const [pkResp, tokResp, sesResp] = await Promise.all([
      apiFetch("/v1/account/passkeys"),
      apiFetch("/v1/account/tokens"),
      apiFetch("/v1/account/sessions"),
    ]);
    renderPasskeys(pkResp.passkeys || []);
    renderUserTokens(tokResp.tokens || []);
    renderSessions(sesResp.sessions || [], sesResp.current_session_id);
  } catch (err) {
    toast(`Could not load account details: ${err.message}`, "err");
  }

  const isAdmin = Boolean(state.user && state.user.role === "admin");
  ui.adminSection.hidden = !isAdmin;
  if (isAdmin) {
    try {
      const usersResp = await apiFetch("/v1/admin/users");
      renderAdminUsers(usersResp.users || []);
    } catch {
      // Ignore if token lacks admin scope
    }
  }
}

function renderPasskeys(passkeys) {
  clearEl(ui.accountPasskeysList);
  if (!passkeys.length) {
    ui.accountPasskeysList.appendChild(el("div", { className: "muted", style: "font-size:12px;", text: "No passkeys enrolled yet. Click + Add Device to enroll one." }));
    return;
  }
  for (const pk of passkeys) {
    ui.accountPasskeysList.appendChild(
      el(
        "div",
        { className: "sr-row" },
        el(
          "div",
          { className: "sr-row-main" },
          el("div", { className: "sr-row-title", text: pk.device_name || "Passkey" }),
          el("div", { className: "sr-row-meta", text: `Added ${relativeTime(pk.created_at)} · Last used ${pk.last_used_at ? relativeTime(pk.last_used_at) : "never"}` })
        ),
        el(
          "button",
          {
            type: "button",
            className: "btn btn-ghost btn-sm",
            text: "Remove",
            onClick: async () => {
              try {
                await apiFetch(`/v1/account/passkeys/${encodeURIComponent(pk.id)}`, { method: "DELETE" });
                toast("Passkey removed.", "ok");
                loadAccountModalData();
              } catch (err) {
                toast(err.message, "err");
              }
            },
          }
        )
      )
    );
  }
}

async function handleAddPasskey() {
  if (!window.PublicKeyCredential || !navigator.credentials) {
    toast("This browser does not support Passkeys.", "err");
    return;
  }
  ui.addPasskeyBtn.disabled = true;
  try {
    const optResp = await apiFetch("/v1/account/passkeys/options", { method: "POST", body: {} });
    const opts = optResp.options;
    const cred = await navigator.credentials.create({ publicKey: toCreationOptions(opts) });
    if (!cred) return;
    await apiFetch("/v1/account/passkeys/verify", {
      method: "POST",
      body: {
        challenge: opts.challenge,
        device_name: navigator.platform || "New Device",
        credential: serializeRegistrationCredential(cred),
      },
    });
    toast("New passkey added.", "ok");
    await loadAccountModalData();
  } catch (err) {
    toast(`Add passkey failed: ${err.message}`, "err");
  } finally {
    ui.addPasskeyBtn.disabled = false;
  }
}

function renderUserTokens(tokens) {
  clearEl(ui.accountTokensList);
  if (!tokens.length) {
    ui.accountTokensList.appendChild(el("div", { className: "muted", style: "font-size:12px;", text: "No personal API/MCP tokens yet." }));
    return;
  }
  for (const t of tokens) {
    const revoked = Boolean(t.revoked_at);
    ui.accountTokensList.appendChild(
      el(
        "div",
        { className: "sr-row" },
        el(
          "div",
          { className: "sr-row-main" },
          el("div", { className: "sr-row-title", text: `${t.name} (${t.token_prefix})` }),
          el(
            "div",
            { className: "sr-row-meta" },
            el("span", { text: (t.scopes || []).join(", ") }),
            revoked ? el("span", { className: "badge badge-err", text: "Revoked" }) : null
          )
        ),
        revoked
          ? null
          : el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Revoke",
              onClick: async () => {
                try {
                  await apiFetch(`/v1/account/tokens/${encodeURIComponent(t.id)}`, { method: "DELETE" });
                  toast(`Revoked ${t.name}.`, "ok");
                  loadAccountModalData();
                } catch (err) {
                  toast(err.message, "err");
                }
              },
            })
      )
    );
  }
}

async function handleCreatePat() {
  const name = ui.newTokenNameInput.value.trim();
  if (!name) {
    toast("Enter a token name first.", "warn");
    return;
  }
  const scopes = [...document.querySelectorAll(".pat-scope:checked")].map((c) => c.value);
  try {
    const resp = await apiFetch("/v1/account/tokens", {
      method: "POST",
      body: { name, scopes },
    });
    ui.newTokenNameInput.value = "";
    clearEl(ui.createdTokenSecretBox);
    ui.createdTokenSecretBox.appendChild(el("strong", { text: "Copy now (shown once):" }));
    ui.createdTokenSecretBox.appendChild(el("span", { text: resp.secret }));
    ui.createdTokenSecretBox.hidden = false;
    await loadAccountModalData();
    toast("Scoped token created.", "ok");
  } catch (err) {
    toast(`Token creation failed: ${err.message}`, "err");
  }
}

function renderSessions(sessions, currentSessionId) {
  clearEl(ui.accountSessionsList);
  if (!sessions.length) {
    ui.accountSessionsList.appendChild(el("div", { className: "muted", style: "font-size:12px;", text: "No active browser sessions." }));
    return;
  }
  for (const s of sessions) {
    const isCurrent = s.id === currentSessionId;
    ui.accountSessionsList.appendChild(
      el(
        "div",
        { className: "sr-row" },
        el(
          "div",
          { className: "sr-row-main" },
          el("div", { className: "sr-row-title", text: (s.user_agent || "Browser session").slice(0, 64) }),
          el("div", { className: "sr-row-meta", text: `Last seen ${relativeTime(s.last_seen_at)}${isCurrent ? " · This device" : ""}` })
        ),
        isCurrent
          ? null
          : el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Revoke",
              onClick: async () => {
                try {
                  await apiFetch(`/v1/account/sessions/${encodeURIComponent(s.id)}`, { method: "DELETE" });
                  toast("Session revoked.", "ok");
                  loadAccountModalData();
                } catch (err) {
                  toast(err.message, "err");
                }
              },
            })
      )
    );
  }
}

function renderAdminUsers(users) {
  clearEl(ui.adminUsersList);
  for (const u of users) {
    ui.adminUsersList.appendChild(
      el(
        "div",
        { className: "sr-row" },
        el(
          "div",
          { className: "sr-row-main" },
          el("div", { className: "sr-row-title", text: `${u.display_name} (${u.role})` }),
          el("div", { className: "sr-row-meta", text: `${u.email} · ${u.passkey_count} passkey${u.passkey_count === 1 ? "" : "s"}${u.active ? "" : " · DISABLED"}` })
        ),
        el(
          "div",
          { className: "sr-row-actions" },
          el("button", {
            type: "button",
            className: "btn btn-ghost btn-sm",
            text: "Recovery Link",
            onClick: () => handleAdminCreateInvite({ email: u.email, target_user_id: u.id }),
          }),
          state.user && u.id === state.user.user_id
            ? null
            : el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm",
                text: u.active ? "Disable" : "Enable",
                onClick: async () => {
                  try {
                    const action = u.active ? "disable" : "enable";
                    await apiFetch(`/v1/admin/users/${encodeURIComponent(u.id)}/${action}`, { method: "POST" });
                    toast(`User ${action}d.`, "ok");
                    loadAccountModalData();
                  } catch (err) {
                    toast(err.message, "err");
                  }
                },
              })
        )
      )
    );
  }
}

async function handleAdminCreateInvite(override = null) {
  const payload = override || {
    email: ui.adminInviteEmail.value.trim(),
    display_name: ui.adminInviteName.value.trim(),
    role: "member",
  };
  if (!payload.email) {
    toast("Enter an email address to invite.", "warn");
    return;
  }
  try {
    const resp = await apiFetch("/v1/admin/invites", { method: "POST", body: payload });
    const fullUrl = `${window.location.origin}${resp.invite_path}`;
    ui.adminInviteEmail.value = "";
    ui.adminInviteName.value = "";
    clearEl(ui.adminInviteLinkBox);
    ui.adminInviteLinkBox.appendChild(el("strong", { text: "Single-use 15m invite link:" }));
    ui.adminInviteLinkBox.appendChild(el("span", { text: fullUrl }));
    ui.adminInviteLinkBox.hidden = false;
    toast("Invite link created.", "ok");
  } catch (err) {
    toast(`Invite failed: ${err.message}`, "err");
  }
}

async function saveTokenAndRefresh(rawValue = null) {
  const nextVal = rawValue !== null ? rawValue : ui.tokenInput.value;
  setToken(nextVal);
  closeTokenModal();
  if (!getToken()) {
    toast("Local token cleared.", "warn");
    return;
  }
  await fetchAuthMe();
  if (!state.user) {
    setToken("");
    openAuthOverlay("Invalid Bearer token (401). Please try again.");
    return;
  }
  closeAuthOverlay();
  toast("Signed in with API token.", "ok");
  await refreshAll();
}

async function clearTokenAndSignOut() {
  try {
    await apiFetch("/auth/logout", { method: "POST", skipAuthPrompt: true });
  } catch {
    // Ignore logout error
  }
  setToken("");
  ui.tokenInput.value = "";
  state.user = null;
  state.sessionId = null;
  state.tailscaleAuth = false;
  state.tailscaleUser = null;
  state.mail.loaded = false;
  state.jobs.loaded = false;
  state.activity.loaded = false;
  state.chat.loaded = false;
  state.chat.conversationId = null;
  clearEl(ui.mailList);
  clearEl(ui.jobsRegistered);
  clearEl(ui.jobsRuns);
  clearEl(ui.approvalsList);
  clearEl(ui.auditList);
  clearEl(ui.convList);
  clearEl(ui.chatMessages);
  ui.activityBadge.hidden = true;
  updateHeaderAccountButton();
  closeTokenModal();
  openAuthOverlay("Signed out.");
  checkHealth();
}

// ---------- Health & System Status Modal ----------

function hasAuth() {
  return Boolean(state.user || getToken() || state.tailscaleAuth);
}

async function checkHealth() {
  try {
    const data = await apiFetch("/health", { skipAuthPrompt: true });
    state.health = data;
    if (data.authenticated && data.auth_method === "tailscale") {
      state.tailscaleAuth = true;
      state.tailscaleUser = data.auth_user || null;
      if (!getToken()) {
        ui.tokenBtn.textContent = "Tailscale";
        ui.tokenBtn.title = `Signed in via Tailscale (${state.tailscaleUser || "verified"})`;
      } else {
        ui.tokenBtn.textContent = "Token";
        ui.tokenBtn.title = "Bearer Token Settings";
      }
    } else if (!data.authenticated) {
      state.tailscaleAuth = false;
      state.tailscaleUser = null;
      ui.tokenBtn.textContent = "Token";
      ui.tokenBtn.title = "Bearer Token Settings";
    }
    const isOk = data.status === "ok" && data.ollama_reachable;
    ui.healthDot.className = `dot ${isOk ? "ok" : "degraded"}`;

    const models = data.loaded_models || [];
    if (models.length > 0) {
      const m = models[0];
      const vram = m.size_vram ? ` · ${formatBytes(m.size_vram)}` : "";
      ui.healthLabel.textContent = `${m.name}${vram}`;
    } else if (data.ollama_reachable) {
      ui.healthLabel.textContent = "Ollama ready";
    } else {
      ui.healthLabel.textContent = "Ollama off";
    }
    if (!ui.statusModal.hidden) {
      renderStatusModal();
    }
  } catch {
    state.health = null;
    ui.healthDot.className = "dot err";
    ui.healthLabel.textContent = "Offline";
  }
}

function renderStatusModal() {
  clearEl(ui.statusModalBody);
  const d = state.health;
  if (!d) {
    ui.statusModalBody.appendChild(
      el("div", { className: "empty-state", text: "Unable to reach /health." })
    );
    return;
  }

  const host = d.host || {};
  const mem = host.memory || null;
  const disk = host.disk || null;
  const q = d.queue_depth || null;
  const models = d.loaded_models || [];
  const modules = d.modules || [];

  const grid = el(
    "div",
    { className: "kv-grid" },
    el("div", { className: "kv-tile" }, el("div", { className: "kv-label", text: "Status" }), el("div", { className: "kv-value", text: d.status || "unknown" })),
    el("div", { className: "kv-tile" }, el("div", { className: "kv-label", text: "Uptime" }), el("div", { className: "kv-value", text: formatUptime(d.uptime_seconds) })),
    el("div", { className: "kv-tile" }, el("div", { className: "kv-label", text: "Ollama" }), el("div", { className: "kv-value", text: d.ollama_reachable ? "Reachable" : "Unreachable" })),
    q
      ? el(
          "div",
          { className: "kv-tile" },
          el("div", { className: "kv-label", text: "GPU Queue" }),
          el("div", { className: "kv-value", text: `flight ${q.in_flight} · hi ${q.high} · lo ${q.low}` })
        )
      : null,
    mem
      ? el(
          "div",
          { className: "kv-tile" },
          el("div", { className: "kv-label", text: "Host RAM" }),
          el("div", { className: "kv-value", text: `${mem.available_est_gb} GB free / ${mem.total_gb} GB` })
        )
      : null,
    disk
      ? el(
          "div",
          { className: "kv-tile" },
          el("div", { className: "kv-label", text: "Disk (/)" }),
          el("div", { className: "kv-value", text: `${disk.free_gb} GB free (${disk.used_percent}% used)` })
        )
      : null
  );
  ui.statusModalBody.appendChild(grid);

  // Loaded models
  const modelsCard = el("div", { className: "kv-tile" }, el("div", { className: "kv-label", text: "Loaded Models & VRAM" }));
  if (models.length === 0) {
    modelsCard.appendChild(el("div", { className: "kv-value muted", text: d.loaded_models ? "None currently loaded" : "Add Bearer token to inspect diagnostics" }));
  } else {
    for (const m of models) {
      modelsCard.appendChild(
        el("div", {
          className: "kv-value mono",
          text: `${m.name} — VRAM ${formatBytes(m.size_vram || m.size)}`,
        })
      );
    }
  }
  ui.statusModalBody.appendChild(modelsCard);

  if (modules.length > 0) {
    const modTile = el("div", { className: "kv-tile" }, el("div", { className: "kv-label", text: "Active Modules" }));
    modTile.appendChild(el("div", { className: "kv-value mono", text: modules.join(", ") }));
    ui.statusModalBody.appendChild(modTile);
  }
  if (host.hostname) {
    ui.statusModalBody.appendChild(
      el("div", { className: "muted mono", style: "font-size:11px;", text: `${host.hostname} · ${host.os} (${host.arch}, ${host.cpu_count} cores)` })
    );
  }
}

async function openStatusModal() {
  ui.statusModal.hidden = false;
  renderStatusModal();
  await checkHealth();
}

// ---------- Tab Navigation ----------

function switchTab(tab) {
  if (!TAB_TITLES[tab]) return;
  state.activeTab = tab;
  ui.viewHeading.textContent = TAB_TITLES[tab];

  for (const btn of document.querySelectorAll(".nav-item[data-tab]")) {
    const active = btn.dataset.tab === tab;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  }

  for (const key of Object.keys(TAB_TITLES)) {
    const panel = $(`view-${key}`);
    panel.hidden = key !== tab;
  }

  if (tab === "inbox" && !state.mail.loaded && hasAuth()) loadInbox();
  if (tab === "jobs" && hasAuth()) loadJobs();
  if (tab === "activity" && hasAuth()) loadActivity();
  if (tab === "chat" && hasAuth()) loadConversations();
}

// ---------- Tab 1: Inbox ----------

async function loadInbox() {
  if (!hasAuth()) {
    renderInboxEmpty("Token required", "Click Token in the header to connect to Atrium.");
    return;
  }
  try {
    const params = new URLSearchParams();
    params.set("limit", "150");
    if (state.mail.includeDismissed) params.set("include_dismissed", "true");
    if (state.mail.category) params.set("category", state.mail.category);
    if (state.mail.accountId) params.set("account_id", state.mail.accountId);
    if (state.mail.query.trim()) params.set("query", state.mail.query.trim());

    const summaryParams = new URLSearchParams();
    summaryParams.set("limit", "1");
    if (state.mail.includeDismissed) summaryParams.set("include_dismissed", "true");
    if (state.mail.accountId) summaryParams.set("account_id", state.mail.accountId);

    const [summary, itemsResp] = await Promise.all([
      apiFetch(`/v1/mail/summary?${summaryParams.toString()}`),
      apiFetch(`/v1/mail/items?${params.toString()}`),
    ]);

    state.mail.summary = summary;
    state.mail.items = itemsResp.items || [];
    state.mail.loaded = true;
    renderInbox();
  } catch (err) {
    renderInboxEmpty("Could not load Inbox", err.message);
  }
}

function renderInboxEmpty(title, subtitle) {
  clearEl(ui.mailList);
  ui.mailList.appendChild(
    el("div", { className: "empty-state" }, el("strong", { text: title }), el("span", { text: subtitle }))
  );
}

function renderInbox() {
  const summary = state.mail.summary;
  const accounts = (summary && summary.accounts) || [];
  const byCat = (summary && summary.by_category) || {};
  const total = summary ? summary.total || 0 : 0;

  // Account health strip + active filing mode pill
  clearEl(ui.accountStrip);
  if (summary && summary.filing_mode) {
    const modeLabel = {
      shadow: "Shadow (preview)",
      label_only: "Label Only",
      auto_file: "Auto-File",
    }[summary.filing_mode] || summary.filing_mode;
    ui.accountStrip.appendChild(
      el(
        "span",
        { className: "account-pill", title: "ATRIUM_MAIL_FILING_MODE" },
        el("span", { className: `dot ${summary.filing_mode === "auto_file" ? "ok" : summary.filing_mode === "label_only" ? "degraded" : ""}` }),
        el("span", { className: "account-pill-label", text: "Filing" }),
        el("span", { text: modeLabel })
      )
    );
  }
  for (const acct of accounts) {
    const hasErr = Boolean(acct.last_error);
    const pill = el(
      "button",
      {
        type: "button",
        className: `account-pill${hasErr ? " has-error" : ""}`,
        onClick: () => {
          if (!hasErr) return;
          state.mail.expandedAccountErrorId =
            state.mail.expandedAccountErrorId === acct.id ? null : acct.id;
          renderAccountErrorPanel(accounts);
        },
        title: hasErr ? "Tap to view sync error" : `${acct.email_address} (${acct.provider})`,
      },
      el("span", { className: `dot ${hasErr ? "err" : acct.last_synced_at ? "ok" : "degraded"}` }),
      el("span", { className: "account-pill-label", text: acct.label }),
      el("span", { text: hasErr ? "Error" : acct.last_synced_at ? relativeTime(acct.last_synced_at) : "Never" })
    );
    ui.accountStrip.appendChild(pill);
  }
  renderAccountErrorPanel(accounts);

  // Sync account dropdown options while preserving current selection
  const prevAcct = state.mail.accountId;
  clearEl(ui.mailAccountFilter);
  ui.mailAccountFilter.appendChild(el("option", { value: "", text: "All accounts" }));
  for (const acct of accounts) {
    ui.mailAccountFilter.appendChild(
      el("option", {
        value: acct.id,
        text: `${acct.label} (${acct.email_address})`,
        selected: acct.id === prevAcct,
      })
    );
  }

  // Category filter chips with live counts
  clearEl(ui.categoryChips);
  for (const cat of CATEGORIES) {
    const count = cat.key === "" ? total : Number(byCat[cat.key] || 0);
    const chip = el(
      "button",
      {
        type: "button",
        className: `chip ${cat.cls}${state.mail.category === cat.key ? " active" : ""}`,
        onClick: () => {
          state.mail.category = cat.key;
          loadInbox();
        },
      },
      el("span", { text: cat.label }),
      el("span", { className: "chip-count", text: String(count) })
    );
    ui.categoryChips.appendChild(chip);
  }

  // Bulk Dismiss bar when filtered to a specific category and showing undismissed
  const undismissedVisible = state.mail.items.filter((i) => !i.dismissed);
  if (state.mail.category && !state.mail.includeDismissed && undismissedVisible.length > 0) {
    const catMeta = CATEGORIES.find((c) => c.key === state.mail.category);
    const catLabel = catMeta ? catMeta.label : state.mail.category;
    const countForFilter = state.mail.accountId || state.mail.query.trim()
      ? undismissedVisible.length
      : Number(byCat[state.mail.category] || undismissedVisible.length);

    clearEl(ui.bulkBar);
    ui.bulkBar.appendChild(
      el("span", {
        text: `Showing ${undismissedVisible.length} undismissed ${catLabel} email${undismissedVisible.length === 1 ? "" : "s"}.`,
      })
    );
    ui.bulkBar.appendChild(
      el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        text: `Dismiss all ${countForFilter} ${catLabel}`,
        onClick: () => handleBulkDismiss(catLabel, countForFilter),
      })
    );
    ui.bulkBar.hidden = false;
  } else {
    ui.bulkBar.hidden = true;
  }

  // Triage cards (built strictly with safe DOM nodes via el() and textContent)
  clearEl(ui.mailList);
  if (state.mail.items.length === 0) {
    renderInboxEmpty(
      "Inbox is clear",
      state.mail.query.trim()
        ? "No emails matched your search."
        : "No triaged emails in this view."
    );
    return;
  }

  for (const item of state.mail.items) {
    ui.mailList.appendChild(buildMailCard(item));
  }
}

function renderAccountErrorPanel(accounts) {
  const errAcct = accounts.find((a) => a.id === state.mail.expandedAccountErrorId && a.last_error);
  if (!errAcct) {
    ui.accountErrorPanel.hidden = true;
    clearEl(ui.accountErrorPanel);
    return;
  }
  ui.accountErrorPanel.textContent = `${errAcct.label}: ${errAcct.last_error}`;
  ui.accountErrorPanel.hidden = false;
}

function buildFilingBadge(item) {
  const st = item.filing_status || "pending";
  if (st === "shadow") return el("span", { className: "badge", text: "Shadow" });
  if (st === "labeled") return el("span", { className: "badge badge-blue", text: "Labeled" });
  if (st === "filed") return el("span", { className: "badge badge-ok", text: "Filed" });
  if (st === "error") {
    return el("span", {
      className: "badge badge-err",
      text: "Filing Error",
      title: item.filing_error || "Filing failed",
    });
  }
  if (st === "pending_expiry") {
    const expiryMin = Number((state.mail.summary && state.mail.summary.otp_expiry_minutes) || 15);
    const recTs = Date.parse(item.received_at || item.triaged_at || "");
    if (!Number.isNaN(recTs)) {
      const remMin = Math.max(0, Math.ceil((recTs + expiryMin * 60000 - Date.now()) / 60000));
      return el("span", {
        className: "badge badge-warn",
        text: remMin > 0 ? `Expires in ${remMin}m` : "Expiry queued",
      });
    }
    return el("span", { className: "badge badge-warn", text: "OTP Timer" });
  }
  if (st === "skipped") return el("span", { className: "badge", text: "Local" });
  return null;
}

function buildMailCard(item) {
  const catKey = item.category || "needs_attention";
  const isExpanded = state.mail.expandedIds.has(item.id);
  const urg = Number(item.urgency || 1);
  const filingBadge = buildFilingBadge(item);
  const isRule = item.model_used === "rule" || Boolean(item.rule_id);
  const conf = item.confidence !== undefined && item.confidence !== null ? Number(item.confidence) : null;

  const metaTop = el(
    "div",
    { className: "mail-meta-top" },
    el("span", { className: `badge badge-urg-${Math.min(5, Math.max(1, urg))}`, text: `U${urg}` }),
    el("span", { className: "badge badge-cat", text: catKey.replaceAll("_", " ") }),
    filingBadge,
    isRule ? el("span", { className: "badge badge-mauve", text: "Rule" }) : null,
    !isRule && conf !== null && conf < 0.8
      ? el("span", { className: "badge badge-warn", text: `Low conf ${Math.round(conf * 100)}%` })
      : null,
    item.account_label ? el("span", { className: "badge badge-acct", text: item.account_label }) : null,
    item.dismissed ? el("span", { className: "badge", text: "Dismissed" }) : null,
    el("span", { className: "mail-time", text: relativeTime(item.received_at || item.triaged_at) })
  );

  const headerBtn = el(
    "button",
    {
      type: "button",
      className: "mail-card-header-btn",
      onClick: () => {
        if (state.mail.expandedIds.has(item.id)) state.mail.expandedIds.delete(item.id);
        else state.mail.expandedIds.add(item.id);
        renderInbox();
      },
    },
    el("div", { className: "mail-sender", text: item.sender || "(unknown sender)" }),
    el("h3", { className: "mail-subject", text: item.subject || "(no subject)" }),
    item.summary ? el("p", { className: "mail-summary", text: item.summary }) : null
  );

  const actionHint = item.action_hint
    ? el("div", { className: "mail-action-hint", text: `Next: ${item.action_hint}` })
    : null;

  const snippetBox = isExpanded
    ? el("p", { className: "mail-snippet", text: item.snippet || "(no snippet available)" })
    : null;

  const alwaysCheckbox = el("input", {
    type: "checkbox",
    checked: state.mail.alwaysSenderIds.has(item.id),
    onChange: (e) => {
      if (e.target.checked) state.mail.alwaysSenderIds.add(item.id);
      else state.mail.alwaysSenderIds.delete(item.id);
    },
  });
  const alwaysLabel = el(
    "label",
    { className: "always-sender-toggle", title: "Create a deterministic sender rule when recategorizing" },
    alwaysCheckbox,
    el("span", { text: "Always for sender" })
  );

  const recatSelect = el(
    "select",
    {
      className: "select",
      "aria-label": "Recategorize email locally",
      onChange: async (e) => {
        const nextCategory = e.target.value;
        if (nextCategory === catKey && !alwaysCheckbox.checked) return;
        const applyToSender = alwaysCheckbox.checked;
        e.target.disabled = true;
        try {
          const res = await apiFetch(`/v1/mail/items/${encodeURIComponent(item.id)}/category`, {
            method: "POST",
            body: { category: nextCategory, apply_to_sender: applyToSender },
          });
          state.mail.alwaysSenderIds.delete(item.id);
          if (res.rule) {
            toast(`Rule saved: ${res.rule.pattern} → ${nextCategory.replaceAll("_", " ")}.`, "ok");
          } else {
            toast(`Moved to ${nextCategory.replaceAll("_", " ")} (local).`, "ok");
          }
          await loadInbox();
          if (state.mail.sendersRulesOpen) await loadSendersAndRules();
        } catch (err) {
          toast(`Recategorize failed: ${err.message}`, "err");
          e.target.value = catKey;
          e.target.disabled = false;
        }
      },
    },
    EDITABLE_CATEGORIES.map((c) =>
      el("option", { value: c.key, text: c.label, selected: c.key === catKey })
    )
  );

  const draftBtn = catKey === "needs_attention"
    ? el("button", {
        type: "button",
        className: "btn btn-sm",
        text: "Draft Reply",
        onClick: () => openDraftModal(item),
      })
    : null;

  const toggleDismissBtn = el("button", {
    type: "button",
    className: `btn btn-sm${item.dismissed ? " btn-success" : ""}`,
    text: item.dismissed ? "Restore" : "Dismiss",
    onClick: async (e) => {
      e.target.disabled = true;
      const endpoint = item.dismissed ? "restore" : "dismiss";
      try {
        await apiFetch(`/v1/mail/items/${encodeURIComponent(item.id)}/${endpoint}`, {
          method: "POST",
        });
        toast(item.dismissed ? "Restored to inbox." : "Dismissed.", "ok");
        await loadInbox();
      } catch (err) {
        toast(`Failed: ${err.message}`, "err");
        e.target.disabled = false;
      }
    },
  });

  const expandHintBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    text: isExpanded ? "Hide snippet" : "Snippet",
    onClick: () => {
      if (state.mail.expandedIds.has(item.id)) state.mail.expandedIds.delete(item.id);
      else state.mail.expandedIds.add(item.id);
      renderInbox();
    },
  });

  return el(
    "article",
    { className: `mail-card cat-${catKey}${item.dismissed ? " dismissed" : ""}` },
    metaTop,
    headerBtn,
    actionHint,
    snippetBox,
    el(
      "div",
      { className: "mail-card-actions" },
      recatSelect,
      alwaysLabel,
      draftBtn,
      expandHintBtn,
      el("span", { className: "spacer" }),
      toggleDismissBtn
    )
  );
}

// ---------- Senders & Rules Panel ----------

async function toggleSendersRules() {
  state.mail.sendersRulesOpen = !state.mail.sendersRulesOpen;
  ui.sendersRulesPanel.hidden = !state.mail.sendersRulesOpen;
  ui.sendersRulesBtn.setAttribute("aria-expanded", state.mail.sendersRulesOpen ? "true" : "false");
  if (state.mail.sendersRulesOpen) {
    await loadSendersAndRules();
  }
}

async function loadSendersAndRules() {
  if (!hasAuth()) return;
  try {
    const [sendersResp, rulesResp] = await Promise.all([
      apiFetch("/v1/mail/senders?category=noise&limit=30"),
      apiFetch("/v1/mail/rules"),
    ]);
    state.mail.senders = sendersResp.senders || [];
    state.mail.rules = rulesResp.rules || [];
    renderSendersAndRules();
  } catch (err) {
    toast(`Could not load senders/rules: ${err.message}`, "err");
  }
}

function renderSendersAndRules() {
  clearEl(ui.noisySendersList);
  if (state.mail.senders.length === 0) {
    ui.noisySendersList.appendChild(
      el("div", { className: "muted", style: "font-size:12px;", text: "No noisy senders yet." })
    );
  } else {
    for (const s of state.mail.senders) {
      const safeUnsub =
        typeof s.unsubscribe_url === "string" && s.unsubscribe_url.toLowerCase().startsWith("https://")
          ? s.unsubscribe_url
          : null;
      const unsubLink = safeUnsub
        ? el("a", {
            className: "btn btn-ghost btn-sm link-btn",
            href: safeUnsub,
            target: "_blank",
            rel: "noopener noreferrer",
            text: "Unsubscribe",
          })
        : null;

      const silenceBtn = s.has_rule
        ? el("span", { className: "badge badge-ok", text: `Rule: ${s.rule_category}` })
        : el("button", {
            type: "button",
            className: "btn btn-danger btn-sm",
            text: "Silence Forever",
            onClick: async (e) => {
              e.target.disabled = true;
              try {
                await apiFetch("/v1/mail/rules", {
                  method: "POST",
                  body: {
                    match_type: "sender_email",
                    pattern: s.sender_email,
                    category: "noise",
                    source: "pwa",
                  },
                });
                toast(`Silenced ${s.sender_email}.`, "ok");
                await loadSendersAndRules();
              } catch (err) {
                toast(`Failed: ${err.message}`, "err");
                e.target.disabled = false;
              }
            },
          });

      ui.noisySendersList.appendChild(
        el(
          "div",
          { className: "sr-row" },
          el(
            "div",
            { className: "sr-row-main" },
            el("div", { className: "sr-row-title", text: s.sender_email }),
            el(
              "div",
              { className: "sr-row-meta" },
              el("span", { text: `${s.count} email${s.count === 1 ? "" : "s"}` }),
              s.last_seen_at ? el("span", { text: `· ${relativeTime(s.last_seen_at)}` }) : null
            )
          ),
          el("div", { className: "sr-row-actions" }, unsubLink, silenceBtn)
        )
      );
    }
  }

  clearEl(ui.mailRulesList);
  if (state.mail.rules.length === 0) {
    ui.mailRulesList.appendChild(
      el("div", { className: "muted", style: "font-size:12px;", text: "No rules configured yet." })
    );
  } else {
    for (const r of state.mail.rules) {
      ui.mailRulesList.appendChild(
        el(
          "div",
          { className: "sr-row" },
          el(
            "div",
            { className: "sr-row-main" },
            el("div", { className: "sr-row-title mono", text: r.pattern }),
            el(
              "div",
              { className: "sr-row-meta" },
              el("span", { className: "badge", text: r.match_type.replaceAll("_", " ") }),
              el("span", { className: `badge badge-cat cat-${r.category}`, text: r.category.replaceAll("_", " ") }),
              el("span", { text: `${r.hit_count} hit${r.hit_count === 1 ? "" : "s"}` })
            )
          ),
          el(
            "div",
            { className: "sr-row-actions" },
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Delete",
              onClick: async (e) => {
                e.target.disabled = true;
                try {
                  await apiFetch(`/v1/mail/rules/${encodeURIComponent(r.id)}`, {
                    method: "DELETE",
                  });
                  toast(`Deleted rule for ${r.pattern}.`, "ok");
                  await loadSendersAndRules();
                } catch (err) {
                  toast(`Delete failed: ${err.message}`, "err");
                  e.target.disabled = false;
                }
              },
            })
          )
        )
      );
    }
  }
}

// ---------- Draft Reply Modal ----------

function syncDraftModalControls() {
  const hasDraft = Boolean(state.draft.current);
  ui.draftSaveLocalBtn.disabled = !hasDraft;
  ui.draftPushBtn.disabled = !hasDraft;
  clearEl(ui.draftStatusRow);
  if (!hasDraft) {
    ui.draftStatusRow.hidden = true;
    return;
  }
  const d = state.draft.current;
  ui.draftStatusRow.hidden = false;
  ui.draftStatusRow.appendChild(
    el("span", {
      className: `badge ${d.status === "pushed" ? "badge-ok" : d.status === "failed" ? "badge-err" : "badge-blue"}`,
      text: `Status: ${d.status}`,
    })
  );
  if (d.model_used) {
    ui.draftStatusRow.appendChild(el("span", { className: "badge", text: d.model_used }));
  }
  if (d.error) {
    ui.draftStatusRow.appendChild(el("span", { className: "badge badge-err", text: d.error }));
  }
}

async function openDraftModal(item) {
  state.draft.item = item;
  state.draft.current = null;
  ui.draftInstructions.value = "";
  ui.draftToInput.value = item.sender_email || item.sender || "";
  const subj = item.subject || "(no subject)";
  ui.draftSubjectInput.value = subj.toLowerCase().startsWith("re:") ? subj : `Re: ${subj}`;
  ui.draftBodyInput.value = "";
  clearEl(ui.draftContext);
  ui.draftContext.appendChild(el("div", { className: "kv-label", text: "Replying to" }));
  ui.draftContext.appendChild(el("div", { className: "kv-value", text: subj }));
  ui.draftContext.appendChild(el("div", { className: "muted", style: "font-size:12px;", text: item.sender || "" }));
  syncDraftModalControls();
  ui.draftModal.hidden = false;

  try {
    const resp = await apiFetch(`/v1/mail/drafts?item_id=${encodeURIComponent(item.id)}&limit=1`);
    const latest = (resp.drafts || [])[0];
    if (latest && state.draft.item && state.draft.item.id === item.id) {
      state.draft.current = latest;
      ui.draftToInput.value = latest.to_address || ui.draftToInput.value;
      ui.draftSubjectInput.value = latest.subject || ui.draftSubjectInput.value;
      ui.draftBodyInput.value = latest.body_text || "";
      syncDraftModalControls();
    }
  } catch {
    // Non-fatal: user can generate a fresh draft.
  }
}

async function generateDraftForModal() {
  if (!state.draft.item) return;
  ui.draftGenerateBtn.disabled = true;
  ui.draftGenerateBtn.textContent = "Drafting…";
  try {
    const resp = await apiFetch(`/v1/mail/items/${encodeURIComponent(state.draft.item.id)}/draft`, {
      method: "POST",
      body: { instructions: ui.draftInstructions.value.trim() || null },
    });
    const d = resp.draft;
    state.draft.current = d;
    ui.draftToInput.value = d.to_address || "";
    ui.draftSubjectInput.value = d.subject || "";
    ui.draftBodyInput.value = d.body_text || "";
    syncDraftModalControls();
    toast("Draft generated locally.", "ok");
  } catch (err) {
    toast(`Draft generation failed: ${err.message}`, "err");
  } finally {
    ui.draftGenerateBtn.disabled = false;
    ui.draftGenerateBtn.textContent = "Generate";
  }
}

async function saveDraftEdits() {
  if (!state.draft.current) return null;
  const resp = await apiFetch(`/v1/mail/drafts/${encodeURIComponent(state.draft.current.id)}`, {
    method: "PATCH",
    body: {
      to_address: ui.draftToInput.value.trim(),
      subject: ui.draftSubjectInput.value.trim(),
      body_text: ui.draftBodyInput.value,
    },
  });
  state.draft.current = resp.draft;
  syncDraftModalControls();
  return resp.draft;
}

async function pushDraftToMail() {
  if (!state.draft.current) return;
  ui.draftPushBtn.disabled = true;
  ui.draftPushBtn.textContent = "Saving…";
  try {
    await saveDraftEdits();
    const resp = await apiFetch(`/v1/mail/drafts/${encodeURIComponent(state.draft.current.id)}/push`, {
      method: "POST",
    });
    state.draft.current = resp.draft;
    syncDraftModalControls();
    toast("Saved to Mail Drafts (not sent).", "ok");
  } catch (err) {
    toast(`Save to Drafts failed: ${err.message}`, "err");
    try {
      const check = await apiFetch(`/v1/mail/drafts?item_id=${encodeURIComponent(state.draft.item.id)}&limit=1`);
      if (check.drafts && check.drafts[0]) {
        state.draft.current = check.drafts[0];
        syncDraftModalControls();
      }
    } catch {
      // Ignore refresh error
    }
  } finally {
    ui.draftPushBtn.textContent = "Save to Mail Drafts";
    syncDraftModalControls();
  }
}

async function handleBulkDismiss(catLabel, countForFilter) {
  const scopeDesc = state.mail.accountId ? " in the selected account" : " across all accounts";
  const confirmed = await openConfirm({
    title: `Dismiss all ${catLabel}?`,
    message: `This will mark ${countForFilter} undismissed ${catLabel} email${countForFilter === 1 ? "" : "s"}${scopeDesc} as dismissed locally in SQLite. External mail servers are never modified.`,
    confirmLabel: `Dismiss ${countForFilter}`,
    danger: true,
  });
  if (!confirmed) return;

  try {
    const payload = { category: state.mail.category };
    if (state.mail.accountId) payload.account_id = state.mail.accountId;
    if (state.mail.query.trim()) {
      payload.item_ids = state.mail.items.filter((i) => !i.dismissed).map((i) => i.id);
    }
    const res = await apiFetch("/v1/mail/items/bulk-dismiss", {
      method: "POST",
      body: payload,
    });
    toast(`Dismissed ${res.dismissed_count} email${res.dismissed_count === 1 ? "" : "s"}.`, "ok");
    await loadInbox();
  } catch (err) {
    toast(`Bulk dismiss failed: ${err.message}`, "err");
  }
}

async function triggerMailSync() {
  ui.syncNowBtn.disabled = true;
  ui.syncNowBtn.textContent = "Syncing…";
  try {
    const res = await apiFetch("/v1/mail/sync", { method: "POST" });
    state.mail.syncingJobId = res.job_id;
    toast("Mail sync queued.", "ok");
    pollSyncJob(res.job_id);
  } catch (err) {
    if (err.status === 409) {
      toast("Mail sync is already running.", "warn");
    } else {
      toast(`Sync failed: ${err.message}`, "err");
    }
    ui.syncNowBtn.disabled = false;
    ui.syncNowBtn.textContent = "Sync Now";
  }
}

function pollSyncJob(jobId) {
  if (state.mail.syncPollTimer) clearTimeout(state.mail.syncPollTimer);
  const tick = async () => {
    try {
      const data = await apiFetch(`/v1/jobs/runs/${encodeURIComponent(jobId)}`);
      const run = data.run;
      if (run && (run.status === "queued" || run.status === "running")) {
        state.mail.syncPollTimer = setTimeout(tick, 2000);
        return;
      }
      state.mail.syncingJobId = null;
      ui.syncNowBtn.disabled = false;
      ui.syncNowBtn.textContent = "Sync Now";
      if (run && run.status === "succeeded") {
        toast("Mail sync complete.", "ok");
      } else if (run && run.status === "failed") {
        toast(`Mail sync failed: ${run.error || "unknown error"}`, "err");
      }
      await loadInbox();
      if (state.activeTab === "jobs") await loadJobs();
    } catch {
      state.mail.syncingJobId = null;
      ui.syncNowBtn.disabled = false;
      ui.syncNowBtn.textContent = "Sync Now";
    }
  };
  state.mail.syncPollTimer = setTimeout(tick, 1200);
}

// ---------- Tab 2: Jobs ----------

async function loadJobs() {
  if (!hasAuth()) return;
  try {
    const [regResp, runsResp] = await Promise.all([
      apiFetch("/v1/jobs"),
      apiFetch("/v1/jobs/runs?limit=50"),
    ]);
    state.jobs.registered = regResp.jobs || [];
    state.jobs.runs = runsResp.runs || [];
    state.jobs.loaded = true;
    renderJobs();
    scheduleJobsPollIfNeeded();
  } catch (err) {
    toast(`Could not load jobs: ${err.message}`, "err");
  }
}

function scheduleJobsPollIfNeeded() {
  if (state.jobs.pollTimer) {
    clearTimeout(state.jobs.pollTimer);
    state.jobs.pollTimer = null;
  }
  const hasActive = state.jobs.runs.some(
    (r) => r.status === "queued" || r.status === "running"
  );
  ui.jobsPollNote.textContent = hasActive ? "Auto-refreshing…" : "";
  if (hasActive && state.activeTab === "jobs") {
    state.jobs.pollTimer = setTimeout(loadJobs, 2500);
  }
}

function statusBadgeClass(status) {
  if (status === "succeeded" || status === "approved" || status === "ok") return "badge-ok";
  if (status === "failed" || status === "rejected" || status === "error" || status === "denied") return "badge-err";
  if (status === "running" || status === "queued" || status === "pending") return "badge-warn";
  return "";
}

function renderJobs() {
  clearEl(ui.jobsRegistered);
  if (state.jobs.registered.length === 0) {
    ui.jobsRegistered.appendChild(el("div", { className: "empty-state", text: "No registered jobs." }));
  } else {
    for (const jd of state.jobs.registered) {
      const card = el(
        "article",
        { className: "job-card" },
        el(
          "div",
          { className: "job-card-head" },
          el(
            "div",
            { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" },
            el("span", { className: "job-name", text: jd.full_name }),
            el("span", { className: "badge badge-blue", text: formatInterval(jd.interval_seconds) }),
            jd.running ? el("span", { className: "badge badge-warn", text: "Running" }) : null
          ),
          el("button", {
            type: "button",
            className: "btn btn-primary btn-sm",
            disabled: Boolean(jd.running),
            text: jd.running ? "Running…" : "Run Now",
            onClick: async (e) => {
              e.target.disabled = true;
              try {
                await apiFetch(`/v1/jobs/${encodeURIComponent(jd.full_name)}/run`, {
                  method: "POST",
                });
                toast(`Queued ${jd.full_name}.`, "ok");
                await loadJobs();
              } catch (err) {
                if (err.status === 409) toast(`${jd.full_name} is already running.`, "warn");
                else toast(`Failed: ${err.message}`, "err");
                e.target.disabled = false;
              }
            },
          })
        ),
        jd.description ? el("p", { className: "job-desc", text: jd.description }) : null
      );
      ui.jobsRegistered.appendChild(card);
    }
  }

  clearEl(ui.jobsRuns);
  if (state.jobs.runs.length === 0) {
    ui.jobsRuns.appendChild(el("div", { className: "empty-state", text: "No job runs yet." }));
    return;
  }

  for (const run of state.jobs.runs) {
    const label = run.module && run.name ? `${run.module}.${run.name}` : run.id;
    const detailsEl =
      run.result !== null && run.result !== undefined
        ? el(
            "details",
            { className: "json-details" },
            el("summary", { text: "Result JSON" }),
            el("pre", { className: "json-pre", text: JSON.stringify(run.result, null, 2) })
          )
        : null;
    const errorEl = run.error
      ? el(
          "details",
          { className: "json-details", open: true },
          el("summary", { text: "Error" }),
          el("pre", { className: "json-pre", text: String(run.error) })
        )
      : null;

    ui.jobsRuns.appendChild(
      el(
        "article",
        { className: "job-card" },
        el(
          "div",
          { className: "job-card-head" },
          el(
            "div",
            { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" },
            el("span", { className: "job-name", text: label }),
            el("span", { className: `badge ${statusBadgeClass(run.status)}`, text: run.status })
          ),
          el("span", {
            className: "muted mono",
            style: "font-size:12px;",
            text: `${formatDuration(run.started_at, run.finished_at)} · ${relativeTime(run.created_at)}`,
          })
        ),
        errorEl,
        detailsEl
      )
    );
  }
}

// ---------- Tab 3: Activity (Approvals & Audit Log) ----------

async function refreshPendingBadge() {
  if (!hasAuth()) return;
  try {
    const data = await apiFetch("/v1/approvals?status=pending&limit=50", { skipAuthPrompt: true });
    const count = (data.approvals || []).length;
    ui.activityBadge.textContent = String(count);
    ui.activityBadge.hidden = count === 0;
  } catch {
    // non-fatal
  }
}

async function loadActivity() {
  if (!hasAuth()) return;
  try {
    const [approvalsResp, auditResp] = await Promise.all([
      apiFetch("/v1/approvals?limit=50"),
      apiFetch("/v1/audit?limit=100"),
    ]);
    state.activity.approvals = approvalsResp.approvals || [];
    state.activity.audit = auditResp.entries || [];
    state.activity.loaded = true;
    const pendingCount = state.activity.approvals.filter((a) => a.status === "pending").length;
    ui.activityBadge.textContent = String(pendingCount);
    ui.activityBadge.hidden = pendingCount === 0;
    renderActivity();
  } catch (err) {
    toast(`Could not load activity: ${err.message}`, "err");
  }
}

function matchesAuditFilter(entry, filter) {
  if (filter === "all") return true;
  const actor = String(entry.actor || "").toLowerCase();
  const mod = String(entry.module || "").toLowerCase();
  if (filter === "mcp") return actor.startsWith("mcp");
  if (filter === "scheduler") return actor.startsWith("scheduler");
  if (filter === "chat") return actor.startsWith("chat") || mod === "chat";
  if (filter === "mail") return mod === "mail";
  return true;
}

function renderActivity() {
  // Pending approvals
  clearEl(ui.approvalsList);
  const pending = state.activity.approvals.filter((a) => a.status === "pending");
  if (pending.length === 0) {
    ui.approvalsList.appendChild(
      el("div", { className: "empty-state", text: "No pending approvals." })
    );
  } else {
    for (const ap of pending) {
      const noteInput = el("input", {
        type: "text",
        className: "input",
        placeholder: "Optional decision note…",
      });
      const decide = async (action, btn) => {
        btn.disabled = true;
        try {
          await apiFetch(`/v1/approvals/${encodeURIComponent(ap.id)}/${action}`, {
            method: "POST",
            body: {
              decided_by: "pwa",
              note: noteInput.value.trim() || null,
            },
          });
          toast(`Approval ${action}d.`, "ok");
          await loadActivity();
        } catch (err) {
          toast(`Failed: ${err.message}`, "err");
          btn.disabled = false;
        }
      };

      const approveBtn = el("button", { type: "button", className: "btn btn-success btn-sm", text: "Approve" });
      const rejectBtn = el("button", { type: "button", className: "btn btn-danger btn-sm", text: "Reject" });
      approveBtn.addEventListener("click", () => decide("approve", approveBtn));
      rejectBtn.addEventListener("click", () => decide("reject", rejectBtn));

      ui.approvalsList.appendChild(
        el(
          "article",
          { className: "approval-card" },
          el(
            "div",
            { className: "job-card-head" },
            el("span", { className: "job-name", text: ap.action || ap.tool_name || ap.id }),
            el("span", { className: "badge badge-warn", text: "pending" })
          ),
          ap.summary ? el("p", { className: "job-desc", text: ap.summary }) : null,
          ap.payload
            ? el(
                "details",
                { className: "json-details" },
                el("summary", { text: "Payload JSON" }),
                el("pre", { className: "json-pre", text: JSON.stringify(ap.payload, null, 2) })
              )
            : null,
          el("div", { className: "approval-actions" }, noteInput, approveBtn, rejectBtn)
        )
      );
    }
  }

  // Audit filter chips
  clearEl(ui.auditFilterChips);
  for (const f of AUDIT_FILTERS) {
    ui.auditFilterChips.appendChild(
      el("button", {
        type: "button",
        className: `chip cat-deliveries${state.activity.filter === f.key ? " active" : ""}`,
        text: f.label,
        onClick: () => {
          state.activity.filter = f.key;
          renderActivity();
        },
      })
    );
  }

  // Audit log rows
  clearEl(ui.auditList);
  const filtered = state.activity.audit.filter((e) =>
    matchesAuditFilter(e, state.activity.filter)
  );
  if (filtered.length === 0) {
    ui.auditList.appendChild(
      el("div", { className: "empty-state", text: "No audit entries for this filter." })
    );
    return;
  }

  for (const entry of filtered) {
    const detailBlock =
      entry.detail !== null && entry.detail !== undefined
        ? el(
            "details",
            { className: "json-details" },
            el("summary", { text: "Detail JSON" }),
            el("pre", { className: "json-pre", text: JSON.stringify(entry.detail, null, 2) })
          )
        : null;

    ui.auditList.appendChild(
      el(
        "article",
        { className: "audit-row" },
        el(
          "div",
          { className: "job-card-head" },
          el(
            "div",
            { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap;" },
            el("span", { className: "badge badge-mauve", text: entry.actor || "system" }),
            entry.module ? el("span", { className: "badge badge-blue", text: entry.module }) : null,
            el("span", { className: "mono", style: "font-weight:600;font-size:12px;", text: entry.action }),
            el("span", { className: `badge ${statusBadgeClass(entry.status)}`, text: entry.status || "ok" })
          ),
          el("span", { className: "muted", style: "font-size:12px;", text: relativeTime(entry.created_at) })
        ),
        entry.target_id
          ? el("div", { className: "muted mono", style: "font-size:11px;", text: `${entry.target_type || "target"}: ${entry.target_id}` })
          : null,
        detailBlock
      )
    );
  }
}

// ---------- Tab 4: Chat ----------

function openDrawer() {
  ui.convDrawer.classList.add("open");
  ui.drawerScrim.hidden = false;
}

function closeDrawer() {
  ui.convDrawer.classList.remove("open");
  ui.drawerScrim.hidden = true;
}

async function loadConversations() {
  if (!hasAuth()) return;
  try {
    const data = await apiFetch("/v1/conversations?limit=50");
    state.chat.conversations = data.conversations || [];
    state.chat.loaded = true;
    renderConversationList();
  } catch (err) {
    toast(`Could not load conversations: ${err.message}`, "err");
  }
}

function renderConversationList() {
  clearEl(ui.convList);
  if (state.chat.conversations.length === 0) {
    ui.convList.appendChild(
      el("div", { className: "muted", style: "padding:12px;font-size:12px;", text: "No saved conversations yet." })
    );
    return;
  }

  for (const conv of state.chat.conversations) {
    const active = conv.id === state.chat.conversationId;
    ui.convList.appendChild(
      el(
        "div",
        { className: `conv-item${active ? " active" : ""}` },
        el(
          "button",
          {
            type: "button",
            className: "conv-select-btn",
            onClick: () => selectConversation(conv.id),
          },
          el("span", { className: "conv-title", text: conv.title || "Untitled" }),
          el("span", {
            className: "conv-meta",
            text: `${conv.message_count || 0} msgs · ${relativeTime(conv.updated_at)}`,
          })
        ),
        el("button", {
          type: "button",
          className: "conv-del-btn",
          title: "Delete conversation",
          "aria-label": "Delete conversation",
          text: "\u2715",
          onClick: (e) => {
            e.stopPropagation();
            deleteConversation(conv);
          },
        })
      )
    );
  }
}

function startNewChat() {
  state.chat.conversationId = null;
  ui.chatTitleLabel.textContent = "New conversation";
  clearEl(ui.chatMessages);
  ui.chatMessages.appendChild(
    el("div", { className: "empty-state" }, el("strong", { text: "Ask Atrium anything" }), el("span", { text: "Uses your local Ollama model with MCP/Atrium tools." }))
  );
  renderConversationList();
  closeDrawer();
  ui.chatInput.focus();
}

async function selectConversation(convId) {
  try {
    const data = await apiFetch(`/v1/conversations/${encodeURIComponent(convId)}`);
    state.chat.conversationId = convId;
    ui.chatTitleLabel.textContent = (data.conversation && data.conversation.title) || "Conversation";
    clearEl(ui.chatMessages);

    const msgs = data.messages || [];
    for (const m of msgs) {
      if (m.role === "system") continue;
      if (m.role === "user") {
        appendChatBubble("user", m.content || "");
      } else if (m.role === "assistant") {
        if (m.content) appendAssistantBubble(m.content);
        if (Array.isArray(m.tool_calls)) {
          for (const tc of m.tool_calls) {
            const fn = tc.function || {};
            appendToolCard(`→ ${fn.name || "tool"}`, fn.arguments || "{}");
          }
        }
      } else if (m.role === "tool") {
        const meta = m.meta || {};
        const dur = meta.duration_ms !== undefined ? `, ${meta.duration_ms}ms` : "";
        const st = meta.status ? ` [${meta.status}${dur}]` : "";
        let pretty = m.content || "";
        try {
          pretty = JSON.stringify(JSON.parse(pretty), null, 2);
        } catch {
          // leave raw text
        }
        appendToolCard(`← ${m.tool_name || "tool"}${st}`, pretty);
      }
    }
    ui.chatMessages.scrollTop = ui.chatMessages.scrollHeight;
    renderConversationList();
    closeDrawer();
  } catch (err) {
    toast(`Could not open conversation: ${err.message}`, "err");
  }
}

async function deleteConversation(conv) {
  const confirmed = await openConfirm({
    title: "Delete conversation?",
    message: `Permanently delete "${conv.title || "Untitled"}"?`,
    confirmLabel: "Delete",
    danger: true,
  });
  if (!confirmed) return;

  try {
    await apiFetch(`/v1/conversations/${encodeURIComponent(conv.id)}`, { method: "DELETE" });
    if (state.chat.conversationId === conv.id) {
      startNewChat();
    }
    await loadConversations();
    toast("Conversation deleted.", "ok");
  } catch (err) {
    toast(`Delete failed: ${err.message}`, "err");
  }
}

function removeChatEmptyState() {
  const empty = ui.chatMessages.querySelector(".empty-state");
  if (empty) empty.remove();
}

function appendChatBubble(cls, text) {
  removeChatEmptyState();
  const node = el("div", { className: `msg ${cls}`, text });
  ui.chatMessages.appendChild(node);
  ui.chatMessages.scrollTop = ui.chatMessages.scrollHeight;
  return node;
}

function appendAssistantBubble(markdownText) {
  removeChatEmptyState();
  const node = el("div", { className: "msg assistant" });
  node.appendChild(renderMarkdown(markdownText));
  ui.chatMessages.appendChild(node);
  ui.chatMessages.scrollTop = ui.chatMessages.scrollHeight;
  return node;
}

function appendToolCard(summaryText, bodyText) {
  removeChatEmptyState();
  const details = el(
    "details",
    { className: "tool-card" },
    el("summary", { text: summaryText }),
    el("pre", { className: "json-pre", text: bodyText })
  );
  ui.chatMessages.appendChild(details);
  ui.chatMessages.scrollTop = ui.chatMessages.scrollHeight;
  return details;
}

async function handleChatSubmit(event) {
  event.preventDefault();
  if (state.chat.streaming) return;
  const text = ui.chatInput.value.trim();
  if (!text) return;
  if (!hasAuth()) {
    openTokenModal("Enter your Atrium Bearer token to start chatting.");
    return;
  }

  ui.chatInput.value = "";
  ui.chatInput.style.height = "auto";
  ui.chatSendBtn.disabled = true;
  state.chat.streaming = true;
  appendChatBubble("user", text);

  let assistantNode = null;
  let assistantBuffer = "";

  try {
    const res = await apiFetch("/v1/chat", {
      method: "POST",
      body: {
        conversation_id: state.chat.conversationId,
        message: text,
        enable_tools: true,
      },
      stream: true,
    });

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() || "";

      for (const frame of frames) {
        let eventName = "message";
        const dataLines = [];
        for (const line of frame.split(/\r?\n/)) {
          if (line.startsWith("event:")) eventName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
        }
        if (!dataLines.length) continue;

        const payload = JSON.parse(dataLines.join("\n"));
        if (payload.conversation_id && !state.chat.conversationId) {
          state.chat.conversationId = payload.conversation_id;
          ui.chatTitleLabel.textContent = text.slice(0, 60);
        }

        if (eventName === "delta") {
          if (!assistantNode) {
            assistantBuffer = "";
            assistantNode = appendAssistantBubble("");
          }
          assistantBuffer += payload.content || "";
          assistantNode.replaceChildren(renderMarkdown(assistantBuffer));
          ui.chatMessages.scrollTop = ui.chatMessages.scrollHeight;
        } else if (eventName === "tool_call") {
          assistantNode = null;
          assistantBuffer = "";
          appendToolCard(
            `→ ${payload.name}`,
            JSON.stringify(payload.arguments || {}, null, 2)
          );
        } else if (eventName === "tool_result") {
          appendToolCard(
            `← ${payload.name} [${payload.status}, ${payload.duration_ms}ms]`,
            JSON.stringify(payload.result, null, 2)
          );
        } else if (eventName === "error") {
          appendChatBubble("error", `${payload.code}: ${payload.message}`);
        }
      }
    }
  } catch (err) {
    appendChatBubble("error", `Stream error: ${err.message}`);
  } finally {
    state.chat.streaming = false;
    ui.chatSendBtn.disabled = false;
    checkHealth();
    loadConversations();
  }
}

// ---------- Wiring & Bootstrap ----------

async function refreshAll() {
  await Promise.all([checkHealth(), refreshPendingBadge()]);
  if (hasAuth()) {
    await loadInbox();
    if (state.activeTab === "jobs") await loadJobs();
    if (state.activeTab === "activity") await loadActivity();
    if (state.activeTab === "chat") await loadConversations();
  }
}

function bindEvents() {
  setUnauthorizedHandler((msg) => openAuthOverlay(msg));

  for (const btn of document.querySelectorAll(".nav-item[data-tab]")) {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  }

  ui.themeBtn.addEventListener("click", cycleTheme);
  ui.tokenBtn.addEventListener("click", () => openTokenModal());
  ui.tokenModalClose.addEventListener("click", closeTokenModal);
  ui.accountDoneBtn.addEventListener("click", closeTokenModal);
  ui.tokenSaveBtn.addEventListener("click", () => saveTokenAndRefresh());
  ui.tokenClearBtn.addEventListener("click", clearTokenAndSignOut);
  ui.addPasskeyBtn.addEventListener("click", handleAddPasskey);
  ui.createPatBtn.addEventListener("click", handleCreatePat);
  ui.adminCreateInviteBtn.addEventListener("click", () => handleAdminCreateInvite());
  ui.passkeyLoginBtn.addEventListener("click", handlePasskeyLogin);
  ui.toggleLegacyTokenBtn.addEventListener("click", () => {
    ui.legacyTokenBox.hidden = !ui.legacyTokenBox.hidden;
  });
  ui.loginTokenSaveBtn.addEventListener("click", () => saveTokenAndRefresh(ui.loginTokenInput.value));
  ui.inviteCreatePasskeyBtn.addEventListener("click", handleInviteCreatePasskey);
  ui.inviteCancelBtn.addEventListener("click", () => {
    state.inviteToken = null;
    history.replaceState(null, "", window.location.pathname);
    openAuthOverlay();
  });
  ui.tokenInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") saveTokenAndRefresh();
  });

  ui.healthPill.addEventListener("click", openStatusModal);
  ui.statusModalClose.addEventListener("click", () => { ui.statusModal.hidden = true; });
  ui.statusDoneBtn.addEventListener("click", () => { ui.statusModal.hidden = true; });
  ui.statusRefreshBtn.addEventListener("click", checkHealth);

  ui.confirmModalClose.addEventListener("click", () => closeConfirm(false));
  ui.confirmCancelBtn.addEventListener("click", () => closeConfirm(false));
  ui.confirmOkBtn.addEventListener("click", () => closeConfirm(true));

  for (const backdrop of [ui.tokenModal, ui.statusModal, ui.draftModal, ui.confirmModal]) {
    backdrop.addEventListener("click", (e) => {
      if (e.target !== backdrop) return;
      if (backdrop === ui.confirmModal) closeConfirm(false);
      else backdrop.hidden = true;
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!ui.confirmModal.hidden) closeConfirm(false);
    else if (!ui.draftModal.hidden) ui.draftModal.hidden = true;
    else if (!ui.tokenModal.hidden) closeTokenModal();
    else if (!ui.statusModal.hidden) ui.statusModal.hidden = true;
    else closeDrawer();
  });

  // Draft Reply Modal controls
  ui.draftModalClose.addEventListener("click", () => { ui.draftModal.hidden = true; });
  ui.draftCancelBtn.addEventListener("click", () => { ui.draftModal.hidden = true; });
  ui.draftGenerateBtn.addEventListener("click", generateDraftForModal);
  ui.draftSaveLocalBtn.addEventListener("click", async () => {
    try {
      await saveDraftEdits();
      toast("Draft saved locally.", "ok");
    } catch (err) {
      toast(`Save failed: ${err.message}`, "err");
    }
  });
  ui.draftPushBtn.addEventListener("click", pushDraftToMail);

  // Inbox controls
  ui.mailSearch.addEventListener("input", (e) => {
    state.mail.query = e.target.value;
    if (state.mail.searchTimer) clearTimeout(state.mail.searchTimer);
    state.mail.searchTimer = setTimeout(loadInbox, 250);
  });
  ui.mailAccountFilter.addEventListener("change", (e) => {
    state.mail.accountId = e.target.value;
    loadInbox();
  });
  ui.mailShowDismissed.addEventListener("change", (e) => {
    state.mail.includeDismissed = e.target.checked;
    loadInbox();
  });
  ui.sendersRulesBtn.addEventListener("click", toggleSendersRules);
  ui.srRefreshBtn.addEventListener("click", loadSendersAndRules);
  ui.syncNowBtn.addEventListener("click", triggerMailSync);

  // Jobs & Activity controls
  ui.jobsRefreshBtn.addEventListener("click", loadJobs);
  ui.activityRefreshBtn.addEventListener("click", loadActivity);

  // Chat controls
  ui.drawerToggleBtn.addEventListener("click", openDrawer);
  ui.drawerCloseBtn.addEventListener("click", closeDrawer);
  ui.drawerScrim.addEventListener("click", closeDrawer);
  ui.newChatBtn.addEventListener("click", startNewChat);
  ui.chatQuickNewBtn.addEventListener("click", startNewChat);
  ui.chatComposer.addEventListener("submit", handleChatSubmit);
  ui.chatInput.addEventListener("input", () => {
    ui.chatInput.style.height = "auto";
    ui.chatInput.style.height = `${Math.min(140, ui.chatInput.scrollHeight)}px`;
  });
  ui.chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      ui.chatComposer.requestSubmit();
    }
  });
}

function registerServiceWorker() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {
      // Service worker registration is best-effort on non-HTTPS dev origins.
    });
  }
}

async function init() {
  applyTheme(state.theme);
  bindEvents();
  startNewChat();
  registerServiceWorker();

  const inviteToken = getInviteTokenFromHash();
  await checkHealth();
  if (inviteToken) {
    await openInviteOnboarding(inviteToken);
    return;
  }

  await fetchAuthMe();
  if (!hasAuth()) {
    openAuthOverlay();
    return;
  }

  closeAuthOverlay();
  await Promise.all([loadInbox(), refreshPendingBadge()]);
}

init();
