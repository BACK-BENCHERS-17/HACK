(() => {
  "use strict";

  const SUBTABS = [
    ["overview", "Overview"],
    ["products", "Products"],
    ["stock", "Stock"],
    ["api", "Auto API"],
    ["tickets", "Tickets"],
    ["payments", "Payments"],
    ["users", "Users"],
    ["promos", "Promos"],
    ["broadcast", "Broadcast"],
    ["settings", "Settings"],
  ];

  const CAT_OPTIONS = [
    ["root", "Root"],
    ["nonroot", "Non-Root"],
    ["ios", "iOS"],
    ["pc", "PC"],
    ["both", "All Devices"],
  ];

  const adm = {
    subtab: "overview",
    overview: null,
    products: [],
    panelApi: null,
    panelBalance: null,
    panelCatalog: null,
    catalogQuery: "",
    catalogLoading: false,
    tickets: [],
    ticketFilter: "OPEN",
    payments: [],
    paymentFilter: "OPEN",
    users: [],
    userQuery: "",
    userFilter: "all",
    promos: [],
    settings: null,
    isSuper: false,
    bcastJob: null,
    bcastTimer: null,
    loading: false,
    loadedTabs: {},
    stockMode: "manual",
    host: null,
  };

  function h() { return adm.host; }
  function esc(v) { return h().esc(v); }
  function fmtInr(p) { return h().fmtInr(p); }
  function fmtDate(d) { return h().fmtDate(d); }
  function toast(m, t) { return h().toast(m, t); }
  function haptic(k) { return h().haptic(k); }
  function api(p, o) { return h().api(p, o); }

  function shortTime(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso).slice(0, 16);
      return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    } catch (_) { return String(iso).slice(0, 16); }
  }

  function catLabel(c) {
    const found = CAT_OPTIONS.find((x) => x[0] === c);
    return found ? found[1] : (c || "Root");
  }

  function subNavHtml() {
    const stats = (adm.overview && adm.overview.stats) || {};
    const tktCnt = Number(stats.open_tickets || 0);
    const payCnt = Number(stats.pending_payments || 0);
    return `
      <div class="adm-subnav" role="tablist" aria-label="Admin sections">
        ${SUBTABS.map(([id, label]) => {
          if (id === "broadcast" && !adm.isSuper) return "";
          let badge = "";
          if (id === "tickets" && tktCnt > 0) badge = `<span class="adm-pill-badge">${tktCnt}</span>`;
          if (id === "payments" && payCnt > 0) badge = `<span class="adm-pill-badge">${payCnt}</span>`;
          return `<button class="chip-btn ${adm.subtab === id ? "active" : ""}" data-adm-sub="${id}" type="button" role="tab">${label}${badge}</button>`;
        }).join("")}
      </div>`;
  }

  async function loadSubtab(tab, { silent = false } = {}) {
    if (!silent) {
      adm.loading = true;
      rerender();
    }
    try {
      if (tab === "overview") {
        const res = await api("/api/admin/overview");
        adm.overview = res;
        adm.isSuper = Boolean(res.is_super_admin);
        if (h().onBadgeUpdate) {
          h().onBadgeUpdate({
            open_tickets_count: res.stats.open_tickets || 0,
            pending_payments_count: res.stats.pending_payments || 0,
            maintenance_mode: Boolean(res.maintenance_mode),
          });
        }
      } else if (tab === "products" || tab === "stock") {
        const res = await api("/api/admin/products");
        adm.products = res.items || [];
      } else if (tab === "api") {
        const res = await api("/api/admin/panel-api");
        adm.panelApi = res;
        if (!adm.products.length) {
          const pr = await api("/api/admin/products");
          adm.products = pr.items || [];
        }
      } else if (tab === "tickets") {
        const res = await api(`/api/admin/tickets?status=${encodeURIComponent(adm.ticketFilter)}`);
        adm.tickets = res.items || [];
      } else if (tab === "payments") {
        const res = await api(`/api/admin/payments?status=${encodeURIComponent(adm.paymentFilter)}`);
        adm.payments = res.items || [];
      } else if (tab === "users") {
        const qs = new URLSearchParams();
        qs.set("filter", adm.userFilter || "all");
        if (adm.userQuery.trim()) qs.set("q", adm.userQuery.trim());
        const res = await api(`/api/admin/users?${qs.toString()}`);
        adm.users = res.items || [];
      } else if (tab === "promos") {
        const res = await api("/api/admin/promos");
        adm.promos = res.items || [];
      } else if (tab === "broadcast") {
        const res = await api("/api/admin/broadcast/status");
        adm.bcastJob = res.job || null;
        if (adm.bcastJob && adm.bcastJob.status === "running") startBcastPoll(adm.bcastJob.job_id);
      } else if (tab === "settings") {
        const res = await api("/api/admin/settings");
        adm.settings = res.settings || {};
        adm.isSuper = Boolean(res.is_super_admin);
      }
      adm.loadedTabs[tab] = true;
    } catch (err) {
      toast(err.message || "Could not load admin data.", "error");
    } finally {
      adm.loading = false;
    }
  }

  function renderOverview() {
    const o = adm.overview;
    if (!o) return `<div class="empty-state"><p>Loading dashboard…</p></div>`;
    const s = o.stats || {};
    return `
      <div class="adm-kpi-grid">
        <div class="adm-kpi"><span>Revenue</span><strong class="num">${esc(fmtInr(s.revenue_paise || 0))}</strong></div>
        <div class="adm-kpi"><span>Members</span><strong class="num">${Number(s.users || 0)}</strong></div>
        <div class="adm-kpi"><span>Keys Ready</span><strong class="num" style="color:var(--success);">${Number(s.available_keys || 0)}</strong></div>
        <div class="adm-kpi"><span>Keys Sold</span><strong class="num">${Number(s.sold_keys || 0)}</strong></div>
      </div>

      <div class="card">
        <div class="adm-row-between">
          <div>
            <div style="font-weight:700;font-size:15px;">Maintenance Mode</div>
            <div class="muted">${o.maintenance_mode ? "ON — buyers are paused" : "OFF — store is live"}</div>
          </div>
          <button class="btn ${o.maintenance_mode ? "btn-danger" : "btn-secondary"} btn-sm" data-adm-toggle-maint="${o.maintenance_mode ? "0" : "1"}" type="button">
            ${o.maintenance_mode ? "Turn OFF" : "Turn ON"}
          </button>
        </div>
      </div>

      <div class="adm-action-grid">
        <button class="adm-quick-card" data-adm-sub="tickets" type="button">
          <strong>${Number(s.open_tickets || 0)}</strong>
          <span>Open Tickets</span>
        </button>
        <button class="adm-quick-card" data-adm-sub="payments" type="button">
          <strong>${Number(s.pending_payments || 0)}</strong>
          <span>Pending Payments</span>
        </button>
        <button class="adm-quick-card" data-adm-sub="products" type="button">
          <strong>${Number(s.active_products || 0)} / ${Number(s.total_products || 0)}</strong>
          <span>Active Panels</span>
        </button>
        <button class="adm-quick-card" data-adm-sub="api" type="button">
          <strong style="color:${o.panel_api_configured ? "var(--success)" : "var(--gold)"};">${o.panel_api_configured ? "Connected" : "Not Set"}</strong>
          <span>Auto Key API</span>
        </button>
      </div>

      ${adm.isSuper ? `
        <div class="card">
          <div class="adm-row-between">
            <div>
              <div style="font-weight:700;">Database Backup</div>
              <div class="muted">Download full JSON snapshot</div>
            </div>
            <button class="btn btn-secondary btn-sm" data-adm-export="1" type="button">Export JSON</button>
          </div>
        </div>` : ""}

      <div class="card">
        <div class="adm-row-between" style="margin-bottom:8px;">
          <h3 class="card-title" style="margin:0;">Recent Admin Activity</h3>
          <button class="section-link" data-adm-refresh="overview" type="button">Refresh</button>
        </div>
        ${o.recent_logs && o.recent_logs.length ? o.recent_logs.map((lg) => `
          <div class="adm-log-row">
            <div>
              <div style="font-size:13.5px;font-weight:600;">${esc(lg.action)}</div>
              <div class="muted" style="font-size:12px;">${esc(lg.target)}</div>
            </div>
            <span class="muted" style="font-size:11.5px;white-space:nowrap;">${esc(shortTime(lg.timestamp))}</span>
          </div>`).join("") : `<p class="muted" style="margin:0;">No activity yet.</p>`}
      </div>`;
  }

  function renderProducts() {
    return `
      <div class="adm-row-between" style="margin-bottom:10px;">
        <h3 class="section-label" style="margin:0;">Panels (${adm.products.length})</h3>
        <button class="btn btn-primary btn-sm" data-adm-new-prod="1" type="button">+ New Panel</button>
      </div>
      ${adm.products.length ? `<div class="adm-grid-list">${adm.products.map((p) => `
        <div class="card adm-prod-card">
          <div class="adm-row-between" style="gap:8px;align-items:flex-start;">
            <div style="min-width:0;flex:1;">
              <div style="font-weight:700;font-size:15.5px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span>${esc(p.name)}</span>
                <span class="badge ${p.is_active ? "badge-in" : "badge-out"}">${p.is_active ? "Active" : "Hidden"}</span>
              </div>
              <div class="muted" style="margin-top:2px;">${esc(catLabel(p.type))} · ${p.plans.length} plans · ${p.total_stock} stock</div>
            </div>
            <span class="badge badge-soft">#${p.id}</span>
          </div>
          <div class="row-actions" style="margin-top:10px;">
            <button class="btn btn-secondary btn-sm" data-adm-edit-prod="${p.id}" type="button">Edit</button>
            <button class="btn btn-primary btn-sm" data-adm-plans-prod="${p.id}" type="button">Plans (${p.plans.length})</button>
            <button class="btn btn-secondary btn-sm" data-adm-toggle-prod="${p.id}" data-active="${p.is_active ? "1" : "0"}" type="button">${p.is_active ? "Hide" : "Show"}</button>
          </div>
        </div>`).join("")}</div>` : `
        <div class="empty-state">
          <h3>No panels yet</h3>
          <p>Tap + New Panel to add your first Root, Non-Root, iOS, or PC panel.</p>
        </div>`}`;
  }

  function renderStock() {
    const planOptions = [];
    const apiPlanOptions = [];
    adm.products.forEach((p) => {
      p.plans.forEach((pl) => {
        const base = `${p.name} — ${pl.duration} (${fmtInr(pl.price_paise)}) · ${pl.stock} left`;
        planOptions.push({
          id: pl.id,
          label: `${base}${pl.api_enabled ? ` · API #${pl.api_product_id}` : ""}`,
        });
        if (pl.api_enabled && pl.api_product_id) {
          apiPlanOptions.push({
            id: pl.id,
            api_id: pl.api_product_id,
            label: `${p.name} — ${pl.duration} · API #${pl.api_product_id}`,
          });
        }
      });
    });
    const mode = adm.stockMode || "manual";
    return `
      <div class="chips-row" style="margin-bottom:10px;">
        <button class="chip-btn ${mode === "manual" ? "active" : ""}" data-adm-stock-mode="manual" type="button">Manual Keys</button>
        <button class="chip-btn ${mode === "api" ? "active" : ""}" data-adm-stock-mode="api" type="button">Direct API Gen</button>
      </div>

      ${mode === "manual" ? `
        <div class="card">
          <h3 class="card-title">Add Manual Keys</h3>
          ${planOptions.length ? `
            <label class="adm-lbl" for="adm-stock-plan">Select Plan</label>
            <select id="adm-stock-plan" class="field-input" style="margin-bottom:10px;">
              ${planOptions.map((o) => `<option value="${o.id}">${esc(o.label)}</option>`).join("")}
            </select>
            <label class="adm-lbl" for="adm-stock-keys">Keys (one per line)</label>
            <textarea id="adm-stock-keys" class="field-textarea" style="min-height:115px;font-family:var(--mono);font-size:12.5px;" placeholder="KEY-XXXX-1111&#10;KEY-XXXX-2222&#10;KEY-XXXX-3333"></textarea>
            <button class="btn btn-primary btn-block" style="margin-top:10px;" data-adm-add-keys="1" type="button">Add Keys to Stock</button>
          ` : `<p class="muted" style="margin:0;">Create a panel and plan first in Products.</p>`}
        </div>` : `
        <div class="card">
          <h3 class="card-title">Direct Generate from Auto Key API</h3>
          ${apiPlanOptions.length ? `
            <label class="adm-lbl" for="adm-gen-plan">API-Linked Plan</label>
            <select id="adm-gen-plan" class="field-input" style="margin-bottom:9px;">
              ${apiPlanOptions.map((o) => `<option value="${o.id}">${esc(o.label)}</option>`).join("")}
            </select>
            <label class="adm-lbl" for="adm-gen-qty">Quantity (1 – 10)</label>
            <input id="adm-gen-qty" class="field-input" type="number" min="1" max="10" value="1" style="margin-bottom:10px;" />
            <button class="btn btn-primary btn-block" data-adm-gen-keys="1" type="button">Generate &amp; Save to Stock</button>
          ` : `<p class="muted" style="margin:0;">No plan linked to Auto API yet. Open <strong>Products → Plans</strong> to link an API product using the live search picker.</p>`}
        </div>`}

      <div class="card">
        <h3 class="card-title">Manage Stock &amp; Delete Keys</h3>
        ${adm.products.length ? adm.products.map((p) => `
          <div class="adm-stock-group">
            <div style="font-weight:700;font-size:14px;margin-bottom:5px;">${esc(p.name)} <span class="muted">(${esc(catLabel(p.type))})</span></div>
            ${p.plans.length ? p.plans.map((pl) => `
              <div class="adm-row-between" style="padding:5px 0;font-size:13px;gap:8px;">
                <div style="min-width:0;flex:1;">
                  <div><strong>${esc(pl.duration)}</strong> · ${esc(fmtInr(pl.price_paise))} ${pl.api_enabled ? `<span class="badge badge-in" style="margin-left:4px;">API #${esc(pl.api_product_id)}</span>` : ""}</div>
                  <div class="muted" style="font-size:11.5px;">${pl.stock} ready · ${pl.sold} sold</div>
                </div>
                <button class="btn btn-secondary btn-sm" data-adm-manage-keys="${pl.id}" data-plan-label="${esc(p.name + " · " + pl.duration)}" type="button">Keys</button>
              </div>`).join("") : `<div class="muted" style="font-size:12.5px;">No plans added.</div>`}
          </div>`).join("") : `<p class="muted" style="margin:0;">No products yet.</p>`}
      </div>`;
  }

  function renderApi() {
    const info = adm.panelApi || {};
    return `
      <div class="card">
        <div class="adm-row-between" style="margin-bottom:8px;">
          <div>
            <h3 class="card-title" style="margin:0;">AnixMods Auto Key API</h3>
            <div class="muted">${info.configured ? `Connected (${esc(info.key_hint || "key saved")})` : "Not connected yet"}</div>
          </div>
          <span class="badge ${info.configured ? "badge-in" : "badge-out"}">${info.configured ? "Active" : "Off"}</span>
        </div>
        ${info.error ? `<div class="notice-banner notice-warn" style="margin:8px 0;">${esc(info.error)}</div>` : ""}
        ${adm.panelBalance !== null ? `<div class="adm-balance-box">API Wallet Balance: <strong>$${esc(adm.panelBalance)}</strong></div>` : ""}
        <div class="row-actions" style="margin-top:8px;">
          <button class="btn btn-secondary btn-sm" data-adm-api-bal="1" type="button" ${!info.configured ? "disabled" : ""}>Check Balance</button>
          <button class="btn btn-primary btn-sm" data-adm-api-cat="1" type="button" ${!info.configured ? "disabled" : ""}>Load Catalog</button>
        </div>
      </div>

      ${adm.isSuper ? `
        <div class="card">
          <h3 class="card-title">API Credentials (Encrypted)</h3>
          <label class="adm-lbl" for="adm-api-base">Base URL</label>
          <input id="adm-api-base" class="field-input" type="url" value="${esc(info.base_url || "https://anixmodspanel.lol")}" style="margin-bottom:9px;" />
          <label class="adm-lbl" for="adm-api-key">Bearer API Key (leave blank to keep current)</label>
          <input id="adm-api-key" class="field-input" type="password" autocomplete="off" placeholder="sp_sk_live_..." style="margin-bottom:10px;" />
          <div class="row-actions">
            <button class="btn btn-primary btn-sm" data-adm-api-save="1" type="button">Save &amp; Verify</button>
            ${info.configured ? `<button class="btn btn-danger btn-sm" data-adm-api-del="1" type="button">Remove Key</button>` : ""}
          </div>
        </div>` : `<div class="card"><p class="muted" style="margin:0;">Only Super Admins can edit API credentials.</p></div>`}

      ${adm.panelCatalog && adm.panelCatalog.length ? (() => {
        const q = String(adm.catalogQuery || "").trim().toLowerCase();
        const filtered = q
          ? adm.panelCatalog.filter((it) =>
              String(it.id || "").toLowerCase().includes(q)
              || String(it.name || it.product_name || "").toLowerCase().includes(q)
              || String(it.duration || it.validity || "").toLowerCase().includes(q)
            )
          : adm.panelCatalog;
        return `
        <div class="card">
          <div class="adm-row-between" style="margin-bottom:8px;">
            <h3 class="card-title" style="margin:0;">Live Catalog (${filtered.length} / ${adm.panelCatalog.length})</h3>
            <button class="section-link" data-adm-api-cat-refresh="1" type="button">Refresh</button>
          </div>
          <input id="adm-cat-search" class="field-input" type="search" placeholder="Type name, ID, or duration to filter…" value="${esc(adm.catalogQuery || "")}" style="margin-bottom:9px;" />
          <div class="adm-catalog-list" id="adm-cat-list">
            ${filtered.length ? filtered.map((it) => `
              <div class="adm-log-row">
                <div style="min-width:0;flex:1;">
                  <div style="font-size:13.5px;font-weight:700;">${esc(it.name || it.product_name || "Product")}</div>
                  <div class="muted" style="font-size:12px;margin-top:2px;">
                    <code>#${esc(it.id)}</code> · ${esc(it.duration || it.validity || "Duration N/A")} · <strong>$${esc(it.price || "0")}</strong> · Stock: <span style="color:${it.in_stock === false ? "var(--danger)" : "var(--success)"};">${esc(it.stock || (it.in_stock === false ? "Out" : "In Stock"))}</span>${it.category ? ` · ${esc(it.category)}` : ""}
                  </div>
                </div>
                <button class="btn btn-secondary btn-sm" data-adm-copy-api-id="${esc(it.id)}" type="button">Copy ID</button>
              </div>`).join("") : `<p class="muted" style="margin:8px 0;">No matching products.</p>`}
          </div>
        </div>`;
      })() : ""}`;
  }

  function renderTickets() {
    return `
      <div class="chips-row" style="margin-bottom:10px;">
        ${[["OPEN", "Open"], ["CLOSED", "Closed"], ["ALL", "All"]].map(([k, l]) => `
          <button class="chip-btn ${adm.ticketFilter === k ? "active" : ""}" data-adm-tkt-filter="${k}" type="button">${l}</button>
        `).join("")}
      </div>
      ${adm.tickets.length ? adm.tickets.map((t) => `
        <div class="card">
          <div class="adm-row-between" style="margin-bottom:6px;">
            <div>
              <strong>#${t.id} · ${esc(t.first_name)}</strong>
              <div class="muted" style="font-size:12px;">${t.username ? `@${esc(t.username)} · ` : ""}ID ${t.user_id} · ${esc(t.source)} · ${esc(shortTime(t.created_at))}</div>
            </div>
            <span class="badge ${t.status === "OPEN" ? "badge-gold" : "badge-in"}">${esc(t.status)}</span>
          </div>
          <div class="adm-quote">${esc(t.message)}</div>
          ${t.reply ? `<div class="muted" style="margin-top:8px;font-size:13px;"><strong>Reply:</strong> ${esc(t.reply)}</div>` : ""}
          ${t.status === "OPEN" ? `
            <div style="margin-top:10px;">
              <button class="btn btn-primary btn-sm btn-block" data-adm-reply-tkt="${t.id}" type="button">Reply on Telegram</button>
            </div>` : ""}
        </div>`).join("") : `<div class="empty-state"><h3>No ${adm.ticketFilter.toLowerCase()} tickets</h3><p>All caught up.</p></div>`}`;
  }

  function renderPayments() {
    return `
      <div class="chips-row" style="margin-bottom:10px;">
        ${[["OPEN", "Pending"], ["APPROVED", "Approved"], ["REJECTED", "Rejected"], ["ALL", "All"]].map(([k, l]) => `
          <button class="chip-btn ${adm.paymentFilter === k ? "active" : ""}" data-adm-pay-filter="${k}" type="button">${l}</button>
        `).join("")}
      </div>
      ${adm.payments.length ? adm.payments.map((req) => `
        <div class="card">
          <div class="adm-row-between" style="margin-bottom:6px;">
            <div>
              <strong>#${req.id} · ${esc(req.first_name)}</strong>
              <div class="muted" style="font-size:12px;">${req.username ? `@${esc(req.username)} · ` : ""}ID ${req.user_id} · ${esc(req.gateway.toUpperCase())}</div>
            </div>
            <span class="badge ${req.status === "APPROVED" ? "badge-in" : (req.status === "REJECTED" ? "badge-out" : "badge-gold")}">${esc(req.status)}</span>
          </div>
          <div class="adm-row-between" style="font-size:13px;margin-bottom:6px;">
            <span>Amount: <strong>${esc(fmtInr(req.amount_paise))}</strong></span>
            <span class="muted">${esc(req.order_type)}${req.plan_id ? ` · Plan #${req.plan_id}` : ""}</span>
          </div>
          ${req.order_id ? `<div class="muted" style="font-size:12px;font-family:var(--mono);">Order: ${esc(req.order_id)}</div>` : ""}
          ${req.utr ? `<div class="muted" style="font-size:12px;font-family:var(--mono);">UTR: ${esc(req.utr)}</div>` : ""}
          ${["PENDING", "PAID_NO_STOCK"].includes(req.status) ? `
            <div class="row-actions" style="margin-top:10px;">
              <button class="btn btn-primary btn-sm" data-adm-approve-pay="${req.id}" data-amt="${(req.amount_paise / 100).toFixed(2)}" type="button">Approve</button>
              <button class="btn btn-danger btn-sm" data-adm-reject-pay="${req.id}" type="button">Reject</button>
            </div>` : ""}
        </div>`).join("") : `<div class="empty-state"><h3>No matching payments</h3><p>Nothing awaiting review.</p></div>`}`;
  }

  function renderUsers() {
    return `
      <div class="input-row" style="margin-bottom:9px;">
        <input id="adm-user-search" class="field-input" type="search" placeholder="Search by ID, @username, or name…" value="${esc(adm.userQuery)}" />
        <button class="btn btn-primary btn-sm" data-adm-user-search-go="1" type="button">Find</button>
      </div>
      <div class="chips-row" style="margin-bottom:10px;">
        ${[["all", "All"], ["resellers", "Resellers"], ["staff", "Staff"], ["banned", "Banned"]].map(([k, l]) => `
          <button class="chip-btn ${adm.userFilter === k ? "active" : ""}" data-adm-user-filter="${k}" type="button">${l}</button>
        `).join("")}
      </div>
      ${adm.users.length ? `<div class="group-card">${adm.users.map((u) => `
        <button class="list-row" data-adm-open-user="${u.id}" type="button">
          <div class="row-main">
            <div class="row-title" style="font-size:14.5px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span>${esc(u.first_name)}</span>
              ${u.is_super_admin ? `<span class="badge badge-in">Owner</span>` : ""}
              ${!u.is_super_admin && u.is_staff ? `<span class="badge badge-soft">Staff</span>` : ""}
              ${u.is_reseller ? `<span class="badge badge-gold">${esc(u.reseller_discount)}%</span>` : ""}
              ${u.is_banned ? `<span class="badge badge-out">Banned</span>` : ""}
            </div>
            <div class="row-sub">${u.username ? `@${esc(u.username)} · ` : ""}ID ${u.id} · Wallet ${esc(fmtInr(u.balance_paise))} · Spent ${esc(fmtInr(u.total_spent_paise))}</div>
          </div>
          <span class="badge badge-soft">${u.keys_count} keys</span>
        </button>`).join("")}</div>` : `<div class="empty-state"><p>No users found.</p></div>`}`;
  }

  function renderPromos() {
    return `
      <div class="card">
        <h3 class="card-title">Create Promo Code</h3>
        <div class="adm-form-grid">
          <input id="adm-promo-code" class="field-input" type="text" placeholder="CODE2026" style="text-transform:uppercase;" />
          <input id="adm-promo-reward" class="field-input" type="number" min="1" placeholder="Reward ₹" />
          <input id="adm-promo-uses" class="field-input" type="number" min="1" placeholder="Max uses" />
        </div>
        <button class="btn btn-primary btn-block" style="margin-top:10px;" data-adm-create-promo="1" type="button">Create Promo</button>
      </div>
      <div class="card">
        <h3 class="card-title">Active Promos (${adm.promos.length})</h3>
        ${adm.promos.length ? adm.promos.map((pr) => `
          <div class="adm-log-row">
            <div>
              <div style="font-weight:700;font-family:var(--mono);">${esc(pr.code)}</div>
              <div class="muted" style="font-size:12px;">${esc(fmtInr(pr.reward_paise))} · Used ${pr.current_uses} / ${pr.max_uses}</div>
            </div>
            <button class="btn btn-danger btn-sm" data-adm-del-promo="${esc(pr.code)}" type="button">Delete</button>
          </div>`).join("") : `<p class="muted" style="margin:0;">No promo codes created yet.</p>`}
      </div>`;
  }

  function renderBroadcast() {
    const j = adm.bcastJob;
    const pct = j && j.total > 0 ? Math.min(100, Math.round(((j.sent + j.failed) / j.total) * 100)) : 0;
    return `
      <div class="card">
        <h3 class="card-title">Send Broadcast</h3>
        <label class="adm-lbl" for="adm-bc-aud">Audience</label>
        <select id="adm-bc-aud" class="field-input" style="margin-bottom:9px;">
          <option value="all">All Members</option>
          <option value="buyers">Buyers Only</option>
          <option value="failed">Retry Failed Users</option>
        </select>
        <label class="adm-lbl" for="adm-bc-text">Message (HTML supported)</label>
        <textarea id="adm-bc-text" class="field-textarea" style="min-height:110px;" placeholder="<b>New Update!</b>&#10;Stock restocked. Tap below to buy."></textarea>
        <label class="adm-lbl" for="adm-bc-photo" style="margin-top:9px;">Optional Photo URL (https://...)</label>
        <input id="adm-bc-photo" class="field-input" type="url" placeholder="https://..." />
        <div class="adm-form-grid" style="margin-top:9px;">
          <input id="adm-bc-b1t" class="field-input" type="text" placeholder="Button 1 text" />
          <input id="adm-bc-b1u" class="field-input" type="url" placeholder="Button 1 https://..." />
          <input id="adm-bc-b2t" class="field-input" type="text" placeholder="Button 2 text" />
          <input id="adm-bc-b2u" class="field-input" type="url" placeholder="Button 2 https://..." />
        </div>
        <button class="btn btn-primary btn-block" style="margin-top:12px;" data-adm-send-bc="1" type="button">Send Broadcast Now</button>
      </div>

      ${j ? `
        <div class="card">
          <div class="adm-row-between" style="margin-bottom:6px;">
            <strong>Last Job (${esc(j.audience)})</strong>
            <span class="badge ${j.status === "running" ? "badge-gold" : "badge-in"}">${esc(j.status.toUpperCase())}</span>
          </div>
          <div class="adm-progress"><div class="adm-progress-fill" style="width:${pct}%;"></div></div>
          <div class="adm-row-between muted" style="font-size:12.5px;margin-top:6px;">
            <span>Sent: ${j.sent} · Failed: ${j.failed}</span>
            <span>${j.sent + j.failed} / ${j.total} (${pct}%)</span>
          </div>
        </div>` : ""}`;
  }

  function renderSettings() {
    const s = adm.settings || {};
    const p = s.payment || {};
    return `
      <div class="card">
        <h3 class="card-title">Store &amp; Guide Settings</h3>
        <label class="adm-lbl">Brand Name</label>
        <input id="adm-s-brand" class="field-input" value="${esc(s.global_brand_name || "")}" style="margin-bottom:8px;" />
        <label class="adm-lbl">Support Username (@handle)</label>
        <input id="adm-s-sup" class="field-input" value="${esc(s.support_user || "")}" style="margin-bottom:8px;" />
        <label class="adm-lbl">Download / APK Channel Link</label>
        <input id="adm-s-chan" class="field-input" value="${esc(s.global_channel_link || "")}" style="margin-bottom:8px;" />
        <label class="adm-lbl">Setup Tutorial Link / Video URL</label>
        <input id="adm-s-howvid" class="field-input" value="${esc(s.how_to_video || "")}" style="margin-bottom:8px;" />
        <label class="adm-lbl">Setup Guide Caption</label>
        <textarea id="adm-s-setcap" class="field-textarea" style="margin-bottom:8px;">${esc(s.setup_video_caption || "")}</textarea>
        <label class="adm-lbl">FAQ Text</label>
        <textarea id="adm-s-faq" class="field-textarea" style="margin-bottom:8px;">${esc(s.faq_text || "")}</textarea>
        <label class="adm-lbl">Terms of Service</label>
        <textarea id="adm-s-tos" class="field-textarea" style="margin-bottom:8px;">${esc(s.tos_text || "")}</textarea>
        <label class="adm-check"><input id="adm-s-seton" type="checkbox" ${s.setup_video_enabled !== false ? "checked" : ""} /> <span>Send setup video on new /start</span></label>
        <label class="adm-check"><input id="adm-s-maint" type="checkbox" ${s.maintenance_mode ? "checked" : ""} /> <span>Maintenance mode (pause purchases)</span></label>
        <button class="btn btn-primary btn-block" style="margin-top:10px;" data-adm-save-settings="1" type="button">Save Store Settings</button>
      </div>

      ${adm.isSuper ? `
        <div class="card">
          <h3 class="card-title">Payment Gateways (Encrypted)</h3>
          <label class="adm-lbl">Active Gateway</label>
          <select id="adm-p-gw" class="field-input" style="margin-bottom:8px;">
            <option value="fam" ${p.payment_gateway !== "razorpay" ? "selected" : ""}>FamPay / UPI QR + Gmail</option>
            <option value="razorpay" ${p.payment_gateway === "razorpay" ? "selected" : ""}>Razorpay Dynamic UPI QR</option>
          </select>
          <label class="adm-lbl">UPI ID</label>
          <input id="adm-p-upi" class="field-input" value="${esc(p.upi_id || "")}" style="margin-bottom:8px;" />
          <label class="adm-lbl">Payee / QR Name</label>
          <input id="adm-p-payee" class="field-input" value="${esc(p.payee_name || "")}" style="margin-bottom:8px;" />
          <label class="adm-lbl">Gmail IMAP Username ${p.gmail_connected ? `<span class="badge badge-in">Connected</span>` : ""}</label>
          <input id="adm-p-guser" class="field-input" value="${esc(p.gmail_username || "")}" placeholder="you@gmail.com" style="margin-bottom:8px;" />
          <label class="adm-lbl">Gmail App Password (leave blank to keep)</label>
          <input id="adm-p-gpass" class="field-input" type="password" autocomplete="off" placeholder="16-char app password" style="margin-bottom:8px;" />
          <label class="adm-lbl">Razorpay Key ID ${p.razorpay_connected ? `<span class="badge badge-in">Connected</span>` : ""}</label>
          <input id="adm-p-rkid" class="field-input" value="${esc(p.razorpay_key_id || "")}" placeholder="rzp_live_..." style="margin-bottom:8px;" />
          <label class="adm-lbl">Razorpay Key Secret (leave blank to keep)</label>
          <input id="adm-p-rksec" class="field-input" type="password" autocomplete="off" placeholder="Key Secret" style="margin-bottom:10px;" />
          <button class="btn btn-primary btn-block" data-adm-save-pay="1" type="button">Save Payment Settings</button>
        </div>` : ""}`;
  }

  function renderAdminView() {
    let body = "";
    if (adm.loading) {
      body = `
        <div class="skel-list" style="margin-top:4px;">
          <div class="skeleton skel-row"></div>
          <div class="skeleton skel-row"></div>
          <div class="skeleton skel-row"></div>
        </div>`;
    } else if (adm.subtab === "overview") body = renderOverview();
    else if (adm.subtab === "products") body = renderProducts();
    else if (adm.subtab === "stock") body = renderStock();
    else if (adm.subtab === "api") body = renderApi();
    else if (adm.subtab === "tickets") body = renderTickets();
    else if (adm.subtab === "payments") body = renderPayments();
    else if (adm.subtab === "users") body = renderUsers();
    else if (adm.subtab === "promos") body = renderPromos();
    else if (adm.subtab === "broadcast") body = renderBroadcast();
    else if (adm.subtab === "settings") body = renderSettings();
    return `${subNavHtml()}<div class="adm-body">${body}</div>`;
  }

  function rerender() {
    const c = document.getElementById("view-container");
    if (!c) return;
    c.innerHTML = renderAdminView();
    const catInp = document.getElementById("adm-cat-search");
    if (catInp) {
      catInp.addEventListener("input", () => {
        adm.catalogQuery = catInp.value;
        const pos = catInp.selectionStart || catInp.value.length;
        rerender();
        const nextInp = document.getElementById("adm-cat-search");
        if (nextInp) {
          nextInp.focus();
          try { nextInp.setSelectionRange(pos, pos); } catch (_) {}
        }
      });
    }
  }

  async function ensureCatalogLoaded(force = false) {
    if (!force && adm.panelCatalog && adm.panelCatalog.length) return adm.panelCatalog;
    if (adm.catalogLoading) return adm.panelCatalog || [];
    adm.catalogLoading = true;
    try {
      const res = await api(`/api/admin/panel-api/catalog${force ? "?refresh=1" : ""}`);
      adm.panelCatalog = res.items || [];
      return adm.panelCatalog;
    } catch (_) {
      return adm.panelCatalog || [];
    } finally {
      adm.catalogLoading = false;
    }
  }

  function attachApiAutocomplete(inputEl, dropEl, onSelect) {
    if (!inputEl || !dropEl) return;

    function renderMatches() {
      const q = inputEl.value.trim().toLowerCase();
      const catalog = adm.panelCatalog || [];
      if (!catalog.length) {
        dropEl.innerHTML = adm.catalogLoading
          ? `<div class="api-ac-empty">Loading API catalog…</div>`
          : `<div class="api-ac-empty">Type an ID manually or connect Auto Key API.</div>`;
        dropEl.classList.remove("hidden");
        return;
      }
      const matches = q
        ? catalog.filter((it) =>
            String(it.id || "").toLowerCase().includes(q)
            || String(it.name || "").toLowerCase().includes(q)
            || String(it.duration || "").toLowerCase().includes(q)
          )
        : catalog;
      const shown = matches.slice(0, 14);
      if (!shown.length) {
        dropEl.innerHTML = `<div class="api-ac-empty">No API product matching "${esc(inputEl.value.trim())}"</div>`;
      } else {
        dropEl.innerHTML = shown.map((it) => `
          <button class="api-ac-item" type="button" data-pick-id="${esc(it.id)}" data-pick-name="${esc(it.name || "")}" data-pick-dur="${esc(it.duration || "")}" data-pick-price="${esc(it.price || "")}">
            <div class="api-ac-main">
              <strong>${esc(it.name || "Product")}</strong>
              <span class="api-ac-meta">#${esc(it.id)} · ${esc(it.duration || "Duration N/A")}${it.price ? ` · $${esc(it.price)}` : ""}${it.stock ? ` · Stock: ${esc(it.stock)}` : ""}${it.category ? ` · ${esc(it.category)}` : ""}</span>
            </div>
            <span class="badge ${it.in_stock === false ? "badge-out" : "badge-in"}">${it.in_stock === false ? "Out" : "Ready"}</span>
          </button>`).join("");
      }
      dropEl.classList.remove("hidden");
    }

    inputEl.addEventListener("focus", async () => {
      renderMatches();
      if (!adm.panelCatalog || !adm.panelCatalog.length) {
        await ensureCatalogLoaded(false);
        if (document.activeElement === inputEl) renderMatches();
      }
    });
    inputEl.addEventListener("input", () => renderMatches());
    dropEl.addEventListener("mousedown", (e) => {
      const btn = e.target.closest("[data-pick-id]");
      if (!btn) return;
      e.preventDefault();
      const picked = {
        id: btn.dataset.pickId,
        name: btn.dataset.pickName,
        duration: btn.dataset.pickDur,
        price: btn.dataset.pickPrice,
      };
      inputEl.value = picked.id;
      dropEl.classList.add("hidden");
      if (onSelect) onSelect(picked);
    });
    dropEl.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-pick-id]");
      if (!btn) return;
      const picked = {
        id: btn.dataset.pickId,
        name: btn.dataset.pickName,
        duration: btn.dataset.pickDur,
        price: btn.dataset.pickPrice,
      };
      inputEl.value = picked.id;
      dropEl.classList.add("hidden");
      if (onSelect) onSelect(picked);
    });
    inputEl.addEventListener("blur", () => {
      setTimeout(() => dropEl.classList.add("hidden"), 180);
    });
  }

  function startBcastPoll(jobId) {
    clearInterval(adm.bcastTimer);
    adm.bcastTimer = setInterval(async () => {
      try {
        const res = await api(`/api/admin/broadcast/status?job_id=${encodeURIComponent(jobId)}`);
        adm.bcastJob = res.job;
        if (adm.subtab === "broadcast") rerender();
        if (!res.job || res.job.status !== "running") {
          clearInterval(adm.bcastTimer);
          adm.bcastTimer = null;
        }
      } catch (_) {
        clearInterval(adm.bcastTimer);
        adm.bcastTimer = null;
      }
    }, 1800);
  }

  function openProductEditor(prod) {
    const isNew = !prod;
    const p = prod || { name: "", type: "root", description: "", emoji_id: "", emoji_fallback: "", download_link: "", media_url: "", media_type: "", demo_url: "", demo_type: "", is_active: true };
    h().openSheet({
      title: isNew ? "New Panel" : `Edit #${p.id} · ${p.name}`,
      bodyHtml: `
        <label class="adm-lbl">Panel Name</label>
        <input id="pf-name" class="field-input" value="${esc(p.name)}" placeholder="DRIP CLIENT" style="margin-bottom:8px;" />
        <label class="adm-lbl">Category</label>
        <select id="pf-cat" class="field-input" style="margin-bottom:8px;">
          ${CAT_OPTIONS.map(([k, l]) => `<option value="${k}" ${p.type === k ? "selected" : ""}>${l}</option>`).join("")}
        </select>
        <label class="adm-lbl">Description (HTML allowed)</label>
        <textarea id="pf-desc" class="field-textarea" style="min-height:95px;margin-bottom:8px;">${esc(p.description)}</textarea>
        <div class="adm-form-grid" style="margin-bottom:8px;">
          <div>
            <label class="adm-lbl">Custom Emoji ID</label>
            <input id="pf-eid" class="field-input" value="${esc(p.emoji_id)}" placeholder="537089..." />
          </div>
          <div>
            <label class="adm-lbl">Fallback Emoji</label>
            <input id="pf-efb" class="field-input" value="${esc(p.emoji_fallback)}" placeholder="🎮" />
          </div>
        </div>
        <label class="adm-lbl">APK / Download Link (https://...)</label>
        <input id="pf-dl" class="field-input" value="${esc(p.download_link)}" placeholder="https://t.me/..." style="margin-bottom:8px;" />
        <label class="adm-lbl">Media URL or Telegram file_id</label>
        <input id="pf-media" class="field-input" value="${esc(p.media_url)}" placeholder="Leave blank or paste URL/file_id" style="margin-bottom:8px;" />
        <label class="adm-lbl">Demo Video URL or file_id</label>
        <input id="pf-demo" class="field-input" value="${esc(p.demo_url)}" placeholder="Leave blank or paste URL/file_id" style="margin-bottom:8px;" />
        <label class="adm-check"><input id="pf-active" type="checkbox" ${p.is_active ? "checked" : ""} /> <span>Visible in store</span></label>`,
      footerHtml: `
        <button class="btn btn-primary btn-block" id="pf-save-btn" type="button">${isNew ? "Create Panel" : "Save Changes"}</button>
        ${!isNew ? `<button class="btn btn-danger btn-block" id="pf-del-btn" style="margin-top:8px;" type="button">Delete Panel</button>` : ""}`,
    });

    document.getElementById("pf-save-btn").onclick = async () => {
      const payload = {
        name: document.getElementById("pf-name").value.trim(),
        type: document.getElementById("pf-cat").value,
        description: document.getElementById("pf-desc").value,
        emoji_id: document.getElementById("pf-eid").value.trim(),
        emoji_fallback: document.getElementById("pf-efb").value.trim(),
        download_link: document.getElementById("pf-dl").value.trim(),
        media_url: document.getElementById("pf-media").value.trim(),
        demo_url: document.getElementById("pf-demo").value.trim(),
        is_active: document.getElementById("pf-active").checked,
      };
      try {
        if (isNew) await api("/api/admin/products", { method: "POST", body: payload });
        else await api(`/api/admin/products/${p.id}`, { method: "PATCH", body: payload });
        haptic("success");
        toast(isNew ? "Panel created!" : "Panel updated!", "success");
        h().closeSheet();
        await loadSubtab("products");
        rerender();
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
    };

    const delBtn = document.getElementById("pf-del-btn");
    if (delBtn) {
      delBtn.onclick = async () => {
        const ok = await h().confirmAction(`Delete "${p.name}" and all its plans & keys?`);
        if (!ok) return;
        try {
          await api(`/api/admin/products/${p.id}`, { method: "DELETE" });
          haptic("success");
          toast("Panel deleted.", "success");
          h().closeSheet();
          await loadSubtab("products");
          rerender();
          if (h().refreshStore) h().refreshStore();
        } catch (err) { toast(err.message, "error"); }
      };
    }
  }

  function openPlansSheet(prod) {
    h().openSheet({
      title: `Plans · ${prod.name}`,
      bodyHtml: `
        <div id="adm-plans-list">
          ${prod.plans.length ? prod.plans.map((pl) => `
            <div class="card" style="padding:10px 12px;margin-bottom:8px;">
              <div class="adm-row-between">
                <div>
                  <strong>${esc(pl.duration)}</strong> · ${esc(fmtInr(pl.price_paise))}
                  <div class="muted" style="font-size:12px;">Stock: ${pl.stock} ready · ${pl.sold} sold ${pl.api_enabled ? `· <span style="color:var(--primary);">Auto API #${esc(pl.api_product_id)}</span>` : ""}</div>
                </div>
                <button class="btn btn-danger btn-sm" data-adm-del-plan="${pl.id}" data-prod-id="${prod.id}" type="button">Del</button>
              </div>
              <div class="api-ac-wrap" style="margin-top:8px;">
                <div class="input-row">
                  <input id="pl-api-${pl.id}" class="field-input" value="${esc(pl.api_product_id)}" placeholder="Search API name or ID…" autocomplete="off" style="font-size:12.5px;" />
                  <button class="btn btn-primary btn-sm" data-adm-link-plan="${pl.id}" data-prod-id="${prod.id}" type="button">Save</button>
                </div>
                <div id="pl-api-drop-${pl.id}" class="api-ac-drop hidden"></div>
              </div>
              <div id="pl-api-sel-${pl.id}" class="muted" style="font-size:11.5px;margin-top:4px;">${pl.api_product_name ? `Linked: ${esc(pl.api_product_name)}` : "Type to search live AnixMods catalog"}</div>
            </div>`).join("") : `<p class="muted">No plans yet.</p>`}
        </div>
        <div class="card" style="margin-top:10px;">
          <h4 style="margin:0 0 8px;">Add New Plan</h4>
          <div class="adm-form-grid">
            <input id="np-dur" class="field-input" placeholder="e.g. 1 Day, 12 Hours" />
            <input id="np-price" class="field-input" type="number" min="0" step="1" placeholder="Price ₹" />
          </div>
          <div class="api-ac-wrap" style="margin-top:8px;">
            <input id="np-api" class="field-input" placeholder="Optional: type API product name or ID…" autocomplete="off" />
            <div id="np-api-drop" class="api-ac-drop hidden"></div>
          </div>
          <div id="np-api-sel" class="muted" style="font-size:11.5px;margin-top:4px;"></div>
          <button class="btn btn-primary btn-block" style="margin-top:9px;" id="np-add-btn" type="button">+ Add Plan</button>
        </div>`,
    });

    // Warm catalog in background so autocomplete pops up instantly when typing
    ensureCatalogLoaded(false).catch(() => {});

    let pickedNewName = "";
    attachApiAutocomplete(
      document.getElementById("np-api"),
      document.getElementById("np-api-drop"),
      (it) => {
        pickedNewName = it.name || "";
        const sel = document.getElementById("np-api-sel");
        if (sel) sel.textContent = `Selected: #${it.id} · ${it.name}${it.duration ? ` (${it.duration})` : ""}${it.price ? ` · $${it.price}` : ""}`;
        const durEl = document.getElementById("np-dur");
        if (durEl && !durEl.value.trim() && it.duration) durEl.value = it.duration;
      },
    );

    prod.plans.forEach((pl) => {
      attachApiAutocomplete(
        document.getElementById(`pl-api-${pl.id}`),
        document.getElementById(`pl-api-drop-${pl.id}`),
        (it) => {
          const sel = document.getElementById(`pl-api-sel-${pl.id}`);
          if (sel) sel.textContent = `Selected: #${it.id} · ${it.name}${it.duration ? ` (${it.duration})` : ""}${it.price ? ` · $${it.price}` : ""} — tap Save to link`;
          const inp = document.getElementById(`pl-api-${pl.id}`);
          if (inp) inp.dataset.apiName = it.name || "";
        },
      );
    });

    document.getElementById("np-add-btn").onclick = async () => {
      try {
        const res = await api(`/api/admin/products/${prod.id}/plans`, {
          method: "POST",
          body: {
            duration: document.getElementById("np-dur").value.trim(),
            price_rupees: Number(document.getElementById("np-price").value),
            api_product_id: document.getElementById("np-api").value.trim(),
            api_product_name: pickedNewName,
          },
        });
        haptic("success");
        toast("Plan added!", "success");
        await loadSubtab("products");
        rerender();
        if (res.product) openPlansSheet(res.product);
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
    };
  }

  async function openUserSheet(uid) {
    try {
      const res = await api(`/api/admin/users/${uid}`);
      const u = res.user;
      h().openSheet({
        title: `${u.first_name} (#${u.id})`,
        bodyHtml: `
          <div class="muted" style="margin-bottom:8px;">${u.username ? `@${esc(u.username)} · ` : ""}Wallet: <strong>${esc(fmtInr(u.balance_paise))}</strong> · Spent: ${esc(fmtInr(u.total_spent_paise))} · Keys: ${u.keys_count}</div>
          <div class="card" style="padding:10px 12px;">
            <label class="adm-lbl">Adjust Wallet (₹, negative to deduct)</label>
            <div class="input-row">
              <input id="uf-bal" class="field-input" type="number" step="1" placeholder="e.g. 100 or -50" />
              <button class="btn btn-primary btn-sm" id="uf-bal-btn" type="button">Apply</button>
            </div>
          </div>
          <div class="card" style="padding:10px 12px;">
            <label class="adm-lbl">Reseller Access</label>
            <div class="adm-form-grid">
              <input id="uf-rdays" class="field-input" type="number" min="1" value="30" placeholder="Days" />
              <input id="uf-rdisc" class="field-input" type="number" min="0" max="90" value="${esc(u.reseller_discount || 15)}" placeholder="Discount %" />
            </div>
            <div class="row-actions" style="margin-top:8px;">
              <button class="btn btn-secondary btn-sm" id="uf-res-on" type="button">${u.is_reseller ? "Update Reseller" : "Make Reseller"}</button>
              ${u.is_reseller ? `<button class="btn btn-danger btn-sm" id="uf-res-off" type="button">Remove</button>` : ""}
            </div>
          </div>
          <div class="row-actions">
            <button class="btn ${u.is_banned ? "btn-secondary" : "btn-danger"} btn-sm" id="uf-ban-btn" type="button">${u.is_banned ? "Unban User" : "Ban User"}</button>
            ${adm.isSuper && !u.is_super_admin ? `<button class="btn btn-secondary btn-sm" id="uf-staff-btn" type="button">${u.is_staff ? "Remove Staff" : "Make Staff"}</button>` : ""}
          </div>
          ${res.recent_keys && res.recent_keys.length ? `
            <div class="card" style="margin-top:10px;padding:10px 12px;">
              <h4 style="margin:0 0 6px;">Recent Keys</h4>
              ${res.recent_keys.map((k) => `<div style="font-size:12px;padding:4px 0;border-bottom:1px solid var(--sep);"><strong>${esc(k.product)}</strong> (${esc(k.duration)})<div class="muted" style="font-family:var(--mono);">${esc(k.key_value)}</div></div>`).join("")}
            </div>` : ""}`,
      });

      document.getElementById("uf-bal-btn").onclick = async () => {
        try {
          await api(`/api/admin/users/${uid}/balance`, { method: "POST", body: { amount_rupees: Number(document.getElementById("uf-bal").value) } });
          haptic("success"); toast("Balance updated!", "success");
          await loadSubtab("users"); rerender(); openUserSheet(uid);
        } catch (err) { toast(err.message, "error"); }
      };
      document.getElementById("uf-res-on").onclick = async () => {
        try {
          await api(`/api/admin/users/${uid}/reseller`, { method: "POST", body: { enabled: true, days: Number(document.getElementById("uf-rdays").value), discount: Number(document.getElementById("uf-rdisc").value) } });
          haptic("success"); toast("Reseller updated!", "success");
          await loadSubtab("users"); rerender(); openUserSheet(uid);
        } catch (err) { toast(err.message, "error"); }
      };
      const resOff = document.getElementById("uf-res-off");
      if (resOff) resOff.onclick = async () => {
        try {
          await api(`/api/admin/users/${uid}/reseller`, { method: "POST", body: { enabled: false } });
          toast("Reseller removed.", "success");
          await loadSubtab("users"); rerender(); openUserSheet(uid);
        } catch (err) { toast(err.message, "error"); }
      };
      document.getElementById("uf-ban-btn").onclick = async () => {
        try {
          await api(`/api/admin/users/${uid}/ban`, { method: "POST", body: { banned: !u.is_banned } });
          toast(u.is_banned ? "User unbanned." : "User banned.", "success");
          await loadSubtab("users"); rerender(); openUserSheet(uid);
        } catch (err) { toast(err.message, "error"); }
      };
      const stBtn = document.getElementById("uf-staff-btn");
      if (stBtn) stBtn.onclick = async () => {
        try {
          await api(`/api/admin/users/${uid}/staff`, { method: "POST", body: { enabled: !u.is_staff } });
          toast(u.is_staff ? "Staff removed." : "Added as Staff!", "success");
          await loadSubtab("users"); rerender(); openUserSheet(uid);
        } catch (err) { toast(err.message, "error"); }
      };
    } catch (err) { toast(err.message, "error"); }
  }

  async function openManageKeysSheet(planId, label) {
    h().openSheet({
      title: `Keys · ${label}`,
      bodyHtml: `<div class="skel-list"><div class="skeleton skel-row"></div><div class="skeleton skel-row"></div></div>`,
    });
    try {
      const res = await api(`/api/admin/plans/${planId}/keys?status=unsold`);
      const items = res.items || [];
      h().openSheet({
        title: `Keys · ${label}`,
        bodyHtml: `
          <div class="adm-row-between" style="margin-bottom:10px;">
            <span class="muted"><strong>${res.unsold_count}</strong> ready · ${res.sold_count} sold</span>
            ${res.unsold_count > 0 ? `<button class="btn btn-danger btn-sm" id="mk-clear-btn" type="button">Clear Unsold</button>` : ""}
          </div>
          ${items.length ? items.map((k) => `
            <div class="adm-log-row">
              <code style="font-size:12px;word-break:break-all;flex:1;">${esc(k.key_value)}</code>
              <button class="btn btn-secondary btn-sm" data-mk-copy="${esc(k.key_value)}" type="button">Copy</button>
              <button class="btn btn-danger btn-sm" data-mk-del="${k.id}" type="button">Del</button>
            </div>`).join("") : `<div class="empty-state" style="padding:18px 8px;"><p>No unsold keys in stock.</p></div>`}`,
      });
      const clr = document.getElementById("mk-clear-btn");
      if (clr) clr.onclick = async () => {
        if (!(await h().confirmAction(`Delete ALL ${res.unsold_count} unsold keys for ${label}?`))) return;
        try {
          const cr = await api(`/api/admin/plans/${planId}/keys/clear`, { method: "POST", body: {} });
          toast(`Cleared ${cr.removed} unsold keys.`, "success");
          await loadSubtab("stock", { silent: true }); rerender();
          if (h().refreshStore) h().refreshStore();
          openManageKeysSheet(planId, label);
        } catch (err) { toast(err.message, "error"); }
      };
      document.querySelectorAll("[data-mk-copy]").forEach((b) => {
        b.onclick = () => h().copyText(b.dataset.mkCopy, "Key copied", b);
      });
      document.querySelectorAll("[data-mk-del]").forEach((b) => {
        b.onclick = async () => {
          b.disabled = true;
          try {
            await api(`/api/admin/keys/${b.dataset.mkDel}`, { method: "DELETE" });
            haptic("success");
            toast("Key deleted.", "success");
            await loadSubtab("stock", { silent: true }); rerender();
            if (h().refreshStore) h().refreshStore();
            openManageKeysSheet(planId, label);
          } catch (err) { toast(err.message, "error"); b.disabled = false; }
        };
      });
    } catch (err) {
      h().openSheet({ title: `Keys · ${label}`, bodyHtml: `<p class="muted">${esc(err.message)}</p>` });
    }
  }

  async function handleExportBackup() {
    try {
      const me = h().getMe();
      const initData = (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData) || "";
      const res = await fetch("/api/admin/export", {
        headers: { Authorization: `tma ${initData}`, "X-Telegram-Init-Data": initData },
      });
      if (!res.ok) throw new Error("Export failed.");
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `hackstore_backup_${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast(`Backup downloaded${me ? "" : ""}.`, "success");
    } catch (err) { toast(err.message, "error"); }
  }

  async function handleClick(e) {
    const t = e.target.closest("button");
    if (!t || !adm.host) return;

    if (t.dataset.admSub) {
      haptic("light");
      const next = t.dataset.admSub;
      adm.subtab = next;
      // Instant feedback: render cached data immediately (stale-while-revalidate) or skeleton!
      if (adm.loadedTabs[next]) {
        rerender();
        loadSubtab(next, { silent: true }).then(() => {
          if (adm.subtab === next) rerender();
        });
      } else {
        await loadSubtab(next);
        if (adm.subtab === next) rerender();
      }
      return;
    }
    if (t.dataset.admStockMode) {
      haptic("light");
      adm.stockMode = t.dataset.admStockMode;
      rerender();
      return;
    }
    if (t.dataset.admManageKeys) {
      const plId = Number(t.dataset.admManageKeys);
      const lbl = t.dataset.planLabel || `Plan #${plId}`;
      return openManageKeysSheet(plId, lbl);
    }
    if (t.dataset.admGenKeys) {
      const planId = Number((document.getElementById("adm-gen-plan") || {}).value || 0);
      const qty = Math.max(1, Math.min(10, Number((document.getElementById("adm-gen-qty") || {}).value || 1)));
      t.disabled = true;
      const oldTxt = t.textContent;
      t.innerHTML = `<span class="spin"></span> Generating…`;
      try {
        const res = await api(`/api/admin/plans/${planId}/keys/generate`, {
          method: "POST",
          body: { quantity: qty, save_to_stock: true },
        });
        haptic("success");
        toast(`Generated ${res.keys.length} & saved ${res.added} keys!`, "success");
        await loadSubtab("stock", { silent: true }); rerender();
        if (h().refreshStore) h().refreshStore();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        t.disabled = false;
        t.textContent = oldTxt;
      }
      return;
    }
    if (t.dataset.admRefresh) {
      await loadSubtab(t.dataset.admRefresh);
      rerender();
      return;
    }
    if (t.dataset.admToggleMaint) {
      const turnOn = t.dataset.admToggleMaint === "1";
      const ok = await h().confirmAction(turnOn ? "Turn ON Maintenance Mode? Users cannot buy." : "Turn OFF Maintenance Mode? Store goes live.");
      if (!ok) return;
      try {
        await api("/api/admin/settings", { method: "PATCH", body: { maintenance_mode: turnOn } });
        toast(turnOn ? "Maintenance ON" : "Store is Live!", "success");
        await loadSubtab("overview");
        rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admExport) return handleExportBackup();
    if (t.dataset.admNewProd) return openProductEditor(null);
    if (t.dataset.admEditProd) {
      const p = adm.products.find((x) => x.id === Number(t.dataset.admEditProd));
      if (p) openProductEditor(p);
      return;
    }
    if (t.dataset.admPlansProd) {
      const p = adm.products.find((x) => x.id === Number(t.dataset.admPlansProd));
      if (p) openPlansSheet(p);
      return;
    }
    if (t.dataset.admToggleProd) {
      const pid = Number(t.dataset.admToggleProd);
      const next = t.dataset.active !== "1";
      try {
        await api(`/api/admin/products/${pid}`, { method: "PATCH", body: { is_active: next } });
        await loadSubtab("products"); rerender();
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admDelPlan) {
      const plId = Number(t.dataset.admDelPlan);
      const prodId = Number(t.dataset.prodId);
      if (!(await h().confirmAction("Delete this plan and its unsold keys?"))) return;
      try {
        await api(`/api/admin/plans/${plId}`, { method: "DELETE" });
        toast("Plan deleted.", "success");
        await loadSubtab("products"); rerender();
        const p = adm.products.find((x) => x.id === prodId);
        if (p) openPlansSheet(p);
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admLinkPlan) {
      const plId = Number(t.dataset.admLinkPlan);
      const inp = document.getElementById(`pl-api-${plId}`);
      const val = (inp && inp.value) ? inp.value.trim() : "";
      const apiName = (inp && inp.dataset.apiName) ? inp.dataset.apiName : undefined;
      try {
        const body = { api_product_id: val, api_enabled: Boolean(val) };
        if (apiName !== undefined) body.api_product_name = apiName;
        await api(`/api/admin/plans/${plId}`, { method: "PATCH", body });
        haptic("success"); toast(val ? "API linked!" : "API unlinked.", "success");
        await loadSubtab("products"); rerender();
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admAddKeys) {
      const planId = Number((document.getElementById("adm-stock-plan") || {}).value || 0);
      const raw = (document.getElementById("adm-stock-keys") || {}).value || "";
      try {
        const res = await api("/api/admin/keys/bulk", { method: "POST", body: { plan_id: planId, keys: raw } });
        haptic("success");
        toast(`Added ${res.added} keys (${res.duplicates} dup skipped).`, "success");
        await loadSubtab("stock"); rerender();
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admApiBal) {
      try {
        const res = await api("/api/admin/panel-api/balance");
        adm.panelBalance = res.balance;
        toast(`Balance: $${res.balance}`, "success");
        rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admApiCat || t.dataset.admApiCatRefresh) {
      try {
        const force = Boolean(t.dataset.admApiCatRefresh);
        const res = await api(`/api/admin/panel-api/catalog${force ? "?refresh=1" : ""}`);
        adm.panelCatalog = res.items || [];
        toast(`Loaded ${adm.panelCatalog.length} products${res.cached ? " (cached)" : ""}.`, "success");
        rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admCopyApiId) return h().copyText(t.dataset.admCopyApiId, "API Product ID copied", t);
    if (t.dataset.admApiSave) {
      try {
        const res = await api("/api/admin/panel-api", {
          method: "POST",
          body: {
            base_url: document.getElementById("adm-api-base").value.trim(),
            api_key: document.getElementById("adm-api-key").value.trim(),
          },
        });
        haptic("success");
        if (res.balance !== undefined) adm.panelBalance = res.balance;
        toast("API settings saved!", "success");
        await loadSubtab("api"); rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admApiDel) {
      if (!(await h().confirmAction("Remove saved Panel API key?"))) return;
      try {
        await api("/api/admin/panel-api", { method: "DELETE" });
        adm.panelBalance = null; adm.panelCatalog = null;
        toast("API key removed.", "success");
        await loadSubtab("api"); rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admTktFilter) { adm.ticketFilter = t.dataset.admTktFilter; await loadSubtab("tickets"); rerender(); return; }
    if (t.dataset.admReplyTkt) {
      const tid = Number(t.dataset.admReplyTkt);
      h().openSheet({
        title: `Reply Ticket #${tid}`,
        bodyHtml: `<textarea id="tr-text" class="field-textarea" style="min-height:110px;" placeholder="Type your reply — sent directly to the user on Telegram…"></textarea>`,
        footerHtml: `<button class="btn btn-primary btn-block" id="tr-send-btn" type="button">Send Reply</button>`,
      });
      document.getElementById("tr-send-btn").onclick = async () => {
        try {
          await api(`/api/admin/tickets/${tid}/reply`, { method: "POST", body: { reply: document.getElementById("tr-text").value.trim() } });
          haptic("success"); toast("Reply sent on Telegram!", "success");
          h().closeSheet();
          await loadSubtab("tickets"); rerender();
        } catch (err) { toast(err.message, "error"); }
      };
      return;
    }
    if (t.dataset.admPayFilter) { adm.paymentFilter = t.dataset.admPayFilter; await loadSubtab("payments"); rerender(); return; }
    if (t.dataset.admApprovePay) {
      const id = Number(t.dataset.admApprovePay);
      const amt = Number(t.dataset.amt || 0);
      if (!(await h().confirmAction(`Approve payment #${id} for ₹${amt.toFixed(2)}?`))) return;
      try {
        const res = await api(`/api/admin/payments/${id}/approve`, { method: "POST", body: { amount_rupees: amt } });
        haptic("success"); toast(res.note || "Payment approved!", "success");
        await loadSubtab("payments"); rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admRejectPay) {
      const id = Number(t.dataset.admRejectPay);
      if (!(await h().confirmAction(`Reject payment #${id}?`))) return;
      try {
        await api(`/api/admin/payments/${id}/reject`, { method: "POST", body: {} });
        toast("Payment rejected.", "success");
        await loadSubtab("payments"); rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admUserFilter) { adm.userFilter = t.dataset.admUserFilter; await loadSubtab("users"); rerender(); return; }
    if (t.dataset.admUserSearchGo) { adm.userQuery = (document.getElementById("adm-user-search") || {}).value || ""; await loadSubtab("users"); rerender(); return; }
    if (t.dataset.admOpenUser) return openUserSheet(Number(t.dataset.admOpenUser));
    if (t.dataset.admCreatePromo) {
      try {
        await api("/api/admin/promos", {
          method: "POST",
          body: {
            code: document.getElementById("adm-promo-code").value.trim(),
            reward_rupees: Number(document.getElementById("adm-promo-reward").value),
            max_uses: Number(document.getElementById("adm-promo-uses").value),
          },
        });
        haptic("success"); toast("Promo created!", "success");
        await loadSubtab("promos"); rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admDelPromo) {
      const code = t.dataset.admDelPromo;
      if (!(await h().confirmAction(`Delete promo ${code}?`))) return;
      try {
        await api(`/api/admin/promos/${encodeURIComponent(code)}`, { method: "DELETE" });
        toast("Promo deleted.", "success");
        await loadSubtab("promos"); rerender();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admSendBc) {
      const text = document.getElementById("adm-bc-text").value.trim();
      const audience = document.getElementById("adm-bc-aud").value;
      const photo_url = document.getElementById("adm-bc-photo").value.trim();
      const buttons = [];
      const b1t = document.getElementById("adm-bc-b1t").value.trim();
      const b1u = document.getElementById("adm-bc-b1u").value.trim();
      const b2t = document.getElementById("adm-bc-b2t").value.trim();
      const b2u = document.getElementById("adm-bc-b2u").value.trim();
      if (b1t && b1u) buttons.push({ text: b1t, url: b1u });
      if (b2t && b2u) buttons.push({ text: b2t, url: b2u });
      if (!text) return toast("Write a broadcast message first.", "error");
      if (!(await h().confirmAction(`Send broadcast to "${audience}"?`))) return;
      try {
        const res = await api("/api/admin/broadcast", { method: "POST", body: { audience, text, photo_url, buttons } });
        adm.bcastJob = res.job;
        toast("Broadcast started in background!", "success");
        rerender();
        if (res.job && res.job.status === "running") startBcastPoll(res.job.job_id);
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admSaveSettings) {
      try {
        await api("/api/admin/settings", {
          method: "PATCH",
          body: {
            global_brand_name: document.getElementById("adm-s-brand").value.trim(),
            support_user: document.getElementById("adm-s-sup").value.trim(),
            global_channel_link: document.getElementById("adm-s-chan").value.trim(),
            how_to_video: document.getElementById("adm-s-howvid").value.trim(),
            setup_video_caption: document.getElementById("adm-s-setcap").value,
            faq_text: document.getElementById("adm-s-faq").value,
            tos_text: document.getElementById("adm-s-tos").value,
            setup_video_enabled: document.getElementById("adm-s-seton").checked,
            maintenance_mode: document.getElementById("adm-s-maint").checked,
          },
        });
        haptic("success"); toast("Settings saved!", "success");
        await loadSubtab("settings"); rerender();
        if (h().refreshStore) h().refreshStore();
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    if (t.dataset.admSavePay) {
      try {
        await api("/api/admin/payment-settings", {
          method: "POST",
          body: {
            payment_gateway: document.getElementById("adm-p-gw").value,
            upi_id: document.getElementById("adm-p-upi").value.trim(),
            payee_name: document.getElementById("adm-p-payee").value.trim(),
            gmail_username: document.getElementById("adm-p-guser").value.trim(),
            gmail_app_password: document.getElementById("adm-p-gpass").value.trim(),
            razorpay_key_id: document.getElementById("adm-p-rkid").value.trim(),
            razorpay_key_secret: document.getElementById("adm-p-rksec").value.trim(),
          },
        });
        haptic("success"); toast("Payment settings saved!", "success");
        await loadSubtab("settings"); rerender();
      } catch (err) { toast(err.message, "error"); }
    }
  }

  document.addEventListener("click", handleClick);

  window.HackStoreAdmin = {
    init(host) {
      adm.host = host;
    },
    async open(subtab = "overview") {
      adm.subtab = subtab || "overview";
      if (adm.loadedTabs[adm.subtab]) {
        rerender();
        await loadSubtab(adm.subtab, { silent: true });
      } else {
        await loadSubtab(adm.subtab);
      }
      rerender();
    },
    render() {
      return renderAdminView();
    },
  };
})();
