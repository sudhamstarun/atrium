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
  { key: "finance", label: "Finance", cls: "cat-paper_trail" },
  { key: "deliveries", label: "Deliveries", cls: "cat-paper_trail" },
  { key: "jobs", label: "Jobs", cls: "cat-reading" },
  { key: "reading", label: "Reading", cls: "cat-reading" },
  { key: "noise", label: "Noise", cls: "cat-noise" },
  { key: "paper_trail", label: "Paper Trail", cls: "cat-paper_trail" },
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
  inbox: "Mail Ops",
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
    syncingJobId: null,
    syncPollTimer: null,
    loaded: false,
    rules: [],
    ruleSourceFilter: "all",
    autopilotStatus: null,
    accountsList: [],
    outlookFlowId: null,
    outlookFlowTimer: null,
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
  newRuleMatchType: $("newRuleMatchType"),
  newRulePattern: $("newRulePattern"),
  newRuleCategory: $("newRuleCategory"),
  newRuleAddBtn: $("newRuleAddBtn"),
  mailRulesList: $("mailRulesList"),
  mailSettingsBtn: $("mailSettingsBtn"),
  syncNowBtn: $("syncNowBtn"),
  autopilotStateBadge: $("autopilotStateBadge"),
  autopilotModeBadge: $("autopilotModeBadge"),
  autopilotMetricsRow: $("autopilotMetricsRow"),
  autopilotLogList: $("autopilotLogList"),
  opsBackfillBtn: $("opsBackfillBtn"),
  opsRefreshBtn: $("opsRefreshBtn"),
  opsRuleSourceFilter: $("opsRuleSourceFilter"),
  opsStyleSourceBadge: $("opsStyleSourceBadge"),
  opsMailStyleInput: $("opsMailStyleInput"),
  opsMailStyleSaveBtn: $("opsMailStyleSaveBtn"),
  backfillStateBadge: $("backfillStateBadge"),
  backfillLookbackSelect: $("backfillLookbackSelect"),
  backfillStartBtn: $("backfillStartBtn"),
  backfillCancelBtn: $("backfillCancelBtn"),
  backfillProgressWrap: $("backfillProgressWrap"),
  backfillProgressBar: $("backfillProgressBar"),
  backfillProgressMeta: $("backfillProgressMeta"),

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

  mailSettingsModal: $("mailSettingsModal"),
  mailSettingsClose: $("mailSettingsClose"),
  mailSettingsDoneBtn: $("mailSettingsDoneBtn"),
  backfillFilingBtn: $("backfillFilingBtn"),
  mailAccountsManageList: $("mailAccountsManageList"),
  outlookDeviceFlowBox: $("outlookDeviceFlowBox"),
  addGmailLabel: $("addGmailLabel"),
  addGmailEmail: $("addGmailEmail"),
  addGmailPassword: $("addGmailPassword"),
  addGmailHost: $("addGmailHost"),
  addGmailDraftsFolder: $("addGmailDraftsFolder"),
  addGmailSubmitBtn: $("addGmailSubmitBtn"),
  addOutlookLabel: $("addOutlookLabel"),
  addOutlookEmail: $("addOutlookEmail"),
  addOutlookTenant: $("addOutlookTenant"),
  addOutlookSubmitBtn: $("addOutlookSubmitBtn"),
  mailStyleSourceBadge: $("mailStyleSourceBadge"),
  mailStyleInput: $("mailStyleInput"),
  mailStyleSaveBtn: $("mailStyleSaveBtn"),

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

function checkWebAuthnOrigin(rpId) {
  if (!rpId) return null;
  const host = (window.location.hostname || "").toLowerCase();
  const target = String(rpId).toLowerCase();
  const matchesRp = host === target || host.endsWith(`.${target}`);
  if (!matchesRp) {
    const proto = target === "localhost" ? "http:" : "https:";
    const suggested = `${proto}//${rpId}/ui`;
    return `Passkeys are bound to ${rpId}, but this tab is on ${host}. Open ${suggested} to sign in with your Passkey, or use an API Token locally.`;
  }
  if (!window.isSecureContext) {
    const suggested = ["https:", "", rpId, "ui"].join("/");
    return `Passkeys require HTTPS (secure context). Open ${suggested} to sign in.`;
  }
  return null;
}

function formatWebAuthnError(err, rpId) {
  const mismatch = checkWebAuthnOrigin(rpId);
  if (mismatch) return mismatch;
  if (err && err.name === "SecurityError" && rpId) {
    const suggested = ["https:", "", rpId, "ui"].join("/");
    return `Browser blocked Passkey on this origin (expected ${rpId} over HTTPS). Open ${suggested} or use an API Token.`;
  }
  return (err && err.message) || "Passkey operation failed.";
}

async function handlePasskeyLogin() {
  showAuthError(ui.authErrorBox, null);
  if (!window.PublicKeyCredential || !navigator.credentials) {
    showAuthError(ui.authErrorBox, "This browser does not support Passkeys (WebAuthn). Use an API Token instead.");
    return;
  }
  ui.passkeyLoginBtn.disabled = true;
  ui.passkeyLoginBtn.textContent = "Waiting for Passkey…";
  let rpId = null;
  try {
    const emailHint = ui.loginEmailInput.value.trim() || null;
    const optResp = await apiFetch("/auth/login/options", {
      method: "POST",
      body: { email: emailHint },
      skipAuthPrompt: true,
    });
    const opts = optResp.options;
    rpId = opts && opts.rpId;
    const originErr = checkWebAuthnOrigin(rpId);
    if (originErr) {
      showAuthError(ui.authErrorBox, originErr);
      return;
    }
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
    showAuthError(ui.authErrorBox, formatWebAuthnError(err, rpId));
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
  let rpId = null;
  try {
    const optResp = await apiFetch(
      `/auth/invite/${encodeURIComponent(state.inviteToken)}/register/options`,
      { method: "POST", body: {}, skipAuthPrompt: true }
    );
    const opts = optResp.options;
    rpId = opts && opts.rp && opts.rp.id;
    const originErr = checkWebAuthnOrigin(rpId);
    if (originErr) {
      showAuthError(ui.inviteErrorBox, originErr);
      return;
    }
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
    showAuthError(ui.inviteErrorBox, formatWebAuthnError(err, rpId));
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
  let rpId = null;
  try {
    const optResp = await apiFetch("/v1/account/passkeys/options", { method: "POST", body: {} });
    const opts = optResp.options;
    rpId = opts && opts.rp && opts.rp.id;
    const originErr = checkWebAuthnOrigin(rpId);
    if (originErr) {
      toast(originErr, "err");
      return;
    }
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
    toast(`Add passkey failed: ${formatWebAuthnError(err, rpId)}`, "err");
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
  clearEl(ui.accountStrip);
  clearEl(ui.mailRulesList);
  clearEl(ui.autopilotLogList);
  clearEl(ui.autopilotMetricsRow);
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
    const llmReachable = data.llm_reachable ?? data.ollama_reachable;
    const isOk = data.status === "ok" && llmReachable;
    ui.healthDot.className = `dot ${isOk ? "ok" : "degraded"}`;

    const models = data.loaded_models || [];
    if (models.length > 0) {
      const m = models[0];
      const vram = m.size_vram ? ` · ${formatBytes(m.size_vram)}` : "";
      ui.healthLabel.textContent = `${m.name}${vram}`;
    } else if (llmReachable) {
      ui.healthLabel.textContent = "LLM ready";
    } else {
      ui.healthLabel.textContent = "LLM off";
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
    el("div", { className: "kv-tile" }, el("div", { className: "kv-label", text: "LLM" }), el("div", { className: "kv-value", text: (d.llm_reachable ?? d.ollama_reachable) ? "Reachable" : "Unreachable" })),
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

// ---------- Tab 1: Mail Ops ----------

async function loadInbox() {
  if (!hasAuth()) {
    clearEl(ui.accountStrip);
    ui.accountStrip.appendChild(
      el("div", { className: "empty-state" }, el("strong", { text: "Sign in required" }), el("span", { text: "Click Account in the header to connect to Atrium." }))
    );
    return;
  }
  try {
    const [statusResp, accountsResp, rulesResp, styleResp] = await Promise.all([
      apiFetch("/v1/mail/autopilot/status"),
      apiFetch("/v1/mail/accounts"),
      apiFetch("/v1/mail/rules"),
      apiFetch("/v1/mail/style"),
    ]);
    state.mail.autopilotStatus = statusResp;
    state.mail.accountsList = accountsResp.accounts || [];
    state.mail.rules = rulesResp.rules || [];
    state.mail.loaded = true;
    if (ui.opsStyleSourceBadge) {
      ui.opsStyleSourceBadge.textContent = styleResp.source || "none";
    }
    if (ui.opsMailStyleInput && document.activeElement !== ui.opsMailStyleInput) {
      ui.opsMailStyleInput.value = styleResp.style_md || "";
    }
    renderMailOps();
  } catch (err) {
    clearEl(ui.accountStrip);
    ui.accountStrip.appendChild(
      el("div", { className: "empty-state" }, el("strong", { text: "Could not load Mail Ops" }), el("span", { text: err.message }))
    );
  }
}

function renderMailOps() {
  const status = state.mail.autopilotStatus || {};
  const accounts = state.mail.accountsList || [];

  // 1. Autopilot Status & Metrics
  if (ui.autopilotStateBadge) {
    const running = Boolean(status.running);
    ui.autopilotStateBadge.textContent = running ? "Running" : "Idle";
    ui.autopilotStateBadge.className = `badge ${running ? "badge-warn" : "badge-ok"}`;
  }
  if (ui.autopilotModeBadge) {
    const mode = status.default_filing_mode || "shadow";
    ui.autopilotModeBadge.textContent = mode;
    ui.autopilotModeBadge.className = `badge ${mode === "auto_file" ? "badge-ok" : "badge-blue"}`;
  }
  if (ui.autopilotMetricsRow) {
    clearEl(ui.autopilotMetricsRow);
    const last = status.last_run && status.last_run.result;
    const rows = (last && Array.isArray(last.results)) ? last.results : [];
    const sum = (k) => rows.reduce((acc, r) => acc + Number(r[k] || 0), 0);
    const errCount = (last && Array.isArray(last.errors) ? last.errors.length : 0) + sum("filing_errors");
    const tiles = [
      ["Fetched", last ? sum("fetched") : "—"],
      ["Filed", last ? sum("filed") : "—"],
      ["Drafted", last ? sum("drafted") : "—"],
      ["OTP Expired", last ? sum("otp_expired") : "—"],
      ["Moves Learned", last ? sum("moves_learned") : "—"],
      ["Errors", last ? errCount : "—"],
    ];
    for (const [label, val] of tiles) {
      ui.autopilotMetricsRow.appendChild(
        el(
          "div",
          { className: "ops-metric-tile" },
          el("span", { className: "ops-metric-val", text: String(val) }),
          el("span", { className: "ops-metric-label", text: label })
        )
      );
    }
  }

  // 1b. Backfill Sweep Progress & Controls
  renderBackfillPanel(status);

  // Errors strip
  const errored = accounts.filter((a) => a.last_error);
  if (errored.length) {
    ui.accountErrorPanel.hidden = false;
    clearEl(ui.accountErrorPanel);
    for (const a of errored) {
      ui.accountErrorPanel.appendChild(el("div", { text: `${a.label}: ${a.last_error}` }));
    }
  } else {
    ui.accountErrorPanel.hidden = true;
    clearEl(ui.accountErrorPanel);
  }

  // 2. Connected Accounts
  clearEl(ui.accountStrip);
  if (!accounts.length) {
    ui.accountStrip.appendChild(
      el("div", { className: "empty-state" }, el("strong", { text: "No mail accounts connected" }), el("span", { text: "Click + Connect / Manage to add Gmail/IMAP or Outlook." }))
    );
  } else {
    for (const acct of accounts) {
      const modeSelect = el(
        "select",
        {
          className: "select select-sm",
          "aria-label": `Filing mode for ${acct.label}`,
          onChange: async (e) => {
            try {
              await apiFetch(`/v1/mail/accounts/${encodeURIComponent(acct.id)}`, {
                method: "PATCH",
                body: { filing_mode: e.target.value },
              });
              toast(`Updated ${acct.label} filing mode.`, "ok");
              await loadInbox();
            } catch (err) {
              toast(`Update failed: ${err.message}`, "err");
            }
          },
        },
        el("option", { value: "inherit", text: "Inherit" }),
        el("option", { value: "shadow", text: "Shadow" }),
        el("option", { value: "label_only", text: "Label Only" }),
        el("option", { value: "auto_file", text: "Auto-File" })
      );
      modeSelect.value = acct.filing_mode || "inherit";

      const actions = [modeSelect];
      if (acct.provider === "ms_graph" && acct.graph_scope_mode !== "read_write") {
        actions.push(
          el("button", {
            className: "btn btn-peach btn-sm",
            type: "button",
            text: "Upgrade RW",
            onClick: () => {
              openMailSettingsModal();
              startOutlookDeviceFlow({ upgrade_account_id: acct.id });
            },
          })
        );
      }
      actions.push(
        el("button", {
          className: "btn btn-sm",
          type: "button",
          text: acct.enabled ? "Pause" : "Resume",
          onClick: async () => {
            try {
              await apiFetch(`/v1/mail/accounts/${encodeURIComponent(acct.id)}`, {
                method: "PATCH",
                body: { enabled: !acct.enabled },
              });
              await loadInbox();
            } catch (err) {
              toast(`Failed: ${err.message}`, "err");
            }
          },
        })
      );

      const scopeBadge = acct.provider === "ms_graph"
        ? el("span", {
            className: `badge ${acct.graph_scope_mode === "read_write" ? "badge-ok" : "badge-warn"}`,
            text: acct.graph_scope_mode === "read_write" ? "RW" : "RO",
          })
        : el("span", { className: "badge badge-blue", text: "IMAP" });

      ui.accountStrip.appendChild(
        el(
          "div",
          { className: "sr-row" },
          el(
            "div",
            { className: "sr-row-main" },
            el("span", { className: "sr-row-title", text: `${acct.label} — ${acct.email_address}` }),
            el(
              "div",
              { className: "sr-row-meta" },
              scopeBadge,
              el("span", { className: "badge", text: acct.effective_filing_mode || "shadow" }),
              el("span", { className: `badge ${acct.enabled ? "badge-ok" : "badge-warn"}`, text: acct.enabled ? "Active" : "Paused" }),
              el("span", { text: acct.last_synced_at ? `Synced ${relativeTime(acct.last_synced_at)}` : "Never synced" })
            )
          ),
          el("div", { className: "sr-row-actions" }, ...actions)
        )
      );
    }
  }

  // 3. Deterministic & Move-Learned Rules
  renderOpsRules();

  // 4. Recent Autopilot Log
  if (ui.autopilotLogList) {
    clearEl(ui.autopilotLogList);
    const events = status.recent_events || [];
    if (!events.length) {
      ui.autopilotLogList.appendChild(
        el("div", { className: "empty-state" }, el("strong", { text: "No autopilot activity yet" }), el("span", { text: "Run Autopilot Now to see recent filing, drafting, and move-learning events." }))
      );
    } else {
      for (const ev of events) {
        const detail = ev.detail || {};
        const summaryParts = [];
        if (detail.account_label) summaryParts.push(detail.account_label);
        if (detail.category) summaryParts.push(detail.category);
        if (detail.label) summaryParts.push(`→ ${detail.label}`);
        if (detail.new_category) summaryParts.push(`learned → ${detail.new_category}`);
        if (detail.error) summaryParts.push(detail.error);
        ui.autopilotLogList.appendChild(
          el(
            "div",
            { className: "sr-row" },
            el(
              "div",
              { className: "sr-row-main" },
              el("span", { className: "sr-row-title", text: `${ev.action} ${summaryParts.length ? "· " + summaryParts.join(" ") : ""}` }),
              el(
                "div",
                { className: "sr-row-meta" },
                el("span", { className: `badge ${ev.status === "ok" ? "badge-ok" : "badge-err"}`, text: ev.status }),
                el("span", { className: "badge", text: ev.actor || "system" }),
                el("span", { text: ev.created_at ? relativeTime(ev.created_at) : "" })
              )
            )
          )
        );
      }
    }
  }
}

function renderOpsRules() {
  clearEl(ui.mailRulesList);
  const filter = (state.mail.ruleSourceFilter || "all").toLowerCase();
  const filtered = (state.mail.rules || []).filter((r) => {
    if (filter === "all") return true;
    const src = (r.source || "manual").toLowerCase();
    if (filter === "manual") return src === "manual" || src === "pwa";
    return src === filter;
  });
  if (!filtered.length) {
    ui.mailRulesList.appendChild(
      el("div", { className: "empty-state" }, el("strong", { text: "No rules matching filter" }), el("span", { text: "Add a manual rule above or drag emails into Atrium/* folders to auto-learn." }))
    );
    return;
  }
  for (const rule of filtered) {
    const catSel = el(
      "select",
      {
        className: "select select-sm",
        onChange: async (e) => {
          try {
            await apiFetch(`/v1/mail/rules/${encodeURIComponent(rule.id)}`, {
              method: "PATCH",
              body: { category: e.target.value, apply_retroactively: true },
            });
            toast("Rule updated.", "ok");
            await loadInbox();
          } catch (err) {
            toast(`Failed: ${err.message}`, "err");
          }
        },
      },
      ...EDITABLE_CATEGORIES.map((c) => el("option", { value: c.key, text: c.label }))
    );
    catSel.value = rule.category;

    const src = rule.source || "manual";
    ui.mailRulesList.appendChild(
      el(
        "div",
        { className: "sr-row" },
        el(
          "div",
          { className: "sr-row-main" },
          el("span", { className: "sr-row-title", text: rule.pattern }),
          el(
            "div",
            { className: "sr-row-meta" },
            el("span", { className: "badge", text: rule.match_type }),
            el("span", { className: `badge ${src === "mailbox_move" ? "badge-mauve" : "badge-blue"}`, text: src }),
            el("span", { text: `${rule.hit_count || 0} hits` })
          )
        ),
        el(
          "div",
          { className: "sr-row-actions" },
          catSel,
          el("button", {
            className: "btn btn-sm",
            type: "button",
            text: rule.enabled ? "On" : "Off",
            onClick: async () => {
              try {
                await apiFetch(`/v1/mail/rules/${encodeURIComponent(rule.id)}`, {
                  method: "PATCH",
                  body: { enabled: !rule.enabled },
                });
                await loadInbox();
              } catch (err) {
                toast(`Failed: ${err.message}`, "err");
              }
            },
          }),
          el("button", {
            className: "btn btn-danger btn-sm",
            type: "button",
            text: "Delete",
            onClick: async () => {
              try {
                await apiFetch(`/v1/mail/rules/${encodeURIComponent(rule.id)}`, { method: "DELETE" });
                toast("Rule deleted.", "ok");
                await loadInbox();
              } catch (err) {
                toast(`Failed: ${err.message}`, "err");
              }
            },
          })
        )
      )
    );
  }
}

let backfillPollTimer = null;

function renderBackfillPanel(status) {
  if (!ui.backfillStateBadge) return;
  const running = Boolean(status.backfill_running);
  const last = status.backfill_last_run;
  const res = last && last.result;

  if (running) {
    ui.backfillStateBadge.textContent = "Running";
    ui.backfillStateBadge.className = "badge badge-warn";
    if (ui.backfillStartBtn) ui.backfillStartBtn.disabled = true;
    if (ui.backfillCancelBtn) {
      ui.backfillCancelBtn.hidden = false;
      ui.backfillCancelBtn.disabled = false;
    }
    if (!backfillPollTimer) {
      backfillPollTimer = setTimeout(async () => {
        backfillPollTimer = null;
        if (state.activeTab === "inbox") await loadInbox();
      }, 2500);
    }
  } else {
    if (backfillPollTimer) {
      clearTimeout(backfillPollTimer);
      backfillPollTimer = null;
    }
    const label = last ? (last.status === "succeeded" ? "Complete" : last.status) : "Idle";
    ui.backfillStateBadge.textContent = label;
    ui.backfillStateBadge.className = `badge ${last && last.status === "succeeded" ? "badge-ok" : (last && last.status === "failed" ? "badge-err" : "")}`;
    if (ui.backfillStartBtn) ui.backfillStartBtn.disabled = false;
    if (ui.backfillCancelBtn) ui.backfillCancelBtn.hidden = true;
  }

  if (ui.backfillProgressWrap && res) {
    ui.backfillProgressWrap.hidden = false;
    const total = Number(res.total || 0);
    const processed = Number(res.processed || 0);
    const pct = total > 0 ? Math.min(100, Math.round((processed / total) * 100)) : (running ? 0 : 100);
    if (ui.backfillProgressBar) ui.backfillProgressBar.style.width = `${pct}%`;
    if (ui.backfillProgressMeta) {
      const parts = [];
      if (res.current_account) parts.push(res.current_account);
      parts.push(total > 0 ? `${processed} / ${total} (${pct}%)` : `${processed} processed`);
      parts.push(`filed ${Number(res.filed || 0)}`);
      parts.push(`labeled ${Number(res.labeled || 0)}`);
      parts.push(`cache ${Number(res.cache_hits || 0)}`);
      parts.push(`rules ${Number(res.rule_hits || 0)}`);
      if (Number(res.errors || 0) > 0) parts.push(`errors ${Number(res.errors || 0)}`);
      if (res.rate_per_sec) parts.push(`${res.rate_per_sec}/s`);
      ui.backfillProgressMeta.textContent = parts.join(" · ");
    }
  } else if (ui.backfillProgressWrap) {
    ui.backfillProgressWrap.hidden = true;
  }
}

async function handleStartBackfillSweep() {
  const days = Number((ui.backfillLookbackSelect && ui.backfillLookbackSelect.value) || 180);
  if (ui.backfillStartBtn) ui.backfillStartBtn.disabled = true;
  try {
    await apiFetch("/v1/jobs/mail.backfill_sweep/run", {
      method: "POST",
      body: { payload: { lookback_days: days, batch_size: 25, use_bulk_cache: true, escalate_smart_model: false } },
    });
    toast(`Started ${days}-day backfill sweep.`, "ok");
    await loadInbox();
  } catch (err) {
    if (err.status === 409) toast("Backfill sweep is already running.", "warn");
    else toast(`Sweep failed to start: ${err.message}`, "err");
    if (ui.backfillStartBtn) ui.backfillStartBtn.disabled = false;
  }
}

async function handleCancelBackfillSweep() {
  const status = state.mail.autopilotStatus || {};
  const jobId = status.backfill_last_run && status.backfill_last_run.job_id;
  if (!jobId) return;
  if (ui.backfillCancelBtn) ui.backfillCancelBtn.disabled = true;
  try {
    await apiFetch(`/v1/jobs/runs/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
    toast("Backfill sweep paused — progress saved.", "ok");
    await loadInbox();
  } catch (err) {
    toast(`Pause failed: ${err.message}`, "err");
    if (ui.backfillCancelBtn) ui.backfillCancelBtn.disabled = false;
  }
}

async function handleSaveOpsMailStyle() {
  if (!ui.opsMailStyleInput) return;
  try {
    const resp = await apiFetch("/v1/mail/style", {
      method: "PUT",
      body: { style_md: ui.opsMailStyleInput.value },
    });
    if (ui.opsStyleSourceBadge) ui.opsStyleSourceBadge.textContent = resp.source || "user_profile";
    toast("Reply style guide saved.", "ok");
  } catch (err) {
    toast(`Save failed: ${err.message}`, "err");
  }
}

async function handleCreateManualRule() {
  const matchType = ui.newRuleMatchType.value;
  const pattern = ui.newRulePattern.value.trim();
  const category = ui.newRuleCategory.value;
  if (!pattern) {
    toast("Enter a domain, email, or subject keyword.", "warn");
    return;
  }
  ui.newRuleAddBtn.disabled = true;
  try {
    const res = await apiFetch("/v1/mail/rules", {
      method: "POST",
      body: {
        match_type: matchType,
        pattern,
        category,
        source: "manual",
        apply_retroactively: true,
      },
    });
    ui.newRulePattern.value = "";
    const retro = res.retroactive_count > 0 ? ` (${res.retroactive_count} existing updated)` : "";
    toast(`Rule added: ${res.rule.pattern} → ${category.replaceAll("_", " ")}${retro}.`, "ok");
    await loadInbox();
  } catch (err) {
    toast(`Could not add rule: ${err.message}`, "err");
  } finally {
    ui.newRuleAddBtn.disabled = false;
  }
}

// ---------- Mail Accounts, Filing & Style Modal ----------

async function openMailSettingsModal() {
  ui.outlookDeviceFlowBox.hidden = true;
  ui.mailSettingsModal.hidden = false;
  await loadMailSettingsData();
}

function closeMailSettingsModal() {
  ui.mailSettingsModal.hidden = true;
  if (state.mail.outlookFlowTimer) {
    clearTimeout(state.mail.outlookFlowTimer);
    state.mail.outlookFlowTimer = null;
  }
}

async function loadMailSettingsData() {
  if (!hasAuth()) return;
  try {
    const [acctResp, styleResp] = await Promise.all([
      apiFetch("/v1/mail/accounts"),
      apiFetch("/v1/mail/style"),
    ]);
    renderMailAccountsManager(acctResp.accounts || []);
    ui.mailStyleInput.value = styleResp.style_md || "";
    ui.mailStyleSourceBadge.textContent = styleResp.source || "none";
  } catch (err) {
    toast(`Could not load mail settings: ${err.message}`, "err");
  }
}

function renderMailAccountsManager(accounts) {
  clearEl(ui.mailAccountsManageList);
  if (!accounts.length) {
    ui.mailAccountsManageList.appendChild(
      el("div", { className: "muted", style: "font-size:12px;", text: "No mail accounts connected yet. Add Gmail or Outlook below." })
    );
    return;
  }
  const modeOptions = [
    { value: "inherit", label: "Filing: Inherit global" },
    { value: "shadow", label: "Filing: Shadow" },
    { value: "label_only", label: "Filing: Label Only" },
    { value: "auto_file", label: "Filing: Auto-File" },
  ];
  for (const acct of accounts) {
    const modeSelect = el(
      "select",
      {
        className: "select select-sm",
        "aria-label": `Filing mode for ${acct.label}`,
        onChange: async (e) => {
          e.target.disabled = true;
          try {
            await apiFetch(`/v1/mail/accounts/${encodeURIComponent(acct.id)}`, {
              method: "PATCH",
              body: { filing_mode: e.target.value },
            });
            toast(`Updated filing mode for ${acct.label}.`, "ok");
            await Promise.all([loadMailSettingsData(), loadInbox()]);
          } catch (err) {
            toast(`Update failed: ${err.message}`, "err");
            e.target.disabled = false;
          }
        },
      },
      modeOptions.map((o) =>
        el("option", {
          value: o.value,
          text: o.label,
          selected: (acct.filing_mode || "inherit") === o.value,
        })
      )
    );

    const upgradeBtn =
      acct.provider === "ms_graph" && acct.graph_scope_mode !== "read_write"
        ? el("button", {
            type: "button",
            className: "btn btn-peach btn-sm",
            text: "Enable Filing/Drafts",
            onClick: () => startOutlookDeviceFlow({ upgrade_account_id: acct.id }),
          })
        : null;

    ui.mailAccountsManageList.appendChild(
      el(
        "div",
        { className: "sr-row" },
        el(
          "div",
          { className: "sr-row-main" },
          el("div", { className: "sr-row-title", text: `${acct.label} — ${acct.email_address}` }),
          el(
            "div",
            { className: "sr-row-meta" },
            el("span", { className: "badge", text: acct.provider }),
            acct.provider === "ms_graph"
              ? el("span", {
                  className: `badge ${acct.graph_scope_mode === "read_write" ? "badge-ok" : "badge-warn"}`,
                  text: acct.graph_scope_mode === "read_write" ? "Read/Write" : "Read-Only",
                })
              : null,
            el("span", {
              className: `badge ${acct.enabled ? "badge-ok" : ""}`,
              text: acct.enabled ? "Enabled" : "Paused",
            }),
            acct.last_error
              ? el("span", { className: "badge badge-err", text: "Sync Error", title: acct.last_error })
              : null
          )
        ),
        el(
          "div",
          { className: "sr-row-actions" },
          modeSelect,
          upgradeBtn,
          el("button", {
            type: "button",
            className: "btn btn-ghost btn-sm",
            text: acct.enabled ? "Pause" : "Resume",
            onClick: async () => {
              try {
                await apiFetch(`/v1/mail/accounts/${encodeURIComponent(acct.id)}`, {
                  method: "PATCH",
                  body: { enabled: !acct.enabled },
                });
                await Promise.all([loadMailSettingsData(), loadInbox()]);
              } catch (err) {
                toast(err.message, "err");
              }
            },
          }),
          el("button", {
            type: "button",
            className: "btn btn-ghost btn-sm",
            text: "Remove",
            onClick: async () => {
              const ok = await openConfirm({
                title: `Remove ${acct.label}?`,
                message: `Remove ${acct.email_address} from Atrium? Stored 1Password secrets are left untouched.`,
                confirmLabel: "Remove",
                danger: true,
              });
              if (!ok) return;
              try {
                await apiFetch(`/v1/mail/accounts/${encodeURIComponent(acct.id)}`, { method: "DELETE" });
                toast(`Removed ${acct.label}.`, "ok");
                await Promise.all([loadMailSettingsData(), loadInbox()]);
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

async function handleAddGmailAccount() {
  const label = ui.addGmailLabel.value.trim();
  const email = ui.addGmailEmail.value.trim();
  const pw = ui.addGmailPassword.value.trim();
  const host = ui.addGmailHost.value.trim() || "imap.gmail.com";
  const draftsFolder = ui.addGmailDraftsFolder.value.trim() || null;
  if (!label || !email || !pw) {
    toast("Label, email, and App Password are required.", "warn");
    return;
  }
  ui.addGmailSubmitBtn.disabled = true;
  try {
    await apiFetch("/v1/mail/accounts/gmail", {
      method: "POST",
      body: {
        label,
        email_address: email,
        app_password: pw,
        host,
        drafts_folder: draftsFolder,
      },
    });
    ui.addGmailLabel.value = "";
    ui.addGmailEmail.value = "";
    ui.addGmailPassword.value = "";
    ui.addGmailDraftsFolder.value = "";
    toast(`Connected ${label}.`, "ok");
    await Promise.all([loadMailSettingsData(), loadInbox()]);
  } catch (err) {
    toast(`Could not add Gmail/IMAP account: ${err.message}`, "err");
  } finally {
    ui.addGmailSubmitBtn.disabled = false;
  }
}

async function startOutlookDeviceFlow(overridePayload = null) {
  const payload = overridePayload || {
    label: ui.addOutlookLabel.value.trim(),
    email_address: ui.addOutlookEmail.value.trim(),
    tenant: ui.addOutlookTenant.value.trim() || "consumers",
  };
  if (!payload.upgrade_account_id && (!payload.label || !payload.email_address)) {
    toast("Label and email address are required for Outlook.", "warn");
    return;
  }
  try {
    const resp = await apiFetch("/v1/mail/accounts/outlook/device-flow/start", {
      method: "POST",
      body: payload,
    });
    state.mail.outlookFlowId = resp.flow_id;
    clearEl(ui.outlookDeviceFlowBox);
    ui.outlookDeviceFlowBox.appendChild(el("strong", { text: `Enter code ${resp.user_code} on Microsoft Sign-In:` }));
    if (resp.verification_uri && String(resp.verification_uri).toLowerCase().startsWith("https://")) {
      ui.outlookDeviceFlowBox.appendChild(
        el("a", {
          href: resp.verification_uri,
          target: "_blank",
          rel: "noopener noreferrer",
          className: "btn btn-sm btn-peach link-btn",
          text: resp.verification_uri,
        })
      );
    }
    ui.outlookDeviceFlowBox.appendChild(el("span", { className: "muted", text: "Waiting for Microsoft approval…" }));
    ui.outlookDeviceFlowBox.hidden = false;
    pollOutlookDeviceFlow(resp.flow_id);
  } catch (err) {
    toast(`Outlook sign-in start failed: ${err.message}`, "err");
  }
}

function pollOutlookDeviceFlow(flowId) {
  if (state.mail.outlookFlowTimer) clearTimeout(state.mail.outlookFlowTimer);
  const tick = async () => {
    try {
      const resp = await apiFetch(`/v1/mail/accounts/outlook/device-flow/${encodeURIComponent(flowId)}`);
      if (resp.status === "pending") {
        state.mail.outlookFlowTimer = setTimeout(tick, 2500);
        return;
      }
      state.mail.outlookFlowId = null;
      if (resp.status === "completed") {
        ui.outlookDeviceFlowBox.hidden = true;
        ui.addOutlookLabel.value = "";
        ui.addOutlookEmail.value = "";
        toast("Outlook account authorized!", "ok");
        await Promise.all([loadMailSettingsData(), loadInbox()]);
      } else {
        clearEl(ui.outlookDeviceFlowBox);
        ui.outlookDeviceFlowBox.appendChild(el("strong", { text: `Outlook sign-in failed: ${resp.error || "unknown error"}` }));
      }
    } catch {
      state.mail.outlookFlowId = null;
    }
  };
  state.mail.outlookFlowTimer = setTimeout(tick, 2500);
}

async function handleBackfillFiling() {
  const btns = [ui.backfillFilingBtn, ui.opsBackfillBtn].filter(Boolean);
  for (const b of btns) {
    b.disabled = true;
    b.textContent = "Filing…";
  }
  try {
    const res = await apiFetch("/v1/mail/filing/backfill", {
      method: "POST",
      body: { include_errors: true, limit: 50 },
    });
    toast(`Backfill done: ${res.filed} filed, ${res.labeled} labeled, ${res.errors} errors.`, res.errors > 0 ? "warn" : "ok");
    await loadInbox();
  } catch (err) {
    toast(`Backfill failed: ${err.message}`, "err");
  } finally {
    for (const b of btns) {
      b.disabled = false;
      b.textContent = "File Pending / Retry Errors";
    }
  }
}

async function handleSaveMailStyle() {
  ui.mailStyleSaveBtn.disabled = true;
  try {
    const res = await apiFetch("/v1/mail/style", {
      method: "PUT",
      body: { style_md: ui.mailStyleInput.value },
    });
    ui.mailStyleSourceBadge.textContent = res.source || "user_profile";
    toast("Reply style guide saved.", "ok");
    await loadInbox();
  } catch (err) {
    toast(`Save style failed: ${err.message}`, "err");
  } finally {
    ui.mailStyleSaveBtn.disabled = false;
  }
}

async function triggerMailSync() {
  ui.syncNowBtn.disabled = true;
  ui.syncNowBtn.textContent = "Running…";
  try {
    const res = await apiFetch("/v1/mail/autopilot/run", { method: "POST" });
    state.mail.syncingJobId = res.job_id;
    toast("Autopilot queued.", "ok");
    pollSyncJob(res.job_id);
  } catch (err) {
    if (err.status === 409) {
      toast("Autopilot is already running.", "warn");
    } else {
      toast(`Autopilot failed: ${err.message}`, "err");
    }
    ui.syncNowBtn.disabled = false;
    ui.syncNowBtn.textContent = "Run Autopilot Now";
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
      ui.syncNowBtn.textContent = "Run Autopilot Now";
      if (run && run.status === "succeeded") {
        toast("Autopilot run complete.", "ok");
      } else if (run && run.status === "failed") {
        toast(`Autopilot failed: ${run.error || "unknown error"}`, "err");
      }
      await loadInbox();
      if (state.activeTab === "jobs") await loadJobs();
    } catch {
      state.mail.syncingJobId = null;
      ui.syncNowBtn.disabled = false;
      ui.syncNowBtn.textContent = "Run Autopilot Now";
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
          el("div", { style: "display:flex;align-items:center;gap:8px;" },
            (run.status === "queued" || run.status === "running")
              ? el("button", {
                  type: "button",
                  className: "btn btn-danger btn-sm",
                  text: "Cancel",
                  onClick: async (e) => {
                    e.target.disabled = true;
                    try {
                      await apiFetch(`/v1/jobs/runs/${encodeURIComponent(run.id)}/cancel`, { method: "POST" });
                      toast(`Cancelled ${label}.`, "ok");
                      await loadJobs();
                    } catch (err) {
                      toast(`Cancel failed: ${err.message}`, "err");
                      e.target.disabled = false;
                    }
                  },
                })
              : null,
            el("span", {
              className: "muted mono",
              style: "font-size:12px;",
              text: `${formatDuration(run.started_at, run.finished_at)} · ${relativeTime(run.created_at)}`,
            })
          )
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
          const resp = await apiFetch(`/v1/approvals/${encodeURIComponent(ap.id)}/${action}`, {
            method: "POST",
            body: {
              decided_by: "pwa",
              note: noteInput.value.trim() || null,
            },
          });
          if (action === "approve" && resp && resp.execution) {
            if (resp.execution.status === "ok") {
              toast(`Approved & executed ${resp.execution.tool}.`, "ok");
            } else {
              toast(`Approved, but ${resp.execution.tool} failed: ${resp.execution.error || "error"}`, "err");
            }
          } else {
            toast(`Approval ${action}d.`, "ok");
          }
          await loadActivity();
          if (ap.module === "mail") {
            await loadInbox();
          }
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
    el("div", { className: "empty-state" }, el("strong", { text: "Ask Atrium anything" }), el("span", { text: "Uses your configured LLM model with MCP/Atrium tools." }))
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

  for (const backdrop of [ui.tokenModal, ui.statusModal, ui.mailSettingsModal, ui.confirmModal]) {
    backdrop.addEventListener("click", (e) => {
      if (e.target !== backdrop) return;
      if (backdrop === ui.confirmModal) closeConfirm(false);
      else if (backdrop === ui.mailSettingsModal) closeMailSettingsModal();
      else backdrop.hidden = true;
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!ui.confirmModal.hidden) closeConfirm(false);
      else if (!ui.mailSettingsModal.hidden) closeMailSettingsModal();
      else if (!ui.tokenModal.hidden) closeTokenModal();
      else if (!ui.statusModal.hidden) ui.statusModal.hidden = true;
      else closeDrawer();
    }
  });

  // Mail Accounts & Style Modal controls
  ui.mailSettingsBtn.addEventListener("click", openMailSettingsModal);
  ui.mailSettingsClose.addEventListener("click", closeMailSettingsModal);
  ui.mailSettingsDoneBtn.addEventListener("click", closeMailSettingsModal);
  ui.backfillFilingBtn.addEventListener("click", handleBackfillFiling);
  ui.addGmailSubmitBtn.addEventListener("click", handleAddGmailAccount);
  ui.addOutlookSubmitBtn.addEventListener("click", () => startOutlookDeviceFlow());
  ui.mailStyleSaveBtn.addEventListener("click", handleSaveMailStyle);

  // Mail Ops controls
  ui.newRuleAddBtn.addEventListener("click", handleCreateManualRule);
  ui.newRulePattern.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      handleCreateManualRule();
    }
  });
  ui.syncNowBtn.addEventListener("click", triggerMailSync);
  if (ui.opsBackfillBtn) ui.opsBackfillBtn.addEventListener("click", handleBackfillFiling);
  if (ui.opsRefreshBtn) ui.opsRefreshBtn.addEventListener("click", loadInbox);
  if (ui.opsRuleSourceFilter) {
    ui.opsRuleSourceFilter.addEventListener("change", (e) => {
      state.mail.ruleSourceFilter = e.target.value || "all";
      renderOpsRules();
    });
  }
  if (ui.opsMailStyleSaveBtn) ui.opsMailStyleSaveBtn.addEventListener("click", handleSaveOpsMailStyle);
  if (ui.backfillStartBtn) ui.backfillStartBtn.addEventListener("click", handleStartBackfillSweep);
  if (ui.backfillCancelBtn) ui.backfillCancelBtn.addEventListener("click", handleCancelBackfillSweep);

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
  if (!state.user) {
    if (getToken()) {
      setToken("");
    }
    openAuthOverlay();
    return;
  }

  closeAuthOverlay();
  await Promise.all([loadInbox(), refreshPendingBadge()]);
}

init();
