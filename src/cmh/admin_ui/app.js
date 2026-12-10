(() => {
  "use strict";

  const state = {
    principal: null,
    activeView: "overview",
    principals: [],
    principalsById: new Map(),
    credentials: [],
    namespaces: [],
    auditEvents: [],
    auditNextBeforeSeq: null,
    shownToken: null,
    replacedCredential: null,
    revokeTarget: null,
    nameManuallyEdited: false,
  };

  const TEMPLATE_CLIENT_SUFFIX = {
    "personal-ai-client": "claude",
    "personal-ai-client-readonly": "claude-ro",
    "openclaw-agent-standard": "openclaw",
    "autonomous-claude": "autonomous",
  };

  const $ = (id) => document.getElementById(id);

  function setBanner(el, message, kind) {
    if (!message) {
      el.textContent = "";
      el.className = "banner hidden";
      return;
    }
    el.textContent = message;
    el.className = "banner " + (kind === "ok" ? "banner-ok" : kind === "warn" ? "banner-warn" : "banner-error");
  }

  /**
   * Decide 401 handling by code and route.
   * - On POST /admin/api/password, AUTH_INVALID means "current password is wrong"
   *   (show inline, stay signed in).
   * - Only AUTH_EXPIRED, AUTH_REVOKED and AUTH_MISSING send the user back to sign-in.
   * - AUTH_LOCKED shows the lockout message.
   */
  function classifyAuthFailure(path, status, body) {
    const code = (body && body.code) || "";
    if (status !== 401) {
      return { action: "inline", message: formatErrorMessage(code, status) };
    }
    if (path === "/admin/api/password" && code === "AUTH_INVALID") {
      return { action: "inline", message: "Current password is wrong." };
    }
    if (path === "/admin/api/login" && code === "AUTH_INVALID") {
      return { action: "inline", message: "Invalid email or password." };
    }
    if (code === "AUTH_LOCKED") {
      return {
        action: "inline",
        message: "Account is temporarily locked after too many failed attempts. Try again in 15 minutes.",
      };
    }
    if (code === "AUTH_EXPIRED") {
      return { action: "signin", message: "Your session expired. Please sign in again." };
    }
    if (code === "AUTH_REVOKED") {
      return { action: "signin", message: "Your session was signed out. Please sign in again." };
    }
    if (code === "AUTH_MISSING") {
      return { action: "signin", message: "" };
    }
    return { action: "inline", message: formatErrorMessage(code, status) };
  }

  function formatErrorMessage(code, status) {
    const messages = {
      VALIDATION_FAILED: "Check the form fields and try again.",
      TIER_FORBIDDEN: "Owner privileges are required for this action.",
      PRINCIPAL_INACTIVE: "This principal is not active.",
      ORIGIN_REJECTED: "Request origin was rejected by the server.",
      RATE_LIMITED: "Too many requests. Please wait and try again.",
    };
    if (code && messages[code]) {
      return messages[code];
    }
    return code ? "Request denied (" + code + ")." : "Request failed (HTTP " + status + ").";
  }

  async function apiFetch(path, options = {}) {
    const method = options.method || "GET";
    const headers = {};
    let body;
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.body);
    }
    const response = await fetch(path, {
      method,
      headers,
      body,
      credentials: "same-origin",
      cache: "no-store",
    });
    let data = {};
    try {
      data = await response.json();
    } catch (_err) {
      data = {};
    }
    if (!response.ok) {
      const classified = classifyAuthFailure(path, response.status, data);
      if (classified.action === "signin" && !options.silentAuth) {
        enterSignedOut(classified.message);
      }
      const error = new Error(classified.message);
      error.status = response.status;
      error.code = (data && data.code) || "";
      error.action = classified.action;
      throw error;
    }
    return data;
  }

  function formatDate(iso) {
    if (!iso) return "—";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    return dt.toISOString().replace("T", " ").slice(0, 16) + "Z";
  }

  function credentialStatus(cred, nowMs) {
    if (cred.revoked_at) return "Revoked";
    if (cred.expires_at && new Date(cred.expires_at).getTime() <= nowMs) return "Expired";
    return "Active";
  }

  function daysUntil(iso, nowMs) {
    if (!iso) return null;
    const ms = new Date(iso).getTime() - nowMs;
    return Math.ceil(ms / (24 * 60 * 60 * 1000));
  }

  function clearChildren(el) {
    while (el.firstChild) {
      el.removeChild(el.firstChild);
    }
  }

  function tdText(text, className) {
    const td = document.createElement("td");
    td.textContent = text === null || text === undefined || text === "" ? "—" : String(text);
    if (className) td.className = className;
    return td;
  }

  function badgeEl(label, kind) {
    const span = document.createElement("span");
    span.className = "badge badge-" + kind;
    span.textContent = label;
    return span;
  }

  function hideAllViews() {
    document.querySelectorAll(".view").forEach((el) => el.classList.add("hidden"));
  }

  function enterSignedOut(message) {
    state.principal = null;
    state.principals = [];
    state.principalsById = new Map();
    state.credentials = [];
    state.namespaces = [];
    clearShownToken();
    $("app-nav").classList.add("hidden");
    $("topbar-user").classList.add("hidden");
    setBanner($("global-banner"), "", "error");
    hideAllViews();
    $("view-login").classList.remove("hidden");
    setBanner($("login-message"), message || "", "error");
  }

  function enterOwnerOnly(principal) {
    state.principal = principal;
    $("app-nav").classList.add("hidden");
    $("topbar-user").classList.remove("hidden");
    $("whoami-label").textContent = (principal.display_name || principal.slug) + " (" + principal.role + ")";
    hideAllViews();
    $("view-owner-only").classList.remove("hidden");
  }

  function enterOwnerConsole(principal) {
    state.principal = principal;
    $("app-nav").classList.remove("hidden");
    $("topbar-user").classList.remove("hidden");
    $("whoami-label").textContent = (principal.display_name || principal.slug) + " (owner)";
    setBanner($("login-message"), "", "error");
    switchView("overview");
  }

  function switchView(name) {
    state.activeView = name;
    setBanner($("global-banner"), "", "error");
    hideAllViews();
    const target = $("view-" + name);
    if (target) target.classList.remove("hidden");
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === name);
    });
    if (name === "overview") loadOverview();
    if (name === "principals") loadPrincipalsView();
    if (name === "tokens") loadTokensView();
    if (name === "access") loadAccessView();
    if (name === "activity") loadActivityView(false);
    if (name === "account") {
      setBanner($("pw-message"), "", "error");
    }
  }

  async function ensurePrincipalsAndCredentials() {
    const [pRes, cRes] = await Promise.all([
      apiFetch("/admin/api/principals"),
      apiFetch("/admin/api/credentials"),
    ]);
    state.principals = pRes.principals || [];
    state.principalsById = new Map(state.principals.map((p) => [String(p.id), p]));
    state.credentials = cRes.credentials || [];
  }

  async function loadOverview() {
    try {
      const [verifyRes, approvalsRes] = await Promise.all([
        apiFetch("/admin/api/audit/verify"),
        apiFetch("/admin/api/approvals"),
        ensurePrincipalsAndCredentials(),
      ]);

      const badge = $("chain-status-badge");
      if (verifyRes.valid) {
        badge.textContent = "Valid";
        badge.className = "badge badge-ok";
      } else {
        badge.textContent = "Invalid";
        badge.className = "badge badge-danger";
      }
      const headHash = verifyRes.head_hash || "";
      $("chain-head-hash").textContent = headHash ? "Head: " + headHash.slice(0, 16) + "…" : "";

      const pendingCount = (approvalsRes.approvals || []).filter((a) => a.status === "pending").length;
      $("pending-approvals-count").textContent = String(pendingCount);

      const nowMs = Date.now();
      const expiring = state.credentials
        .filter((cred) => credentialStatus(cred, nowMs) === "Active" && cred.expires_at)
        .map((cred) => ({ cred, days: daysUntil(cred.expires_at, nowMs) }))
        .filter((item) => item.days !== null && item.days <= 30)
        .sort((a, b) => a.days - b.days);

      $("expiring-count").textContent = String(expiring.length);
      const tbody = $("expiring-tbody");
      clearChildren(tbody);
      if (expiring.length === 0) {
        const tr = document.createElement("tr");
        const td = tdText("No active credentials expiring within 30 days.", "muted");
        td.colSpan = 6;
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      for (const { cred, days } of expiring) {
        const tr = document.createElement("tr");
        tr.className = days <= 7 ? "row-urgent" : "row-warning";
        const principal = state.principalsById.get(String(cred.principal_id));
        tr.appendChild(tdText(cred.name));
        tr.appendChild(tdText(principal ? principal.display_name + " (" + principal.slug + ")" : cred.principal_id));
        tr.appendChild(tdText(cred.template_name || "—"));
        tr.appendChild(tdText(cred.token_prefix, "mono"));
        tr.appendChild(tdText(formatDate(cred.expires_at), "mono small"));
        const urgTd = document.createElement("td");
        urgTd.appendChild(badgeEl(days <= 1 ? "<= 1 day" : days + " days", days <= 7 ? "danger" : "warn"));
        tr.appendChild(urgTd);
        tbody.appendChild(tr);
      }
    } catch (err) {
      if (err.action !== "signin") setBanner($("global-banner"), err.message, "error");
    }
  }

  async function loadPrincipalsView() {
    try {
      await ensurePrincipalsAndCredentials();
      const nowMs = Date.now();
      const activeCounts = new Map();
      for (const cred of state.credentials) {
        if (credentialStatus(cred, nowMs) === "Active") {
          const key = String(cred.principal_id);
          activeCounts.set(key, (activeCounts.get(key) || 0) + 1);
        }
      }
      const tbody = $("principals-tbody");
      clearChildren(tbody);
      for (const p of state.principals) {
        const tr = document.createElement("tr");
        tr.appendChild(tdText(p.display_name));
        tr.appendChild(tdText(p.slug, "mono"));
        tr.appendChild(tdText(p.kind));
        tr.appendChild(tdText(p.role));
        tr.appendChild(tdText(p.tier));
        tr.appendChild(tdText(p.sponsor_slug || "—", "mono"));
        const statusTd = document.createElement("td");
        statusTd.appendChild(badgeEl(p.status, p.status === "active" ? "ok" : "neutral"));
        tr.appendChild(statusTd);
        tr.appendChild(tdText(activeCounts.get(String(p.id)) || 0));
        tbody.appendChild(tr);
      }
    } catch (err) {
      if (err.action !== "signin") setBanner($("global-banner"), err.message, "error");
    }
  }

  async function loadTokensView() {
    try {
      await ensurePrincipalsAndCredentials();
      const nowMs = Date.now();
      const tbody = $("tokens-tbody");
      clearChildren(tbody);
      if (state.credentials.length === 0) {
        const tr = document.createElement("tr");
        const td = tdText("No credentials issued yet.", "muted");
        td.colSpan = 10;
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      for (const cred of state.credentials) {
        const tr = document.createElement("tr");
        const principal = state.principalsById.get(String(cred.principal_id));
        const status = credentialStatus(cred, nowMs);
        tr.appendChild(tdText(cred.name));
        tr.appendChild(tdText(principal ? principal.slug : cred.principal_id, "mono"));
        tr.appendChild(tdText(cred.kind));
        tr.appendChild(tdText(cred.template_name || "—"));
        tr.appendChild(tdText(cred.token_prefix, "mono"));
        tr.appendChild(tdText(formatDate(cred.created_at), "mono small"));
        tr.appendChild(tdText(formatDate(cred.expires_at), "mono small"));
        tr.appendChild(tdText(formatDate(cred.last_used_at), "mono small"));

        const statusTd = document.createElement("td");
        statusTd.appendChild(
          badgeEl(status, status === "Active" ? "ok" : status === "Revoked" ? "danger" : "neutral")
        );
        tr.appendChild(statusTd);

        const actionsTd = document.createElement("td");
        if (status === "Active") {
          const wrap = document.createElement("div");
          wrap.className = "actions-row";
          if (cred.kind !== "legacy_shared" && cred.template_name) {
            const replaceBtn = document.createElement("button");
            replaceBtn.type = "button";
            replaceBtn.className = "btn btn-secondary btn-sm";
            replaceBtn.dataset.action = "replace";
            replaceBtn.textContent = "Replace";
            replaceBtn.addEventListener("click", () => handleReplaceToken(cred));
            wrap.appendChild(replaceBtn);
          }
          const revokeBtn = document.createElement("button");
          revokeBtn.type = "button";
          revokeBtn.className = "btn btn-danger btn-sm";
          revokeBtn.dataset.action = "revoke";
          revokeBtn.textContent = "Revoke";
          revokeBtn.addEventListener("click", () => openRevokeModal(cred));
          wrap.appendChild(revokeBtn);
          actionsTd.appendChild(wrap);
        } else {
          actionsTd.textContent = "—";
          actionsTd.className = "muted";
        }
        tr.appendChild(actionsTd);
        tbody.appendChild(tr);
      }
    } catch (err) {
      if (err.action !== "signin") setBanner($("global-banner"), err.message, "error");
    }
  }

  function suggestTokenName() {
    if (state.nameManuallyEdited) return;
    const principal = state.principalsById.get($("new-token-principal").value);
    const tpl = $("new-token-template").value;
    if (!principal) return;
    const suffix = TEMPLATE_CLIENT_SUFFIX[tpl] || "client";
    $("new-token-name").value = principal.slug + "-" + suffix;
  }

  function openNewTokenModal() {
    setBanner($("new-token-error"), "", "error");
    const select = $("new-token-principal");
    clearChildren(select);
    for (const p of state.principals) {
      if (p.status !== "active") continue;
      const opt = document.createElement("option");
      opt.value = String(p.id);
      opt.textContent = p.display_name + " (" + p.slug + " · " + p.kind + ")";
      select.appendChild(opt);
    }
    state.nameManuallyEdited = false;
    suggestTokenName();
    $("modal-new-token").classList.remove("hidden");
  }

  function openShowTokenModal(tokenValue, replacedCred) {
    state.shownToken = tokenValue;
    state.replacedCredential = replacedCred || null;
    $("show-token-value").textContent = tokenValue;
    $("show-token-header").textContent = "Authorization: Bearer " + tokenValue;
    $("copy-feedback").textContent = "";

    const replacePanel = $("replace-revoke-panel");
    setBanner($("replace-revoke-status"), "", "ok");
    if (replacedCred) {
      $("replace-revoke-text").textContent =
        "The previous token \"" + replacedCred.name + "\" (" + replacedCred.token_prefix +
        ") is still active until you revoke it.";
      $("btn-revoke-replaced").disabled = false;
      replacePanel.classList.remove("hidden");
    } else {
      replacePanel.classList.add("hidden");
    }
    $("modal-show-token").classList.remove("hidden");
  }

  function clearShownToken() {
    state.shownToken = null;
    state.replacedCredential = null;
    $("show-token-value").textContent = "";
    $("show-token-header").textContent = "";
    $("copy-feedback").textContent = "";
    $("modal-show-token").classList.add("hidden");
  }

  async function handleReplaceToken(oldCred) {
    setBanner($("tokens-banner"), "", "ok");
    const newName = oldCred.name + "-next";
    try {
      const issued = await apiFetch("/admin/api/credentials", {
        method: "POST",
        body: {
          principal_id: String(oldCred.principal_id),
          template: oldCred.template_name,
          name: newName,
        },
      });
      const token = issued.token || (issued.credential && issued.credential.token);
      if (!token) {
        setBanner($("tokens-banner"), "Replacement request queued or returned no token.", "warn");
        return;
      }
      await loadTokensView();
      openShowTokenModal(token, oldCred);
    } catch (err) {
      if (err.action !== "signin") setBanner($("tokens-banner"), err.message, "error");
    }
  }

  function openRevokeModal(cred) {
    state.revokeTarget = cred;
    $("revoke-token-label").textContent = cred.name + " (" + cred.token_prefix + ")";
    $("revoke-token-reason").value = "";
    setBanner($("revoke-token-error"), "", "error");
    $("modal-revoke-token").classList.remove("hidden");
  }

  async function loadAccessView() {
    try {
      const [nsRes] = await Promise.all([
        apiFetch("/admin/api/namespaces"),
        ensurePrincipalsAndCredentials(),
      ]);
      state.namespaces = nsRes.namespaces || [];

      const select = $("access-principal-select");
      const previous = select.value;
      clearChildren(select);
      for (const p of state.principals) {
        const opt = document.createElement("option");
        opt.value = String(p.id);
        opt.textContent = p.display_name + " (" + p.slug + ")";
        select.appendChild(opt);
      }
      if (previous && state.principalsById.has(previous)) {
        select.value = previous;
      }
      if (select.value) {
        await loadGrantsForPrincipal(select.value);
      }

      const nsTbody = $("namespaces-tbody");
      clearChildren(nsTbody);
      for (const ns of state.namespaces) {
        const tr = document.createElement("tr");
        tr.appendChild(tdText(ns.path, "mono"));
        tr.appendChild(tdText(ns.mode));
        tr.appendChild(tdText(ns.governed ? "Yes" : "No"));
        tr.appendChild(tdText(ns.description || "—"));
        nsTbody.appendChild(tr);
      }
    } catch (err) {
      if (err.action !== "signin") setBanner($("global-banner"), err.message, "error");
    }
  }

  async function loadGrantsForPrincipal(principalId) {
    const tbody = $("grants-tbody");
    clearChildren(tbody);
    try {
      const res = await apiFetch("/admin/api/grants?principal_id=" + encodeURIComponent(principalId));
      const grants = res.grants || [];
      if (grants.length === 0) {
        const tr = document.createElement("tr");
        const td = tdText("No explicit namespace grants.", "muted");
        td.colSpan = 3;
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      for (const g of grants) {
        const tr = document.createElement("tr");
        tr.appendChild(tdText(g.namespace, "mono"));
        tr.appendChild(tdText(g.access));
        tr.appendChild(tdText(g.mode));
        tbody.appendChild(tr);
      }
    } catch (err) {
      if (err.action !== "signin") setBanner($("global-banner"), err.message, "error");
    }
  }

  async function loadActivityView(append) {
    const params = new URLSearchParams();
    params.set("limit", "50");
    if (append && state.auditNextBeforeSeq) {
      params.set("before_seq", String(state.auditNextBeforeSeq));
    }
    const filterMap = [
      ["principal", $("filter-principal").value.trim()],
      ["outcome", $("filter-outcome").value.trim()],
      ["operation", $("filter-operation").value.trim()],
      ["namespace", $("filter-namespace").value.trim()],
      ["from", $("filter-from").value.trim()],
      ["to", $("filter-to").value.trim()],
    ];
    for (const [key, val] of filterMap) {
      if (val) params.set(key, val);
    }

    try {
      const res = await apiFetch("/admin/api/audit/events?" + params.toString());
      const rows = res.events || [];
      state.auditEvents = append ? state.auditEvents.concat(rows) : rows;
      state.auditNextBeforeSeq = res.has_more ? res.next_before_seq : null;

      const tbody = $("activity-tbody");
      clearChildren(tbody);
      if (state.auditEvents.length === 0) {
        const tr = document.createElement("tr");
        const td = tdText("No audit events match the current filters.", "muted");
        td.colSpan = 9;
        tr.appendChild(td);
        tbody.appendChild(tr);
      } else {
        for (const ev of state.auditEvents) {
          const tr = document.createElement("tr");
          tr.appendChild(tdText(ev.seq, "mono"));
          tr.appendChild(tdText(formatDate(ev.occurred_at), "mono small"));
          tr.appendChild(tdText(ev.principal_slug || "—", "mono"));
          tr.appendChild(tdText(ev.surface));
          tr.appendChild(tdText(ev.operation, "mono small"));
          tr.appendChild(tdText(ev.namespace || "—", "mono small"));
          const outTd = document.createElement("td");
          outTd.appendChild(
            badgeEl(ev.outcome, ev.outcome === "ALLOW" ? "ok" : ev.outcome === "DENY" ? "danger" : "warn")
          );
          tr.appendChild(outTd);
          tr.appendChild(tdText(ev.code || "—", "mono small"));
          tr.appendChild(tdText(ev.step === null || ev.step === undefined ? "—" : ev.step));
          tbody.appendChild(tr);
        }
      }
      $("btn-load-older").classList.toggle("hidden", !state.auditNextBeforeSeq);
    } catch (err) {
      if (err.action !== "signin") setBanner($("global-banner"), err.message, "error");
    }
  }

  async function handleSignOut() {
    try {
      await apiFetch("/admin/api/logout", { method: "POST", silentAuth: true });
    } catch (_err) {
      // Clear UI state regardless of logout response.
    }
    enterSignedOut("");
  }

  async function bootstrapSession() {
    try {
      const data = await apiFetch("/admin/api/whoami", { silentAuth: true });
      const principal = data.principal || {};
      if (principal.role !== "owner") {
        enterOwnerOnly(principal);
      } else {
        enterOwnerConsole(principal);
      }
    } catch (err) {
      enterSignedOut(err.action === "signin" ? err.message : "");
    }
  }

  function bindEvents() {
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    $("btn-sign-out").addEventListener("click", handleSignOut);
    $("btn-owner-only-sign-out").addEventListener("click", handleSignOut);
    $("btn-refresh-overview").addEventListener("click", loadOverview);
    $("btn-refresh-principals").addEventListener("click", loadPrincipalsView);
    $("btn-refresh-tokens").addEventListener("click", loadTokensView);
    $("btn-refresh-access").addEventListener("click", loadAccessView);
    $("btn-new-token").addEventListener("click", openNewTokenModal);

    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const modal = $(btn.dataset.closeModal);
        if (modal) modal.classList.add("hidden");
      });
    });

    $("login-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner($("login-message"), "", "error");
      const email = $("login-email").value.trim();
      const password = $("login-password").value;
      if (!email || !password) {
        setBanner($("login-message"), "Enter your email and password.", "error");
        return;
      }
      $("login-submit").disabled = true;
      try {
        const res = await apiFetch("/admin/api/login", {
          method: "POST",
          body: { email, password },
          silentAuth: true,
        });
        $("login-password").value = "";
        const principal = res.principal || {};
        if (principal.role !== "owner") {
          enterOwnerOnly(principal);
        } else {
          enterOwnerConsole(principal);
        }
      } catch (err) {
        setBanner($("login-message"), err.message, "error");
      } finally {
        $("login-submit").disabled = false;
      }
    });

    $("new-token-principal").addEventListener("change", suggestTokenName);
    $("new-token-template").addEventListener("change", suggestTokenName);
    $("new-token-name").addEventListener("input", () => {
      state.nameManuallyEdited = true;
    });

    $("new-token-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner($("new-token-error"), "", "error");
      const principalId = $("new-token-principal").value;
      const template = $("new-token-template").value;
      const name = $("new-token-name").value.trim();
      if (!principalId || !template || !name) {
        setBanner($("new-token-error"), "Principal, template, and name are required.", "error");
        return;
      }
      $("new-token-submit").disabled = true;
      try {
        const issued = await apiFetch("/admin/api/credentials", {
          method: "POST",
          body: { principal_id: principalId, template, name },
        });
        $("modal-new-token").classList.add("hidden");
        const token = issued.token || (issued.credential && issued.credential.token);
        await loadTokensView();
        if (token) {
          openShowTokenModal(token, null);
        } else {
          setBanner($("tokens-banner"), "Token request was queued for approval.", "warn");
        }
      } catch (err) {
        if (err.action !== "signin") setBanner($("new-token-error"), err.message, "error");
      } finally {
        $("new-token-submit").disabled = false;
      }
    });

    $("btn-copy-token").addEventListener("click", async () => {
      if (!state.shownToken) return;
      try {
        await navigator.clipboard.writeText(state.shownToken);
        $("copy-feedback").textContent = "Copied to clipboard.";
      } catch (_err) {
        $("copy-feedback").textContent = "Copy failed — select and copy the token manually.";
      }
    });

    $("btn-revoke-replaced").addEventListener("click", async () => {
      const oldCred = state.replacedCredential;
      if (!oldCred) return;
      $("btn-revoke-replaced").disabled = true;
      try {
        await apiFetch("/admin/api/credentials/" + encodeURIComponent(oldCred.id) + "/revoke", {
          method: "POST",
          body: { reason: "Replaced in Admin UI" },
        });
        setBanner($("replace-revoke-status"), "Previous token revoked.", "ok");
        await loadTokensView();
      } catch (err) {
        $("btn-revoke-replaced").disabled = false;
        if (err.action !== "signin") setBanner($("replace-revoke-status"), err.message, "error");
      }
    });

    $("show-token-close").addEventListener("click", clearShownToken);

    $("revoke-token-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner($("revoke-token-error"), "", "error");
      const reason = $("revoke-token-reason").value.trim();
      if (!reason) {
        setBanner($("revoke-token-error"), "A revocation reason is required.", "error");
        return;
      }
      if (!state.revokeTarget) return;
      $("revoke-token-submit").disabled = true;
      try {
        await apiFetch("/admin/api/credentials/" + encodeURIComponent(state.revokeTarget.id) + "/revoke", {
          method: "POST",
          body: { reason },
        });
        state.revokeTarget = null;
        $("modal-revoke-token").classList.add("hidden");
        setBanner($("tokens-banner"), "Token revoked.", "ok");
        await loadTokensView();
      } catch (err) {
        if (err.action !== "signin") setBanner($("revoke-token-error"), err.message, "error");
      } finally {
        $("revoke-token-submit").disabled = false;
      }
    });

    $("access-principal-select").addEventListener("change", (event) => {
      if (event.target.value) loadGrantsForPrincipal(event.target.value);
    });

    $("activity-filter-form").addEventListener("submit", (event) => {
      event.preventDefault();
      loadActivityView(false);
    });

    $("btn-reset-filters").addEventListener("click", () => {
      $("filter-principal").value = "";
      $("filter-outcome").value = "";
      $("filter-operation").value = "";
      $("filter-namespace").value = "";
      $("filter-from").value = "";
      $("filter-to").value = "";
      loadActivityView(false);
    });

    $("btn-load-older").addEventListener("click", () => loadActivityView(true));

    function checkSamePasswordWarning() {
      const current = $("pw-current").value;
      const next = $("pw-new").value;
      if (current && next && current === next) {
        setBanner($("pw-message"), "New password is the same as your current password.", "warn");
        return true;
      }
      return false;
    }

    $("pw-new").addEventListener("input", () => {
      if (!checkSamePasswordWarning()) {
        setBanner($("pw-message"), "", "warn");
      }
    });

    $("password-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner($("pw-message"), "", "error");
      const currentPassword = $("pw-current").value;
      const newPassword = $("pw-new").value;
      const confirmPassword = $("pw-confirm").value;

      if (!currentPassword || !newPassword) {
        setBanner($("pw-message"), "Enter your current password and a new password.", "error");
        return;
      }
      if (newPassword === currentPassword) {
        setBanner($("pw-message"), "New password is the same as your current password. Choose a different password.", "warn");
        return;
      }
      if (newPassword.length < 14) {
        setBanner($("pw-message"), "New password must be at least 14 characters.", "error");
        return;
      }
      if (newPassword !== confirmPassword) {
        setBanner($("pw-message"), "New password and confirmation do not match.", "error");
        return;
      }

      $("pw-submit").disabled = true;
      try {
        const res = await apiFetch("/admin/api/password", {
          method: "POST",
          body: {
            current_password: currentPassword,
            new_password: newPassword,
          },
        });
        $("pw-current").value = "";
        $("pw-new").value = "";
        $("pw-confirm").value = "";
        const revoked = Number(res.sessions_revoked || 0);
        setBanner(
          $("pw-message"),
          "Password updated. " + revoked + " other session" + (revoked === 1 ? "" : "s") + " signed out.",
          "ok"
        );
      } catch (err) {
        if (err.action !== "signin") {
          setBanner($("pw-message"), err.message, "error");
        }
      } finally {
        $("pw-submit").disabled = false;
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    bootstrapSession();
  });
})();
