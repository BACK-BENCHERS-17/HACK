(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const initData = tg && typeof tg.initData === "string" ? tg.initData : "";
  const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const isLowPerf = typeof navigator.hardwareConcurrency === "number" && navigator.hardwareConcurrency > 0 && navigator.hardwareConcurrency <= 2;

  function tgSupports(ver) {
    try {
      return Boolean(tg && typeof tg.isVersionAtLeast === "function" && tg.isVersionAtLeast(ver));
    } catch (_) {
      return false;
    }
  }

  function applyTgChrome() {
    if (!tg) return;
    try {
      if (tgSupports("6.1") && tg.setHeaderColor) tg.setHeaderColor("#0b0b1a");
      if (tgSupports("6.1") && tg.setBackgroundColor) tg.setBackgroundColor("#0b0b1a");
      if (tgSupports("7.10") && tg.setBottomBarColor) tg.setBottomBarColor("#0b0b1a");
    } catch (_) {}
  }

  if (isLowPerf) {
    document.documentElement.classList.add("low-perf");
  }

  if (tg) {
    try {
      tg.ready();
      tg.expand();
      applyTgChrome();
      if (typeof tg.onEvent === "function") {
        tg.onEvent("themeChanged", applyTgChrome);
        tg.onEvent("deactivated", () => {
          state.isPaused = true;
          stopQrTimer();
          activeLottieInstances.forEach((a) => { try { a.pause(); } catch (_) {} });
        });
        tg.onEvent("activated", () => {
          state.isPaused = false;
          if (!reducedMotion) {
            activeLottieInstances.forEach((a) => { try { a.play(); } catch (_) {} });
          }
          if (state.activeOrder && !$("sheet-backdrop").classList.contains("hidden")) {
            startQrCountdown(state.activeOrder.expires_at);
          }
        });
      }
    } catch (_) {}
  }

  function syncBackButton() {
    if (!tgSupports("6.1") || !tg.BackButton) return;
    try {
      const sheetOpen = !$("sheet-backdrop").classList.contains("hidden");
      if (sheetOpen || state.tab !== "home") tg.BackButton.show();
      else tg.BackButton.hide();
    } catch (_) {}
  }

  function setClosingConfirm(enabled) {
    if (!tgSupports("6.2")) return;
    try {
      if (enabled && tg.enableClosingConfirmation) tg.enableClosingConfirmation();
      else if (!enabled && tg.disableClosingConfirmation) tg.disableClosingConfirmation();
    } catch (_) {}
  }

  function confirmAction(message) {
    return new Promise((resolve) => {
      if (tgSupports("6.2") && tg.showConfirm) {
        try {
          tg.showConfirm(message, (ok) => resolve(Boolean(ok)));
          return;
        } catch (_) {}
      }
      resolve(window.confirm(message));
    });
  }

  function syncOfflineBanner() {
    const el = $("offline-banner");
    if (el) el.classList.toggle("hidden", navigator.onLine !== false);
  }
  window.addEventListener("online", syncOfflineBanner);
  window.addEventListener("offline", syncOfflineBanner);

  const state = {
    tab: "home",
    category: "all",
    search: "",
    bootstrap: null,
    customEmojis: {},
    products: [],
    allProducts: [],
    stock: null,
    leaderboard: [],
    me: null,
    keys: [],
    keysTotal: 0,
    selectedPlanId: null,
    topupRupees: 200,
    qrTimer: null,
    activeOrder: null,
    searchDebounce: null,
    searchAbort: null,
    isPaused: false,
  };

  // In-memory cache for fetched Telegram custom emoji assets: id -> { format, url, json } | null
  const emojiAssetCache = new Map();
  const emojiInflight = new Map();
  const activeLottieInstances = [];

  const CAT_META = {
    root: { label: "Root", emojiKey: "shield", fallback: "🛡", cls: "cat-root" },
    nonroot: { label: "Non-Root", emojiKey: "mobile", fallback: "📱", cls: "cat-nonroot" },
    ios: { label: "iOS", emojiKey: "apple", fallback: "🍏", cls: "cat-ios" },
    pc: { label: "PC", emojiKey: "globe", fallback: "🌐", cls: "cat-pc" },
  };

  const $ = (id) => document.getElementById(id);

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(url) {
    const raw = String(url || "").trim();
    if (/^https?:\/\//i.test(raw) || /^upi:\/\//i.test(raw)) return raw;
    return "";
  }

  function fmtInr(paise) {
    const rupees = Number(paise || 0) / 100;
    return Number.isInteger(rupees) ? `₹${rupees}` : `₹${rupees.toFixed(2)}`;
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace("T", " ");
    return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
  }

  // Render a Telegram custom emoji placeholder (hydrated automatically to exact animated/static sticker)
  function ceHtml(id, fallback = "✨", sizeCls = "") {
    const cleanId = String(id || "").trim();
    const fb = esc(fallback || "✨");
    if (/^\d{5,24}$/.test(cleanId)) {
      return `<span class="tg-ce ${sizeCls}" data-emoji-id="${cleanId}" data-fallback="${fb}" aria-hidden="true">${fb}</span>`;
    }
    return `<span class="tg-ce ${sizeCls}" aria-hidden="true">${fb}</span>`;
  }

  function uiCe(key, fallback = "✨", sizeCls = "") {
    const entry = state.customEmojis && state.customEmojis[key];
    if (entry && entry.id) return ceHtml(entry.id, entry.fallback || fallback, sizeCls);
    return ceHtml("", fallback, sizeCls);
  }

  function productCe(p, sizeCls = "") {
    if (p && p.emoji_id) return ceHtml(p.emoji_id, p.emoji_fallback || "🎮", sizeCls);
    if (p && p.emoji_fallback) return ceHtml("", p.emoji_fallback, sizeCls);
    const meta = CAT_META[p && p.type];
    return meta ? uiCe(meta.emojiKey, meta.fallback, sizeCls) : uiCe("game", "🎮", sizeCls);
  }

  async function fetchEmojiAsset(eid) {
    if (emojiAssetCache.has(eid)) return emojiAssetCache.get(eid);
    if (emojiInflight.has(eid)) return emojiInflight.get(eid);

    const promise = (async () => {
      try {
        const resp = await fetch(`/api/custom-emoji/${eid}`);
        if (!resp.ok) {
          emojiAssetCache.set(eid, null);
          return null;
        }
        const fmt = (resp.headers.get("X-Emoji-Format") || "").toLowerCase();
        const ct = (resp.headers.get("Content-Type") || "").toLowerCase();
        let asset = null;
        if (fmt === "tgs" || ct.includes("application/json")) {
          const json = await resp.json();
          asset = { format: "tgs", json };
        } else if (fmt === "webm" || ct.includes("video/")) {
          const blob = await resp.blob();
          asset = { format: "webm", url: URL.createObjectURL(blob) };
        } else {
          const blob = await resp.blob();
          asset = { format: "img", url: URL.createObjectURL(blob) };
        }
        emojiAssetCache.set(eid, asset);
        return asset;
      } catch (_) {
        emojiAssetCache.set(eid, null);
        return null;
      } finally {
        emojiInflight.delete(eid);
      }
    })();

    emojiInflight.set(eid, promise);
    return promise;
  }

  function renderAssetInto(el, asset) {
    if (!el || !asset) return;
    if (asset.format === "tgs" && asset.json && window.lottie && typeof window.lottie.loadAnimation === "function") {
      el.textContent = "";
      el.dataset.ceLoaded = "1";
      try {
        const anim = window.lottie.loadAnimation({
          container: el,
          renderer: "svg",
          loop: !reducedMotion,
          autoplay: !reducedMotion,
          animationData: asset.json,
        });
        activeLottieInstances.push(anim);
      } catch (_) {
        el.textContent = el.dataset.fallback || "✨";
      }
      return;
    }
    if (asset.format === "webm" && asset.url) {
      el.textContent = "";
      const v = document.createElement("video");
      v.className = "tg-ce-media";
      v.src = asset.url;
      v.muted = true;
      v.loop = !reducedMotion;
      v.autoplay = !reducedMotion;
      v.playsInline = true;
      v.setAttribute("aria-hidden", "true");
      el.appendChild(v);
      el.dataset.ceLoaded = "1";
      return;
    }
    if (asset.format === "img" && asset.url) {
      el.textContent = "";
      const img = document.createElement("img");
      img.className = "tg-ce-media";
      img.src = asset.url;
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      el.appendChild(img);
      el.dataset.ceLoaded = "1";
    }
  }

  function cleanupLottie(container) {
    if (!container) return;
    for (let i = activeLottieInstances.length - 1; i >= 0; i--) {
      const anim = activeLottieInstances[i];
      if (!anim || !anim.wrapper || !document.body.contains(anim.wrapper) || container.contains(anim.wrapper)) {
        try { anim.destroy(); } catch (_) {}
        activeLottieInstances.splice(i, 1);
      }
    }
  }

  async function hydrateCustomEmojis(rootEl = document) {
    const nodes = Array.from(rootEl.querySelectorAll(".tg-ce[data-emoji-id]:not([data-ce-loaded])"));
    if (!nodes.length) return;

    const uniqueIds = Array.from(new Set(nodes.map((n) => n.dataset.emojiId).filter(Boolean)));
    const uncached = uniqueIds.filter((id) => !emojiAssetCache.has(id) && !emojiInflight.has(id));

    // Warm up the server cache in one batched Telegram API call when multiple emojis load
    if (uncached.length > 1) {
      try {
        await fetch("/api/custom-emojis/manifest", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids: uncached.slice(0, 40) }),
        });
      } catch (_) {}
    }

    await Promise.all(
      uniqueIds.map(async (eid) => {
        const asset = await fetchEmojiAsset(eid);
        if (!asset) return;
        nodes
          .filter((n) => n.dataset.emojiId === eid && document.body.contains(n) && !n.dataset.ceLoaded)
          .forEach((n) => renderAssetInto(n, asset));
      })
    );
  }

  function haptic(kind = "light") {
    try {
      if (!tg || !tg.HapticFeedback) return;
      if (kind === "success" || kind === "error" || kind === "warning") {
        tg.HapticFeedback.notificationOccurred(kind);
      } else {
        tg.HapticFeedback.impactOccurred(kind);
      }
    } catch (_) {}
  }

  function toast(msg, type = "info") {
    const box = $("toast-container");
    if (!box) return;
    const el = document.createElement("div");
    el.className = `toast ${type === "success" ? "toast-success" : type === "error" ? "toast-error" : ""}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(-6px)";
      setTimeout(() => el.remove(), 220);
    }, 3200);
  }

  async function copyText(text, label = "Copied!", btnEl = null) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      if (btnEl) {
        const prev = btnEl.textContent;
        btnEl.textContent = "Copied ✓";
        setTimeout(() => { btnEl.textContent = prev; }, 1400);
      }
      haptic("success");
      toast(label, "success");
    } catch (_) {
      toast("Could not copy automatically.", "error");
    }
  }

  function openExternal(url) {
    const clean = safeUrl(url);
    if (!clean) return;
    if (tg && /^https:\/\/t\.me\//i.test(clean) && tg.openTelegramLink) {
      tg.openTelegramLink(clean);
    } else if (tg && /^https?:\/\//i.test(clean) && tg.openLink) {
      tg.openLink(clean);
    } else {
      window.open(clean, "_blank", "noopener,noreferrer");
    }
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (initData) {
      headers["Authorization"] = `tma ${initData}`;
      headers["X-Telegram-Init-Data"] = initData;
    }
    const controller = new AbortController();
    const timeoutMs = Number(opts.timeoutMs || 15000);
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    if (opts.signal) {
      if (opts.signal.aborted) controller.abort();
      else opts.signal.addEventListener("abort", () => controller.abort(), { once: true });
    }
    const fetchOpts = { ...opts, headers, signal: controller.signal };
    delete fetchOpts.timeoutMs;
    if (fetchOpts.body && typeof fetchOpts.body === "object") {
      headers["Content-Type"] = "application/json";
      fetchOpts.body = JSON.stringify(fetchOpts.body);
    }
    try {
      const res = await fetch(path, fetchOpts);
      let data = {};
      try { data = await res.json(); } catch (_) {}
      if (!res.ok) {
        const err = new Error(data.error || `Request failed (${res.status})`);
        err.status = res.status;
        err.code = data.code || "";
        throw err;
      }
      return data;
    } catch (err) {
      if (err && err.name === "AbortError") {
        const aborted = new Error(opts.signal && opts.signal.aborted ? "Cancelled" : "Request timed out. Check your connection and retry.");
        aborted.aborted = true;
        throw aborted;
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  function stopQrTimer() {
    if (state.qrTimer) {
      clearInterval(state.qrTimer);
      state.qrTimer = null;
    }
  }

  function startQrCountdown(expiresAt) {
    stopQrTimer();
    const expMs = expiresAt ? new Date(expiresAt).getTime() : Date.now() + 15 * 60 * 1000;
    const tick = () => {
      const el = $("qr-countdown");
      if (!el) return stopQrTimer();
      const left = Math.max(0, Math.floor((expMs - Date.now()) / 1000));
      const m = String(Math.floor(left / 60)).padStart(2, "0");
      const s = String(left % 60).padStart(2, "0");
      el.textContent = left > 0 ? `${m}:${s}` : "Expired";
      if (left <= 0) {
        stopQrTimer();
        setClosingConfirm(false);
      }
    };
    tick();
    state.qrTimer = setInterval(tick, 1000);
  }

  function openSheet({ titleHtml, title, bodyHtml, footerHtml = "", onOpen = null, lockClose = false }) {
    const titleEl = $("sheet-title");
    if (titleHtml) titleEl.innerHTML = titleHtml;
    else titleEl.textContent = title || "Details";

    const bodyEl = $("sheet-body");
    cleanupLottie(bodyEl);
    bodyEl.innerHTML = bodyHtml;

    const footer = $("sheet-footer");
    if (footerHtml) {
      footer.innerHTML = footerHtml;
      footer.classList.remove("hidden");
    } else {
      footer.innerHTML = "";
      footer.classList.add("hidden");
    }
    $("sheet-backdrop").classList.remove("hidden");
    setClosingConfirm(Boolean(lockClose));
    syncBackButton();
    if (typeof onOpen === "function") onOpen();
    hydrateCustomEmojis($("sheet-panel"));
  }

  function closeSheet() {
    stopQrTimer();
    state.activeOrder = null;
    setClosingConfirm(false);
    cleanupLottie($("sheet-panel"));
    $("sheet-backdrop").classList.add("hidden");
    syncBackButton();
  }

  if (tgSupports("6.1") && tg.BackButton) {
    tg.BackButton.onClick(() => {
      if (!$("sheet-backdrop").classList.contains("hidden")) closeSheet();
      else if (state.tab !== "home") setActiveTab("home");
    });
  }

  function discountedPaise(pricePaise) {
    const base = Number(pricePaise || 0);
    if (state.me && state.me.is_reseller && state.me.reseller_discount > 0) {
      return Math.max(0, Math.round(base * (1 - state.me.reseller_discount / 100)));
    }
    return base;
  }

  function updateHeader() {
    const b = state.bootstrap;
    if (b) {
      $("brand-name").textContent = b.brand_name || "Hack Store";
      document.title = b.brand_name || "Hack Store";
      const pill = $("store-status-pill");
      const txt = $("store-status-text");
      if (b.maintenance_mode) {
        pill.className = "status-pill status-maint";
        txt.textContent = "MAINTENANCE";
        $("maintenance-banner").classList.remove("hidden");
      } else {
        pill.className = "status-pill status-online";
        txt.textContent = "LIVE 24/7";
        $("maintenance-banner").classList.add("hidden");
      }
      if (!initData) {
        $("browser-banner").classList.remove("hidden");
        if (b.bot_username) {
          const link = $("open-bot-link");
          link.href = `https://t.me/${encodeURIComponent(b.bot_username)}`;
          link.classList.remove("hidden");
        }
      }
    }
    $("header-balance").textContent = fmtInr(state.me ? state.me.balance_paise : 0);
  }

  function setActiveTab(tab) {
    state.tab = tab;
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    syncBackButton();
    render();
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function productCardHtml(p, idx = 0) {
    const inStock = p.total_stock > 0;
    const priceText = p.from_price_paise != null ? `${fmtInr(discountedPaise(p.from_price_paise))}+` : "TBA";
    const bannerCls = ["root", "nonroot", "ios", "pc"].includes(p.type) ? `banner-${p.type}` : "";
    let mediaHtml = "";
    if (p.media_url) {
      mediaHtml = p.media_type === "video"
        ? `<video src="${esc(safeUrl(p.media_url))}" muted loop playsinline autoplay></video>`
        : `<img src="${esc(safeUrl(p.media_url))}" alt="${esc(p.name)}" loading="lazy" />`;
    } else if (p.emoji_id) {
      mediaHtml = `<div class="banner-emoji-bg">${ceHtml(p.emoji_id, p.emoji_fallback || "🎮", "tg-ce-hero")}</div>`;
    } else {
      mediaHtml = `<div class="banner-emoji-bg fallback-only">${esc(p.emoji_fallback || "🎮")}</div>`;
    }

    return `
      <article class="product-card stagger-item" style="--i:${idx}" data-open-product="${p.id}">
        <div class="product-banner ${bannerCls}">
          ${mediaHtml}
          <span class="badge badge-cat">${esc(p.type_label)}</span>
          <span class="badge ${inStock ? "badge-in" : "badge-out"}">${inStock ? `${p.total_stock} READY` : "SOLD OUT"}</span>
        </div>
        <div class="product-body">
          <div class="product-title-row">
            <div class="product-name">
              ${productCe(p, "tg-ce-lg")}
              <span class="product-name-text">${esc(p.name)}</span>
            </div>
            <div class="product-price">${esc(priceText)}</div>
          </div>
          <p class="product-desc-preview">${esc(p.description_text || "Instant automated key delivery after payment.")}</p>
          <div class="product-meta-row">
            <div class="meta-pills">
              <span class="badge badge-soft">${p.plans.length} plan${p.plans.length === 1 ? "" : "s"}</span>
              ${p.download_link ? `<span class="badge badge-soft">APK</span>` : ""}
              ${(p.demo_url || p.has_telegram_demo) ? `<span class="badge badge-soft">DEMO</span>` : ""}
            </div>
            <span class="view-cta">OPEN →</span>
          </div>
        </div>
      </article>`;
  }

  function renderHome() {
    const b = state.bootstrap || {};
    const stats = b.stats || { users: 0, products: 0, available_keys: 0 };
    const catCounts = (state.stock && state.stock.categories) || {};
    const featured = (state.allProducts.length ? state.allProducts : state.products).slice(0, 6);
    const firstName = state.me ? state.me.first_name : "Gamer";

    return `
      <section class="hero-card stagger-item" style="--i:0">
        <div class="hero-eyebrow">${uiCe("fire", "🔥")} INSTANT AUTOMATED DELIVERY</div>
        <h1 class="hero-title">Welcome, ${esc(firstName)}</h1>
        <p class="hero-sub">Root, Non-Root, iOS &amp; PC panels with real-time stock, video demos, and instant key delivery.</p>
        <div class="hero-actions">
          <button class="btn btn-cta btn-sm" data-action="go-store" type="button">${uiCe("cart", "🛒")} Explore Store</button>
          ${b.setup_video_url || b.how_to_video ? `<button class="btn btn-ghost btn-sm" data-action="open-setup" type="button">${uiCe("rocket", "🚀")} Setup Guide</button>` : ""}
          <button class="btn btn-ghost btn-sm" data-action="open-stock" type="button">${uiCe("stock", "📦")} Live Stock</button>
        </div>
        <div class="hero-stats">
          <div class="stat-mini"><strong>${Number(stats.products || 0)}</strong><span>Panels</span></div>
          <div class="stat-mini"><strong>${Number(stats.available_keys || 0)}</strong><span>Keys Ready</span></div>
          <div class="stat-mini"><strong>${Number(stats.users || 0)}</strong><span>Members</span></div>
        </div>
      </section>

      <div class="section-head">
        <h2 class="section-title">${uiCe("sparkle", "✨")} Categories</h2>
        <button class="section-link" data-action="go-store" type="button">See all →</button>
      </div>
      <div class="cat-grid">
        ${Object.entries(CAT_META).map(([key, meta], i) => {
          const info = catCounts[key] || { products: 0, keys: 0 };
          return `
            <button class="cat-card stagger-item" style="--i:${i + 1}" data-cat-jump="${key}" type="button">
              <div class="cat-icon ${meta.cls}">${uiCe(meta.emojiKey, meta.fallback, "tg-ce-lg")}</div>
              <div>
                <div class="cat-name">${meta.label}</div>
                <div class="cat-count">${info.products} panels · ${info.keys} keys</div>
              </div>
            </button>`;
        }).join("")}
      </div>

      <div class="quick-row stagger-item" style="--i:3">
        <button class="quick-tile" data-action="open-setup" type="button">
          ${uiCe("rocket", "🚀", "tg-ce-lg")}
          <span>Setup Guide</span>
        </button>
        <button class="quick-tile" data-action="open-downloads" type="button">
          ${uiCe("disk", "📀", "tg-ce-lg")}
          <span>Downloads</span>
        </button>
        <button class="quick-tile" data-action="open-support" type="button">
          ${uiCe("contact", "📞", "tg-ce-lg")}
          <span>Support</span>
        </button>
      </div>

      <div class="section-head">
        <h2 class="section-title">${uiCe("game", "🎮")} Featured Panels</h2>
        <button class="section-link" data-action="go-store" type="button">Browse all →</button>
      </div>
      <div class="product-list">
        ${featured.length ? featured.map((p, idx) => productCardHtml(p, idx)).join("") : `
          <div class="empty-state">
            <div class="empty-icon">${uiCe("stock", "📦", "tg-ce-xl")}</div>
            <h3>No panels listed yet</h3>
            <p>Admin will publish panels here shortly.</p>
          </div>`}
      </div>`;
  }

  function renderStore() {
    const pills = [
      ["all", "All", "sparkle", "✨"],
      ["root", "Root", "shield", "🛡"],
      ["nonroot", "Non-Root", "mobile", "📱"],
      ["ios", "iOS", "apple", "🍏"],
      ["pc", "PC", "globe", "🌐"],
    ];
    return `
      <div class="search-box">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
        <input id="store-search" class="search-input" type="search" placeholder="Search panels (Root, Non-Root, iOS, PC)…" value="${esc(state.search)}" aria-label="Search panels" />
      </div>
      <div class="chips-row">
        ${pills.map(([k, lbl, ek, fb]) => `
          <button class="chip-btn ${state.category === k ? "active" : ""}" data-cat-filter="${k}" type="button">
            ${uiCe(ek, fb)}<span>${lbl}</span>
          </button>
        `).join("")}
      </div>
      <div id="store-results" class="product-list">
        ${state.products.length ? state.products.map((p, idx) => productCardHtml(p, idx)).join("") : `
          <div class="empty-state">
            <div class="empty-icon">${uiCe("search", "🔍", "tg-ce-xl")}</div>
            <h3>No matching panels</h3>
            <p>Try clearing your search or switching category.</p>
            <button class="btn btn-ghost btn-sm" data-action="clear-filters" type="button">Reset Filters</button>
          </div>`}
      </div>`;
  }

  function renderKeys() {
    if (!initData) {
      return `
        <div class="empty-state">
          <div class="empty-icon">${uiCe("session", "🔐", "tg-ce-xl")}</div>
          <h3>Telegram Sign-In Required</h3>
          <p>Open this Mini App inside Telegram to view and copy your purchased keys.</p>
        </div>`;
    }
    if (!state.keys.length) {
      return `
        <div class="empty-state">
          <div class="empty-icon">${uiCe("key", "🔓", "tg-ce-xl")}</div>
          <h3>No keys yet</h3>
          <p>Purchase any panel from the store and your keys will appear here instantly.</p>
          <button class="btn btn-primary btn-sm" data-action="go-store" type="button">${uiCe("cart", "🛒")} Browse Store</button>
        </div>`;
    }
    const now = Date.now();
    return `
      <div class="section-head" style="margin-top:2px;">
        <h2 class="section-title">${uiCe("key", "🔓")} My Keys (${state.keysTotal})</h2>
        <button class="section-link" data-action="refresh-keys" type="button">Refresh ↻</button>
      </div>
      ${state.keys.map((k, idx) => {
        const expTime = k.expiry_date ? new Date(k.expiry_date).getTime() : 0;
        const active = !expTime || expTime > now;
        return `
          <div class="key-card stagger-item" style="--i:${idx}">
            <div class="key-head">
              <div>
                <div class="key-prod">${esc(k.name)}</div>
                <div class="key-dur">${esc(k.duration || "License Key")}</div>
              </div>
              <span class="badge ${active ? "badge-in" : "badge-out"}">${active ? "ACTIVE" : "EXPIRED"}</span>
            </div>
            <div class="key-code-box">
              <span>${esc(k.key_value)}</span>
              <button class="btn btn-primary btn-sm" data-copy="${esc(k.key_value)}" data-copy-msg="Key copied!" type="button">Copy</button>
            </div>
            <div class="key-foot">
              <span>Expires: ${esc(fmtDate(k.expiry_date))}</span>
              ${k.download_link ? `<button class="section-link" data-open-url="${esc(safeUrl(k.download_link))}" type="button">Download APK ↗</button>` : ""}
            </div>
          </div>`;
      }).join("")}`;
  }

  function renderWallet() {
    const bal = state.me ? state.me.balance_paise : 0;
    const gw = state.bootstrap && state.bootstrap.payment_gateway === "razorpay" ? "Razorpay UPI QR" : "Instant UPI QR";
    const presets = [100, 200, 500, 1000];
    return `
      <section class="wallet-hero stagger-item" style="--i:0">
        <div class="wallet-label">Available Wallet Balance</div>
        <div class="wallet-amount">${esc(fmtInr(bal))}</div>
        <div class="wallet-sub">One-tap instant key delivery · ${esc(gw)}</div>
      </section>

      <div class="card stagger-item" style="--i:1">
        <h3 class="card-title">${uiCe("money", "💰")} Add Balance</h3>
        <div class="amount-grid">
          ${presets.map((amt) => `
            <button class="amount-pill ${Number(state.topupRupees) === amt ? "active" : ""}" data-topup-preset="${amt}" type="button">₹${amt}</button>
          `).join("")}
        </div>
        <div class="input-row" style="margin-bottom:10px;">
          <input id="topup-custom-input" class="field-input" type="number" inputmode="numeric" autocomplete="off" min="10" max="50000" step="1" placeholder="Custom amount (₹10 – ₹50,000)" value="${esc(state.topupRupees)}" aria-label="Top-up amount in rupees" />
        </div>
        <button class="btn btn-success btn-block" data-action="create-topup-qr" type="button" ${!initData ? "disabled" : ""}>
          ${initData ? `${uiCe("card", "💳")} Generate Payment QR` : "Open in Telegram to Top Up"}
        </button>
      </div>

      <div class="card stagger-item" style="--i:2">
        <h3 class="card-title">${uiCe("promo", "🎟")} Redeem Promo Code</h3>
        <div class="input-row">
          <input id="promo-input" class="field-input" type="text" autocomplete="off" autocapitalize="characters" placeholder="Enter promo code" maxlength="64" style="text-transform:uppercase;" aria-label="Promo code" />
          <button class="btn btn-primary" data-action="redeem-promo" type="button" ${!initData ? "disabled" : ""}>Apply</button>
        </div>
      </div>

      ${state.me && state.me.is_reseller ? `
        <div class="card stagger-item" style="--i:3;border-color:rgba(245,158,11,0.45);">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>${uiCe("admin", "👑")} Reseller Perk Active</strong>
            <span class="badge badge-gold">${esc(state.me.reseller_discount)}% OFF</span>
          </div>
          <p class="muted" style="margin:6px 0 0;">Discounted pricing applies automatically at checkout.</p>
        </div>` : ""}`;
  }

  function renderProfile() {
    const me = state.me;
    const initials = me && me.first_name ? me.first_name.slice(0, 2).toUpperCase() : "HS";
    const avatarHtml = me && me.photo_url
      ? `<img src="${esc(safeUrl(me.photo_url))}" alt="Avatar" />`
      : esc(initials);
    return `
      <section class="profile-hero stagger-item" style="--i:0">
        <div class="avatar">${avatarHtml}</div>
        <div style="min-width:0;flex:1;">
          <div class="profile-name">${esc(me ? me.first_name : "Guest Preview")}</div>
          <div class="profile-sub">${me ? `${me.username ? `@${esc(me.username)} · ` : ""}ID ${esc(me.user_id)}` : "Open inside Telegram for full account"}</div>
          ${me ? `<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;">
            <button class="badge badge-soft" data-copy="${esc(me.user_id)}" data-copy-msg="User ID copied!" type="button">Copy ID</button>
            ${me.is_reseller ? `<span class="badge badge-gold">Reseller ${esc(me.reseller_discount)}%</span>` : ""}
            ${me.is_admin ? `<span class="badge badge-in">Admin</span>` : ""}
          </div>` : ""}
        </div>
      </section>

      ${me ? `
        <div class="stats-grid-4 stagger-item" style="--i:1">
          <div class="stat-box"><strong>${esc(fmtInr(me.total_spent_paise))}</strong><span>Total Spent</span></div>
          <div class="stat-box"><strong>${Number(me.keys_count || 0)}</strong><span>Keys Owned</span></div>
          <div class="stat-box"><strong>${Number(me.total_referrals || 0)}</strong><span>Referrals</span></div>
          <div class="stat-box"><strong>${esc(fmtInr(me.referral_earnings_paise))}</strong><span>Referral Earned</span></div>
        </div>
        ${me.referral_link ? `
          <div class="card stagger-item" style="--i:2">
            <h3 class="card-title">${uiCe("gift", "🎁")} Invite &amp; Earn</h3>
            <p class="muted" style="margin:0 0 10px;">Share your link with friends to track referrals and earn rewards.</p>
            <div class="key-code-box" style="margin-bottom:9px;">
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(me.referral_link)}</span>
            </div>
            <div class="row-actions">
              <button class="btn btn-ghost btn-sm" data-copy="${esc(me.referral_link)}" data-copy-msg="Referral link copied!" type="button">Copy Link</button>
              <button class="btn btn-primary btn-sm" data-action="share-referral" type="button">Share on Telegram</button>
            </div>
          </div>` : ""}` : ""}

      <div class="card stagger-item" style="--i:3">
        <h3 class="card-title">${uiCe("trophy", "🏆")} Top Buyers</h3>
        ${state.leaderboard.length ? state.leaderboard.slice(0, 5).map((u) => `
          <div class="leader-row">
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="leader-rank">#${u.rank}</span>
              <span>${esc(u.first_name)}</span>
            </div>
            <strong class="text-success">${esc(fmtInr(u.total_spent_paise))}</strong>
          </div>`).join("") : `<p class="muted" style="margin:0;">Leaderboard updates automatically after purchases.</p>`}
      </div>

      <div class="card stagger-item" style="--i:4">
        <h3 class="card-title">${uiCe("chat", "💬")} Support Ticket</h3>
        <textarea id="ticket-msg" class="field-textarea" placeholder="Describe your issue or order ID..." maxlength="1500" aria-label="Support message"></textarea>
        <div class="row-actions" style="margin-top:9px;">
          <button class="btn btn-primary btn-sm" data-action="send-ticket" type="button" ${!initData ? "disabled" : ""}>Send Ticket</button>
          <button class="btn btn-ghost btn-sm" data-action="open-support" type="button">Direct Support</button>
        </div>
      </div>

      <div class="row-actions">
        <button class="btn btn-ghost btn-sm" data-action="open-faq" type="button">FAQ</button>
        <button class="btn btn-ghost btn-sm" data-action="open-tos" type="button">Terms</button>
      </div>`;
  }

  function render() {
    updateHeader();
    const container = $("view-container");
    cleanupLottie(container);
    if (state.tab === "home") container.innerHTML = renderHome();
    else if (state.tab === "store") container.innerHTML = renderStore();
    else if (state.tab === "keys") container.innerHTML = renderKeys();
    else if (state.tab === "wallet") container.innerHTML = renderWallet();
    else container.innerHTML = renderProfile();

    hydrateCustomEmojis(container);

    const searchInput = $("store-search");
    if (searchInput) {
      searchInput.addEventListener("input", (e) => {
        state.search = e.target.value;
        clearTimeout(state.searchDebounce);
        if (state.searchAbort) { state.searchAbort.abort(); state.searchAbort = null; }
        state.searchDebounce = setTimeout(async () => {
          const ctrl = new AbortController();
          state.searchAbort = ctrl;
          try {
            await loadProducts(ctrl.signal);
          } catch (err) {
            if (err && err.aborted) return;
            return;
          }
          if (state.tab === "store") {
            const box = $("store-results");
            if (box) {
              cleanupLottie(box);
              box.innerHTML = state.products.length ? state.products.map((p, i) => productCardHtml(p, i)).join("") : `
                <div class="empty-state">
                  <div class="empty-icon">${uiCe("search", "🔍", "tg-ce-xl")}</div>
                  <h3>No matching panels</h3>
                  <p>Try another keyword or category.</p>
                </div>`;
              hydrateCustomEmojis(box);
            }
          }
        }, 200);
      });
    }
  }

  function openProductSheet(productId) {
    const pool = state.products.concat(state.allProducts);
    const p = pool.find((item) => item.id === Number(productId));
    if (!p) return;
    haptic("light");

    const firstInStock = p.plans.find((pl) => pl.stock > 0) || p.plans[0] || null;
    state.selectedPlanId = firstInStock ? firstInStock.id : null;

    const mediaBlock = p.media_url
      ? (p.media_type === "video"
          ? `<video class="sheet-media" src="${esc(safeUrl(p.media_url))}" controls playsinline></video>`
          : `<img class="sheet-media" src="${esc(safeUrl(p.media_url))}" alt="${esc(p.name)}" />`)
      : "";

    const actionLinks = [];
    if (p.demo_url) {
      actionLinks.push(`<button class="btn btn-ghost btn-sm" data-open-url="${esc(safeUrl(p.demo_url))}" type="button">▶ Watch Demo</button>`);
    }
    if (p.download_link) {
      actionLinks.push(`<button class="btn btn-ghost btn-sm" data-open-url="${esc(safeUrl(p.download_link))}" type="button">${uiCe("disk", "📀")} Download APK</button>`);
    }

    const bodyHtml = `
      ${mediaBlock}
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px;">
        <span class="badge badge-soft">${esc(p.type_label)}</span>
        <span class="badge ${p.total_stock > 0 ? "badge-in" : "badge-out"}">${p.total_stock > 0 ? `${p.total_stock} Keys Ready` : "Out of Stock"}</span>
        ${state.me && state.me.is_reseller && state.me.reseller_discount > 0 ? `<span class="badge badge-gold">-${esc(state.me.reseller_discount)}% Reseller</span>` : ""}
      </div>
      ${actionLinks.length ? `<div class="row-actions" style="margin:10px 0;">${actionLinks.join("")}</div>` : ""}
      <div class="rich-desc">${p.description_html || "Instant key delivery after payment."}</div>
      <div style="font-family:var(--font-ui);font-size:12.5px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase;margin-bottom:8px;">Select Duration Plan</div>
      <div class="plan-list" id="sheet-plan-list">
        ${p.plans.length ? p.plans.map((pl) => {
          const disc = discountedPaise(pl.price_paise);
          const hasDisc = disc < pl.price_paise;
          const out = pl.stock <= 0;
          const sel = pl.id === state.selectedPlanId;
          return `
            <div class="plan-item ${sel ? "selected" : ""} ${out ? "out" : ""}" data-select-plan="${pl.id}" data-out="${out ? "1" : "0"}" role="button" tabindex="${out ? "-1" : "0"}">
              <div>
                <div class="plan-dur">${esc(pl.duration)}</div>
                <div class="plan-stock">${out ? "Out of stock" : `${pl.stock} available`}</div>
              </div>
              <div class="plan-price-wrap">
                ${hasDisc ? `<span class="plan-strike">${esc(fmtInr(pl.price_paise))}</span>` : ""}
                <span class="plan-price">${esc(fmtInr(disc))}</span>
              </div>
            </div>`;
        }).join("") : `<p class="muted">No plans configured yet for this panel.</p>`}
      </div>`;

    openSheet({
      titleHtml: `${productCe(p, "tg-ce-lg")}<span>${esc(p.name)}</span>`,
      bodyHtml,
      footerHtml: buildProductFooter(p),
    });
  }

  function buildProductFooter(p) {
    const plan = p.plans.find((pl) => pl.id === state.selectedPlanId);
    if (!plan || plan.stock <= 0) {
      return `<button class="btn btn-ghost btn-block" disabled type="button">Currently Out of Stock</button>`;
    }
    if (!initData) {
      return `<button class="btn btn-cta btn-block" type="button" data-action="prompt-tg">Open in Telegram to Buy (${esc(fmtInr(discountedPaise(plan.price_paise)))})</button>`;
    }
    const price = discountedPaise(plan.price_paise);
    const bal = state.me ? state.me.balance_paise : 0;
    const canWallet = bal >= price;
    return `
      <div class="row-actions">
        <button class="btn btn-success" data-pay-wallet="${plan.id}" type="button" ${canWallet ? "" : "disabled"}>
          Wallet (${esc(fmtInr(bal))})
        </button>
        <button class="btn btn-cta" data-pay-qr="${plan.id}" type="button">
          Pay QR · ${esc(fmtInr(price))}
        </button>
      </div>`;
  }

  function showDeliveredKeySheet(data) {
    haptic("success");
    const dlBtn = data.download_link
      ? `<button class="btn btn-ghost btn-block" data-open-url="${esc(safeUrl(data.download_link))}" type="button">${uiCe("disk", "📀")} Download APK</button>`
      : "";
    openSheet({
      titleHtml: `${uiCe("success", "✅", "tg-ce-lg")}<span>Key Delivered!</span>`,
      bodyHtml: `
        <div style="text-align:center;margin-bottom:14px;">
          <div style="display:flex;justify-content:center;margin-bottom:8px;">${uiCe("success", "✅", "tg-ce-xl")}</div>
          <div style="font-family:var(--font-ui);font-size:17px;font-weight:700;">${esc(data.product || "Panel")}</div>
          <div class="muted">${esc(data.duration || "")} · Expires ${esc(fmtDate(data.expiry))}</div>
        </div>
        <div class="key-code-box" style="padding:13px;font-size:13px;justify-content:center;text-align:center;">
          <span>${esc(data.key)}</span>
        </div>
        <p class="muted" style="text-align:center;margin:10px 0 0;">Saved permanently in your Keys tab.</p>`,
      footerHtml: `
        <button class="btn btn-success btn-block" data-copy="${esc(data.key)}" data-copy-msg="Key copied!" type="button">Copy Key</button>
        ${dlBtn}
        <button class="btn btn-ghost btn-block" data-action="view-my-keys" type="button">View All Keys</button>`,
    });
  }

  function showQrSheet(order) {
    state.activeOrder = order;
    stopQrTimer();
    const upi = safeUrl(order.upi_uri);
    openSheet({
      title: order.order_type === "FUND" ? "Wallet Top-Up QR" : "Scan & Pay QR",
      bodyHtml: `
        <div class="qr-wrap">
          <div class="qr-timer">${uiCe("time", "⌛")} <span id="qr-countdown">15:00</span></div>
          <div style="font-family:var(--font-display);font-size:24px;color:#fde68a;">${esc(fmtInr(order.amount_paise))}</div>
          <div class="muted">${esc(order.label || order.payee_name || "UPI Payment")}</div>
          <div class="qr-frame">
            <img src="data:image/png;base64,${esc(order.qr_image_b64)}" alt="UPI QR Code" />
          </div>
          <div class="key-code-box" style="width:100%;margin-bottom:8px;">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(order.order_id)}</span>
            <button class="btn btn-ghost btn-sm" data-copy="${esc(order.order_id)}" data-copy-msg="Order ID copied!" type="button">Copy ID</button>
          </div>
          <div id="qr-status-msg" class="muted">After paying, tap <strong>Verify Payment</strong> below.</div>
        </div>`,
      footerHtml: `
        ${upi ? `<button class="btn btn-ghost btn-block" data-open-url="${esc(upi)}" type="button">Open UPI App</button>` : ""}
        <button class="btn btn-success btn-block" id="verify-qr-btn" data-verify-order="${esc(order.order_id)}" type="button">I've Paid · Verify Payment</button>`,
      lockClose: true,
      onOpen: () => startQrCountdown(order.expires_at),
    });
  }

  async function handleWalletBuy(planId, btn) {
    const pool = state.products.concat(state.allProducts);
    const prod = pool.find((p) => p.plans.some((pl) => pl.id === Number(planId)));
    const plan = prod && prod.plans.find((pl) => pl.id === Number(planId));
    if (plan) {
      const cost = fmtInr(discountedPaise(plan.price_paise));
      const confirmed = await confirmAction(`Buy ${prod.name} (${plan.duration}) for ${cost} from your wallet balance?`);
      if (!confirmed) return;
    }
    btn.disabled = true;
    btn.innerHTML = `<span class="spin"></span> Purchasing…`;
    try {
      const res = await api("/api/purchase/wallet", {
        method: "POST",
        body: { plan_id: Number(planId) },
      });
      if (state.me) state.me.balance_paise = res.balance_paise;
      updateHeader();
      showDeliveredKeySheet(res);
      await Promise.all([loadProducts(), loadMe(), loadKeys()]);
    } catch (err) {
      haptic("error");
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "Retry Wallet";
    }
  }

  async function handleCreateQr(body, btn) {
    const prev = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spin"></span> Creating QR…`;
    try {
      const res = await api("/api/payment/create", { method: "POST", body });
      haptic("light");
      showQrSheet(res);
    } catch (err) {
      haptic("error");
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.innerHTML = prev;
      hydrateCustomEmojis(btn);
    }
  }

  async function handleVerifyQr(orderId, btn) {
    const prev = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spin"></span> Checking…`;
    const statusEl = $("qr-status-msg");
    try {
      const res = await api("/api/payment/verify", {
        method: "POST",
        body: { order_id: orderId },
      });
      if (res.verified && res.status === "PAID") {
        stopQrTimer();
        showDeliveredKeySheet(res);
        await Promise.all([loadProducts(), loadMe(), loadKeys()]);
        return;
      }
      if (res.verified && res.status === "APPROVED") {
        stopQrTimer();
        haptic("success");
        if (state.me && res.balance_paise != null) state.me.balance_paise = res.balance_paise;
        updateHeader();
        toast(`Added ${fmtInr(res.amount_paise)} to wallet!`, "success");
        closeSheet();
        await loadMe();
        setActiveTab("wallet");
        return;
      }
      if (statusEl) statusEl.textContent = res.message || "Payment not detected yet.";
      toast(res.message || "Not detected yet.", res.verified ? "success" : "info");
    } catch (err) {
      haptic("error");
      if (statusEl) statusEl.textContent = err.message;
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.innerHTML = prev;
    }
  }

  function openSetupSheet() {
    const b = state.bootstrap || {};
    const vid = safeUrl(b.setup_video_url || b.how_to_video);
    openSheet({
      titleHtml: `${uiCe("rocket", "🚀", "tg-ce-lg")}<span>Setup Guide</span>`,
      bodyHtml: `
        <p class="muted" style="margin-top:0;">${esc(b.setup_video_caption || b.how_to_text || "Follow the quick setup guide to activate your key.")}</p>
        ${vid && /\.(mp4|webm|mov)(\?|$)/i.test(vid) ? `<video class="sheet-media" src="${esc(vid)}" controls playsinline></video>` : ""}
        ${vid ? `<button class="btn btn-cta btn-block" data-open-url="${esc(vid)}" type="button">Watch Full Setup Video ↗</button>` : `<div class="empty-state"><p>Setup video link hasn't been configured yet.</p></div>`}`,
    });
  }

  function openStockSheet() {
    const s = state.stock;
    if (!s || !s.items) return toast("Stock data is loading…");
    openSheet({
      titleHtml: `${uiCe("stock", "📦", "tg-ce-lg")}<span>Live Stock (${s.total_keys} keys)</span>`,
      bodyHtml: s.items.map((item) => {
        const prod = state.allProducts.find((p) => p.id === item.id) || state.products.find((p) => p.id === item.id);
        return `
          <div class="card" style="margin-bottom:8px;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
              <strong style="display:inline-flex;align-items:center;gap:6px;">${prod ? productCe(prod) : ""}${esc(item.name)}</strong>
              <span class="badge ${item.total_stock > 0 ? "badge-in" : "badge-out"}">${item.total_stock} left</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${item.plans.map((pl) => `<span class="badge badge-soft">${esc(pl.duration)}: ${pl.stock}</span>`).join("")}
            </div>
          </div>`;
      }).join("") || `<div class="empty-state"><p>No active panels yet.</p></div>`,
    });
  }

  function openDownloadsSheet() {
    const b = state.bootstrap || {};
    const prodsWithApk = (state.allProducts.length ? state.allProducts : state.products).filter((p) => p.download_link);
    openSheet({
      titleHtml: `${uiCe("disk", "📀", "tg-ce-lg")}<span>Downloads &amp; APKs</span>`,
      bodyHtml: `
        ${b.global_channel_link ? `<button class="btn btn-primary btn-block" style="margin-bottom:12px;" data-open-url="${esc(safeUrl(b.global_channel_link))}" type="button">Open Main Download Channel ↗</button>` : ""}
        ${prodsWithApk.map((p) => `
          <div class="card" style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
            <div style="display:flex;align-items:center;gap:9px;">
              ${productCe(p, "tg-ce-lg")}
              <div>
                <div style="font-family:var(--font-ui);font-weight:700;">${esc(p.name)}</div>
                <div class="muted">${esc(p.type_label)}</div>
              </div>
            </div>
            <button class="btn btn-ghost btn-sm" data-open-url="${esc(safeUrl(p.download_link))}" type="button">APK ↗</button>
          </div>`).join("") || `<p class="muted">Individual APK links appear inside each panel once added by admin.</p>`}`,
    });
  }

  // Global delegated click handler
  document.addEventListener("click", async (e) => {
    const target = e.target.closest("button, article, div[data-select-plan], div[data-action]");
    if (!target) {
      if (e.target.id === "sheet-backdrop") closeSheet();
      return;
    }

    if (target.id === "sheet-close-btn") return closeSheet();

    if (target.dataset.tab) {
      haptic("light");
      return setActiveTab(target.dataset.tab);
    }
    if (target.dataset.openProduct) return openProductSheet(target.dataset.openProduct);
    if (target.dataset.openUrl) return openExternal(target.dataset.openUrl);
    if (target.dataset.copy) return copyText(target.dataset.copy, target.dataset.copyMsg || "Copied!", target);

    if (target.dataset.catJump) {
      haptic("light");
      state.category = target.dataset.catJump;
      await loadProducts();
      return setActiveTab("store");
    }
    if (target.dataset.catFilter) {
      haptic("light");
      state.category = target.dataset.catFilter;
      await loadProducts();
      return render();
    }
    if (target.dataset.selectPlan) {
      if (target.dataset.out === "1") return;
      state.selectedPlanId = Number(target.dataset.selectPlan);
      document.querySelectorAll("#sheet-plan-list .plan-item").forEach((el) => {
        el.classList.toggle("selected", Number(el.dataset.selectPlan) === state.selectedPlanId);
      });
      const pool = state.products.concat(state.allProducts);
      const activeProd = pool.find((pr) => pr.plans.some((pl) => pl.id === state.selectedPlanId));
      if (activeProd) $("sheet-footer").innerHTML = buildProductFooter(activeProd);
      return;
    }
    if (target.dataset.payWallet) return handleWalletBuy(target.dataset.payWallet, target);
    if (target.dataset.payQr) return handleCreateQr({ order_type: "PRODUCT", plan_id: Number(target.dataset.payQr) }, target);
    if (target.dataset.verifyOrder) return handleVerifyQr(target.dataset.verifyOrder, target);

    if (target.dataset.topupPreset) {
      state.topupRupees = Number(target.dataset.topupPreset);
      const inp = $("topup-custom-input");
      if (inp) inp.value = String(state.topupRupees);
      document.querySelectorAll(".amount-pill").forEach((el) => {
        el.classList.toggle("active", Number(el.dataset.topupPreset) === state.topupRupees);
      });
      return;
    }

    const action = target.dataset.action;
    if (action === "go-home") return setActiveTab("home");
    if (action === "go-store") return setActiveTab("store");
    if (action === "go-wallet") return setActiveTab("wallet");
    if (action === "view-my-keys") { closeSheet(); return setActiveTab("keys"); }
    if (action === "clear-filters") { state.category = "all"; state.search = ""; await loadProducts(); return render(); }
    if (action === "refresh-keys") { await loadKeys(); return render(); }
    if (action === "open-setup") return openSetupSheet();
    if (action === "open-stock") return openStockSheet();
    if (action === "open-downloads") return openDownloadsSheet();
    if (action === "prompt-tg") {
      if (state.bootstrap && state.bootstrap.bot_username) {
        return openExternal(`https://t.me/${state.bootstrap.bot_username}`);
      }
      return toast("Open this store inside Telegram to purchase.", "info");
    }
    if (action === "open-support") {
      const sup = state.bootstrap && state.bootstrap.support_url;
      if (sup) return openExternal(sup);
      return toast("Support handle: " + ((state.bootstrap && state.bootstrap.support_user) || "Not set"));
    }
    if (action === "open-faq") {
      return openSheet({ title: "FAQ", bodyHtml: `<div class="rich-desc" style="margin-top:0;">${esc((state.bootstrap && state.bootstrap.faq_text) || "No FAQ set yet.")}</div>` });
    }
    if (action === "open-tos") {
      return openSheet({ title: "Terms of Service", bodyHtml: `<div class="rich-desc" style="margin-top:0;">${esc((state.bootstrap && state.bootstrap.tos_text) || "No Terms set yet.")}</div>` });
    }
    if (action === "share-referral" && state.me && state.me.referral_link) {
      const text = encodeURIComponent("Check out this fast Panel Store for Root, Non-Root, iOS & PC keys!");
      const url = encodeURIComponent(state.me.referral_link);
      return openExternal(`https://t.me/share/url?url=${url}&text=${text}`);
    }
    if (action === "create-topup-qr") {
      const inp = $("topup-custom-input");
      const amt = Number(inp ? inp.value : state.topupRupees);
      if (!Number.isFinite(amt) || amt < 10 || amt > 50000) {
        return toast("Enter an amount between ₹10 and ₹50,000.", "error");
      }
      state.topupRupees = amt;
      return handleCreateQr({ order_type: "FUND", amount_rupees: amt }, target);
    }
    if (action === "redeem-promo") {
      const inp = $("promo-input");
      const code = String(inp ? inp.value : "").trim().toUpperCase();
      if (!code) return toast("Enter a promo code.", "error");
      target.disabled = true;
      try {
        const res = await api("/api/promo/redeem", { method: "POST", body: { code } });
        haptic("success");
        if (state.me) state.me.balance_paise = res.balance_paise;
        if (inp) inp.value = "";
        updateHeader();
        toast(res.message, "success");
        render();
      } catch (err) {
        haptic("error");
        toast(err.message, "error");
      } finally {
        target.disabled = false;
      }
      return;
    }
    if (action === "send-ticket") {
      const ta = $("ticket-msg");
      const msg = String(ta ? ta.value : "").trim();
      if (msg.length < 5) return toast("Write at least 5 characters.", "error");
      target.disabled = true;
      try {
        const res = await api("/api/ticket", { method: "POST", body: { message: msg } });
        haptic("success");
        if (ta) ta.value = "";
        toast(res.message, "success");
      } catch (err) {
        haptic("error");
        toast(err.message, "error");
      } finally {
        target.disabled = false;
      }
    }
  });

  async function loadBootstrap() {
    state.bootstrap = await api("/api/bootstrap");
    state.customEmojis = (state.bootstrap && state.bootstrap.custom_emojis) || {};
  }
  async function loadProducts(signal = undefined) {
    const qs = new URLSearchParams();
    qs.set("category", state.category || "all");
    if (state.search.trim()) qs.set("q", state.search.trim());
    const data = await api(`/api/products?${qs.toString()}`, signal ? { signal } : {});
    state.products = data.items || [];
    if ((state.category || "all") === "all" && !state.search.trim()) {
      state.allProducts = state.products.slice();
    }
  }
  async function loadStock() { state.stock = await api("/api/stock"); }
  async function loadLeaderboard() {
    const data = await api("/api/leaderboard");
    state.leaderboard = data.items || [];
  }
  async function loadMe() {
    if (!initData) return;
    try {
      state.me = await api("/api/me");
    } catch (err) {
      if (err.code === "BANNED") toast(err.message, "error");
    }
  }
  async function loadKeys() {
    if (!initData) return;
    try {
      const data = await api("/api/me/keys?limit=100");
      state.keys = data.items || [];
      state.keysTotal = data.total || state.keys.length;
    } catch (_) {}
  }

  function handleStartParam() {
    const sp = tg && tg.initDataUnsafe ? String(tg.initDataUnsafe.start_param || "").trim() : "";
    if (!sp) return;
    const catMatch = sp.match(/^cat_(root|nonroot|ios|pc)$/i);
    if (catMatch) {
      state.category = catMatch[1].toLowerCase();
      setActiveTab("store");
      loadProducts().then(() => render()).catch(() => {});
      return;
    }
    const tabMatch = sp.match(/^tab_(home|store|keys|wallet|profile)$/i);
    if (tabMatch) {
      setActiveTab(tabMatch[1].toLowerCase());
      return;
    }
    const prodMatch = sp.match(/^prod_(\d{1,12})$/i);
    if (prodMatch) {
      openProductSheet(Number(prodMatch[1]));
    }
  }

  async function boot() {
    syncOfflineBanner();
    try {
      await Promise.all([
        loadBootstrap(),
        loadProducts(),
        loadStock(),
        loadLeaderboard(),
        loadMe(),
        loadKeys(),
      ]);
      render();
      handleStartParam();
    } catch (err) {
      $("view-container").innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">⚠️</div>
          <h3>Could not load store</h3>
          <p>${esc(err.message || "Please try again shortly.")}</p>
          <button class="btn btn-primary btn-sm" onclick="location.reload()" type="button">Retry</button>
        </div>`;
    }
  }

  boot();
})();
