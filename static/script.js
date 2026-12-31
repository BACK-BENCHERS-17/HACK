(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const initData = tg && typeof tg.initData === "string" ? tg.initData : "";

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
      const hdr = "#10151d";
      const bg = "#0c1016";
      if (tgSupports("6.1") && tg.setHeaderColor) tg.setHeaderColor(hdr);
      if (tgSupports("6.1") && tg.setBackgroundColor) tg.setBackgroundColor(bg);
      if (tgSupports("7.10") && tg.setBottomBarColor) tg.setBottomBarColor(hdr);
    } catch (_) {}
  }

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
  };

  // In-memory cache for fetched Telegram custom emoji assets: id -> { format, url, json } | null
  const emojiAssetCache = new Map();
  const emojiInflight = new Map();
  const activeLottieInstances = [];
  let lottieReadyPromise = null;

  const CAT_META = {
    root: { label: "Root", emojiKey: "shield", fallback: "🛡" },
    nonroot: { label: "Non-Root", emojiKey: "mobile", fallback: "📱" },
    ios: { label: "iOS", emojiKey: "apple", fallback: "🍏" },
    pc: { label: "PC", emojiKey: "globe", fallback: "🌐" },
  };

  const CHEVRON_SVG = `<svg class="chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>`;
  const CHECK_SVG = `<svg class="check-svg" viewBox="0 0 56 56" aria-hidden="true"><circle class="check-circle" cx="28" cy="28" r="25"/><path class="check-mark" d="M17 29l7 7 15-16"/></svg>`;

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
    if (/^\/api\/tg-media\/[A-Za-z0-9_\/-]+$/.test(raw)) return raw;
    if (/^https?:\/\//i.test(raw) || /^upi:\/\//i.test(raw)) return raw;
    return "";
  }

  function isVideoType(url, mtype = "") {
    const t = String(mtype || "").toLowerCase();
    if (t === "video" || t === "animation") return true;
    return /\.(mp4|webm|mov|m4v)(\?|$)/i.test(String(url || ""));
  }

  function botDeepLink(startParam) {
    const uname = String((state.bootstrap && state.bootstrap.bot_username) || "IRFAN_PANEL_STORE_BOT").replace(/^@/, "");
    return `https://t.me/${uname}?start=${encodeURIComponent(startParam)}`;
  }

  function buildStockFromProducts(items) {
    const list = Array.isArray(items) ? items : [];
    const cats = { root: { products: 0, keys: 0 }, nonroot: { products: 0, keys: 0 }, ios: { products: 0, keys: 0 }, pc: { products: 0, keys: 0 } };
    let totalKeys = 0;
    let autoPlans = 0;
    for (const item of list) {
      const targets = item.type === "both" ? ["root", "nonroot", "ios", "pc"] : [item.type];
      for (const t of targets) {
        if (cats[t]) {
          cats[t].products += 1;
          cats[t].keys += Number(item.total_stock || 0);
        }
      }
      totalKeys += Number(item.total_stock || 0);
      autoPlans += (item.plans || []).filter((pl) => pl.api_auto).length;
    }
    return { ok: true, categories: cats, total_products: list.length, total_keys: totalKeys, auto_api_plans: autoPlans, items: list };
  }

  function renderMediaEl(url, mtype, cls = "", opts = {}) {
    const clean = safeUrl(url);
    if (!clean) return "";
    const isProxied = clean.startsWith("/api/tg-media/");
    if (isVideoType(clean, mtype)) {
      // Zero video egress on Render Free: NEVER auto-download/autoplay proxied videos!
      if (isProxied) {
        const tgLink = opts.tgStartParam ? botDeepLink(opts.tgStartParam) : "";
        if (opts.sheetMode) {
          return `
            <div class="tg-video-card">
              <div class="tg-video-icon">
                <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg>
              </div>
              <div class="tg-video-copy">
                <strong>${esc(opts.alt || "HD Preview Video")}</strong>
                <span>Streams instantly in Telegram (HD, zero lag)</span>
              </div>
              ${tgLink ? `<button class="btn btn-primary btn-sm" data-open-url="${esc(tgLink)}" type="button">Watch HD</button>` : ""}
            </div>`;
        }
        const catCls = opts.cat ? `poster-cat-${esc(opts.cat)}` : "poster-cat-default";
        const pillCls = opts.pillPos === "top" ? "video-pill-overlay pill-top" : "video-pill-overlay";
        return `
          <div class="video-thumb-poster ${catCls}">
            <div class="poster-logo-ring">
              ${ceHtml(opts.fallbackEmojiId || "", opts.fallbackEmoji || "🎮", "tg-ce-banner")}
            </div>
            <span class="${pillCls}" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="currentColor"><polygon points="6 4 20 12 6 20 6 4"/></svg>
              <span>Demo</span>
            </span>
          </div>`;
      }
      // External HTTPS videos load directly from their own CDN (0 bytes on Render) with preload="none".
      const attrs = ['playsinline', 'webkit-playsinline', 'preload="none"'];
      if (opts.controls !== false) attrs.push("controls");
      if (opts.muted) attrs.push("muted", "defaultMuted");
      if (opts.loop) attrs.push("loop");
      if (opts.fallbackEmojiId || opts.fallbackEmoji) {
        attrs.push(`data-vid-fb-id="${esc(opts.fallbackEmojiId || "")}"`);
        attrs.push(`data-vid-fb="${esc(opts.fallbackEmoji || "🎮")}"`);
      }
      return `<video class="${cls}" src="${esc(clean)}" ${attrs.join(" ")}></video>`;
    }
    const fbAttrs = (opts.fallbackEmojiId || opts.fallbackEmoji)
      ? ` data-img-fb-id="${esc(opts.fallbackEmojiId || "")}" data-img-fb="${esc(opts.fallbackEmoji || "🎮")}"`
      : "";
    return `<img class="${cls}" src="${esc(clean)}" alt="${esc(opts.alt || "Media")}" loading="${opts.eager ? "eager" : "lazy"}" decoding="async"${fbAttrs} />`;
  }

  // Mobile & Desktop WebViews: trigger autoplay, handle Range/codec errors, and auto-upgrade mislabeled video <img>
  function activateVideos(rootEl = document) {
    // 1. If an <img> fails (e.g. a video file_id was accidentally labeled media_type="photo"), try <video> once
    rootEl.querySelectorAll("img").forEach((img) => {
      if (img.dataset.imgBound) return;
      img.dataset.imgBound = "1";
      const src = img.getAttribute("src") || "";
      if (!src.startsWith("/api/tg-media/") && !/\.(mp4|webm|mov|m4v)(\?|$)/i.test(src)) return;
      img.addEventListener("error", () => {
        if (!img.parentElement) return;
        const holder = document.createElement("div");
        holder.className = "banner-center-emoji";
        holder.innerHTML = ceHtml(img.dataset.imgFbId || "", img.dataset.imgFb || "🎮", "tg-ce-banner");
        img.replaceWith(holder);
        hydrateCustomEmojis(holder);
      }, { once: true });
    });

    // 2. Bind every <video> with autoplay kick, Low Power Mode controls fallback, and clean emoji/error fallback
    const vids = rootEl.querySelectorAll("video");
    vids.forEach((v) => {
      if (v.dataset.vidBound) return;
      v.dataset.vidBound = "1";
      v.playsInline = true;
      v.setAttribute("playsinline", "");
      v.setAttribute("webkit-playsinline", "");
      const wantsControls = v.hasAttribute("controls");
      if (!wantsControls) {
        v.muted = true;
        v.defaultMuted = true;
      }
      const handleFail = () => {
        if (!v.parentElement) return;
        const fbId = v.dataset.vidFbId || "";
        const fbChar = v.dataset.vidFb || "🎮";
        if (wantsControls) {
          const box = document.createElement("div");
          box.className = "media-fallback-box";
          box.innerHTML = `${ceHtml(fbId, fbChar, "tg-ce-xl")}<span class="muted">Video preview unavailable inline (may exceed 20 MB limit).</span>`;
          v.replaceWith(box);
          hydrateCustomEmojis(box);
        } else {
          const holder = document.createElement("div");
          holder.className = "banner-center-emoji";
          holder.innerHTML = ceHtml(fbId, fbChar, "tg-ce-banner");
          v.replaceWith(holder);
          hydrateCustomEmojis(holder);
        }
      };
      v.addEventListener("error", handleFail, { once: true });

      if (v.hasAttribute("autoplay")) {
        const tryPlay = () => {
          const p = v.play();
          if (p && typeof p.catch === "function") {
            p.catch(() => {
              if (!v.hasAttribute("controls")) {
                v.setAttribute("controls", "");
              }
            });
          }
        };
        if (v.readyState >= 2) tryPlay();
        else v.addEventListener("loadeddata", tryPlay, { once: true });
      }
    });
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

  // Ensure FULL lottie.min.js is loaded (supports masks/mattes/expressions used by Telegram .tgs emojis)
  function ensureLottieLoaded(timeoutMs = 6000) {
    if (window.lottie && typeof window.lottie.loadAnimation === "function") {
      return Promise.resolve(true);
    }
    if (lottieReadyPromise) return lottieReadyPromise;

    lottieReadyPromise = new Promise((resolve) => {
      const start = Date.now();
      let injectedFallback = false;
      const check = () => {
        if (window.lottie && typeof window.lottie.loadAnimation === "function") {
          return resolve(true);
        }
        const elapsed = Date.now() - start;
        if (!injectedFallback && elapsed > 1200) {
          injectedFallback = true;
          const s = document.createElement("script");
          s.src = "https://cdn.jsdelivr.net/npm/lottie-web@5.12.2/build/player/lottie.min.js";
          s.async = true;
          document.head.appendChild(s);
        }
        if (elapsed >= timeoutMs) {
          lottieReadyPromise = null;
          return resolve(false);
        }
        setTimeout(check, 60);
      };
      check();
    });
    return lottieReadyPromise;
  }

  // NO normal Unicode emoji rendered up front! Shows clean shimmer box until real Telegram custom emoji loads.
  function ceHtml(id, fallback = "✨", sizeCls = "") {
    const cleanId = String(id || "").trim();
    const fb = esc(fallback || "✨");
    if (/^\d{5,24}$/.test(cleanId)) {
      return `<span class="tg-ce tg-ce-loading ${sizeCls}" data-emoji-id="${cleanId}" data-fallback="${fb}" aria-hidden="true"></span>`;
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

  function showEmojiFallback(el) {
    if (!el || el.dataset.ceLoaded === "1") return;
    el.classList.remove("tg-ce-loading");
    el.textContent = el.dataset.fallback || "";
    el.dataset.ceLoaded = "1";
  }

  async function renderAssetInto(el, asset) {
    if (!el || el.dataset.ceLoaded === "1") return;
    if (!asset) {
      showEmojiFallback(el);
      return;
    }
    if (asset.format === "tgs" && asset.json) {
      const ok = await ensureLottieLoaded();
      if (!document.body.contains(el) || el.dataset.ceLoaded === "1") return;
      if (!ok) {
        showEmojiFallback(el);
        return;
      }
      el.classList.remove("tg-ce-loading");
      el.textContent = "";
      el.dataset.ceLoaded = "1";
      try {
        const anim = window.lottie.loadAnimation({
          container: el,
          renderer: "svg",
          loop: true,
          autoplay: true,
          animationData: JSON.parse(JSON.stringify(asset.json)),
          rendererSettings: {
            preserveAspectRatio: "xMidYMid meet",
            progressiveLoad: true,
          },
        });
        el.classList.add("tg-ce-ready");
        activeLottieInstances.push(anim);
      } catch (_) {
        el.dataset.ceLoaded = "";
        showEmojiFallback(el);
      }
      return;
    }
    if (asset.format === "webm" && asset.url) {
      el.classList.remove("tg-ce-loading");
      el.textContent = "";
      const v = document.createElement("video");
      v.src = asset.url;
      v.muted = true;
      v.loop = true;
      v.autoplay = true;
      v.playsInline = true;
      v.setAttribute("muted", "");
      v.setAttribute("playsinline", "");
      v.setAttribute("aria-hidden", "true");
      v.play().catch(() => {});
      el.appendChild(v);
      el.classList.add("tg-ce-ready");
      el.dataset.ceLoaded = "1";
      return;
    }
    if (asset.format === "img" && asset.url) {
      el.classList.remove("tg-ce-loading");
      el.textContent = "";
      const img = document.createElement("img");
      img.src = asset.url;
      img.alt = "";
      img.decoding = "async";
      el.appendChild(img);
      el.classList.add("tg-ce-ready");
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

  async function preloadCustomEmojis(ids) {
    const clean = Array.from(new Set((ids || []).filter((id) => /^\d{5,24}$/.test(String(id))))).slice(0, 48);
    if (!clean.length) return;
    ensureLottieLoaded();
    try {
      await fetch("/api/custom-emojis/manifest", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: clean }),
      });
    } catch (_) {}
    await Promise.all(clean.map((eid) => fetchEmojiAsset(eid)));
  }

  async function hydrateCustomEmojis(rootEl = document) {
    const nodes = Array.from(rootEl.querySelectorAll(".tg-ce[data-emoji-id]:not([data-ce-loaded])"));
    if (!nodes.length) return;

    const uniqueIds = Array.from(new Set(nodes.map((n) => n.dataset.emojiId).filter(Boolean)));
    const uncached = uniqueIds.filter((id) => !emojiAssetCache.has(id) && !emojiInflight.has(id));

    if (uncached.length > 0) {
      try {
        await fetch("/api/custom-emojis/manifest", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids: uncached.slice(0, 48) }),
        });
      } catch (_) {}
    }

    await Promise.all(
      uniqueIds.map(async (eid) => {
        const asset = await fetchEmojiAsset(eid);
        const targets = nodes.filter(
          (n) => n.dataset.emojiId === eid && document.body.contains(n) && !n.dataset.ceLoaded
        );
        await Promise.all(targets.map((n) => renderAssetInto(n, asset)));
      })
    );
  }

  if (tg) {
    try {
      tg.ready();
      tg.expand();
      applyTgChrome();
      if (typeof tg.onEvent === "function") {
        tg.onEvent("themeChanged", applyTgChrome);
        tg.onEvent("deactivated", () => {
          stopQrTimer();
          activeLottieInstances.forEach((a) => { try { a.pause(); } catch (_) {} });
        });
        tg.onEvent("activated", () => {
          activeLottieInstances.forEach((a) => { try { a.play(); } catch (_) {} });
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

  function haptic(kind = "light") {
    try {
      if (!tgSupports("6.1") || !tg.HapticFeedback) return;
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
      setTimeout(() => el.remove(), 180);
    }, 3000);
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
        btnEl.textContent = "Copied";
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
    const method = String(opts.method || "GET").toUpperCase();
    const isIdempotent = method === "GET" || method === "HEAD";
    const maxAttempts = isIdempotent && !opts.noRetry ? 2 : 1;
    const timeoutMs = Number(opts.timeoutMs || (method === "GET" ? 28000 : 35000));

    let lastErr = null;
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      const headers = Object.assign({}, opts.headers || {});
      if (initData) {
        headers["Authorization"] = `tma ${initData}`;
        headers["X-Telegram-Init-Data"] = initData;
      }
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      if (opts.signal) {
        if (opts.signal.aborted) controller.abort();
        else opts.signal.addEventListener("abort", () => controller.abort(), { once: true });
      }
      const fetchOpts = { ...opts, method, headers, signal: controller.signal };
      delete fetchOpts.timeoutMs;
      delete fetchOpts.noRetry;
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
          const aborted = new Error(opts.signal && opts.signal.aborted ? "Cancelled" : "Request timed out. Please retry.");
          aborted.aborted = true;
          lastErr = aborted;
          if (opts.signal && opts.signal.aborted) throw aborted;
        } else {
          lastErr = err;
          if (err && err.status && err.status < 500) throw err;
        }
        if (attempt < maxAttempts) {
          await new Promise((r) => setTimeout(r, 600));
        }
      } finally {
        clearTimeout(timer);
      }
    }
    throw lastErr || new Error("Network error. Please retry.");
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
    activateVideos($("sheet-panel"));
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
        pill.className = "status-line status-maint";
        txt.textContent = "Maintenance";
        $("maintenance-banner").classList.remove("hidden");
      } else {
        pill.className = "status-line status-online";
        txt.textContent = "Online · 24/7";
        $("maintenance-banner").classList.add("hidden");
      }
      if (!initData) {
        $("browser-banner").classList.remove("hidden");
        const directUrl = safeUrl(
          b.mini_app_url
          || (b.bot_username ? `https://t.me/${b.bot_username}/app` : "https://t.me/IRFAN_PANEL_STORE_BOT/app")
        );
        if (directUrl) {
          const link = $("open-bot-link");
          link.href = directUrl;
          link.textContent = "Open in Telegram";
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
    window.scrollTo({ top: 0 });
  }

  function spotlightCardHtml(p, i) {
    const inStock = p.total_stock > 0 || Boolean(p.has_api_auto);
    const badgeLbl = p.total_stock > 0 ? `${p.total_stock} left` : (p.has_api_auto ? "Auto" : "Out");
    const priceText = p.from_price_paise != null ? `${fmtInr(discountedPaise(p.from_price_paise))}+` : "Soon";
    const mediaHtml = p.media_url && p.media_type !== "link"
      ? renderMediaEl(p.media_url, p.media_type, "", {
          alt: p.name,
          cat: p.type,
          fallbackEmojiId: p.emoji_id,
          fallbackEmoji: p.emoji_fallback || "🎮",
        })
      : `<div class="video-thumb-poster poster-cat-${esc(p.type || "default")}"><div class="poster-logo-ring">${productCe(p, "tg-ce-banner")}</div></div>`;
    return `
      <div class="spotlight-card anim-item" style="--i:${i}" data-open-product="${p.id}" role="button" tabindex="0">
        <div class="spot-media">
          ${mediaHtml}
          <div class="spot-badges">
            <span class="badge badge-dark">${esc(p.type_label)}</span>
            <span class="badge ${inStock ? "badge-in" : "badge-out"}">${badgeLbl}</span>
          </div>
        </div>
        <div class="spot-body">
          <div class="spot-info">
            <div class="spot-title"><span>${esc(p.name)}</span></div>
            <div class="spot-sub">${p.plans.length} plan${p.plans.length === 1 ? "" : "s"}</div>
          </div>
          <span class="spot-price">${esc(priceText)}</span>
        </div>
      </div>`;
  }

  function productRowHtml(p, i) {
    const inStock = p.total_stock > 0 || Boolean(p.has_api_auto);
    const stockTxt = p.total_stock > 0 ? `${p.total_stock} ready` : (p.has_api_auto ? "Auto Key" : "Out");
    const priceText = p.from_price_paise != null ? `${fmtInr(discountedPaise(p.from_price_paise))}+` : "";
    const priceBadge = priceText
      ? `<span class="row-price">${esc(priceText)}</span>`
      : `<span class="badge badge-soft">Soon</span>`;

    return `
      <button class="list-row anim-item" style="--i:${i}" data-open-product="${p.id}" type="button">
        <div class="row-icon row-icon-emoji">${productCe(p, "tg-ce-lg")}</div>
        <div class="row-main">
          <div class="row-title">
            <span class="row-title-text">${esc(p.name)}</span>
          </div>
          <div class="row-meta-inline">
            <span class="meta-dot ${inStock ? "dot-in" : "dot-out"}"></span>
            <span>${esc(stockTxt)}</span>
            <span>·</span>
            <span>${esc(p.type_label)}</span>
            <span>·</span>
            <span>${p.plans.length} plan${p.plans.length === 1 ? "" : "s"}</span>
          </div>
        </div>
        <div class="row-right">
          ${priceBadge}
          ${CHEVRON_SVG}
        </div>
      </button>`;
  }

  function productCardHtml(p, i) {
    const inStock = p.total_stock > 0 || Boolean(p.has_api_auto);
    const stockLbl = p.total_stock > 0 ? `${p.total_stock} ready` : (p.has_api_auto ? "Auto Key" : "Out");
    const priceText = p.from_price_paise != null ? `${fmtInr(discountedPaise(p.from_price_paise))}+` : "Soon";
    const hasVisualMedia = Boolean(p.media_url && p.media_type !== "link");
    const mediaHtml = hasVisualMedia
      ? renderMediaEl(p.media_url, p.media_type, "", {
          alt: p.name,
          cat: p.type,
          pillPos: "top",
          fallbackEmojiId: p.emoji_id,
          fallbackEmoji: p.emoji_fallback || "🎮",
        })
      : `<div class="video-thumb-poster poster-cat-${esc(p.type || "default")}"><div class="poster-logo-ring">${productCe(p, "tg-ce-banner")}</div></div>`;

    return `
      <article class="product-card anim-item" style="--i:${i}" data-open-product="${p.id}">
        <div class="product-banner">
          ${mediaHtml}
          <div class="banner-overlay-badges">
            <span class="badge badge-dark">${esc(p.type_label)}</span>
            <span class="badge ${inStock ? "badge-in" : "badge-out"}">${stockLbl}</span>
          </div>
        </div>
        <div class="product-body">
          <div class="product-head">
            <div class="product-name">
              <span class="product-name-text">${esc(p.name)}</span>
            </div>
            <div class="product-price">${esc(priceText)}</div>
          </div>
          <p class="product-preview">${esc(p.description_text || `${p.plans.length} plans available · Instant delivery`)}</p>
          <div class="product-foot">
            <div class="meta-pills">
              <span class="badge badge-soft">${p.plans.length} plan${p.plans.length === 1 ? "" : "s"}</span>
              ${p.download_link ? `<span class="badge badge-soft">APK</span>` : ""}
              ${(p.demo_url || p.has_telegram_demo) ? `<span class="badge badge-soft">Demo</span>` : ""}
            </div>
            ${CHEVRON_SVG}
          </div>
        </div>
      </article>`;
  }

  function categoryPillsHtml(activeCat, isJump = false) {
    const attr = isJump ? "data-cat-jump" : "data-cat-filter";
    const pills = [
      ["all", "All"],
      ["root", "Root"],
      ["nonroot", "Non-Root"],
      ["ios", "iOS"],
      ["pc", "PC"],
    ];
    return `
      <div class="chips-row">
        ${pills.map(([k, lbl]) => `
          <button class="chip-btn ${activeCat === k ? "active" : ""}" ${attr}="${k}" type="button">${lbl}</button>
        `).join("")}
      </div>`;
  }

  function renderHome() {
    const b = state.bootstrap || {};
    const stats = b.stats || { users: 0, products: 0, available_keys: 0 };
    const pool = state.allProducts.length ? state.allProducts : state.products;
    const spotlight = pool.slice(0, 5);
    const listItems = pool.slice(0, 8);

    return `
      <div class="search-box">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
        <input id="home-search" class="search-input" type="search" placeholder="Search panels…" aria-label="Search panels" />
      </div>

      ${categoryPillsHtml("all", true)}

      ${spotlight.length ? `
        <div class="section-head" style="margin-top:4px;">
          <h2 class="section-label">Featured</h2>
          <button class="section-link" data-action="go-store" type="button">See all</button>
        </div>
        <div class="spotlight-track">${spotlight.map(spotlightCardHtml).join("")}</div>` : ""}

      <div class="live-strip anim-item" style="--i:1">
        <div class="live-stat"><strong class="num">${Number(stats.products || 0)}</strong><span>Panels</span></div>
        <div class="live-stat"><strong class="num">${Number(stats.available_keys || 0)}</strong><span>Keys Ready</span></div>
        <div class="live-stat"><strong class="num">${Number(stats.users || 0)}</strong><span>Members</span></div>
      </div>

      <div class="section-head">
        <h2 class="section-label">All Panels</h2>
        <button class="section-link" data-action="go-store" type="button">Browse</button>
      </div>
      ${listItems.length ? `<div class="group-card">${listItems.map(productRowHtml).join("")}</div>` : `
        <div class="empty-state">
          <h3>No panels yet</h3>
          <p>Admin will publish panels here shortly.</p>
        </div>`}

      <div class="section-head">
        <h2 class="section-label">Quick Access</h2>
      </div>
      <div class="group-card anim-item" style="--i:2">
        <button class="list-row" data-action="open-stock" type="button">
          <div class="row-icon icon-svg"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/></svg></div>
          <div class="row-main">
            <div class="row-title">Live Stock</div>
            <div class="row-sub">Ready keys &amp; Auto API status</div>
          </div>
          ${CHEVRON_SVG}
        </button>
        <button class="list-row" data-action="open-setup" type="button">
          <div class="row-icon icon-svg"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="6 3 20 12 6 21 6 3"/></svg></div>
          <div class="row-main">
            <div class="row-title">Setup Guide</div>
            <div class="row-sub">Tutorial video &amp; channel link</div>
          </div>
          ${CHEVRON_SVG}
        </button>
        <button class="list-row" data-action="open-downloads" type="button">
          <div class="row-icon icon-svg"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></div>
          <div class="row-main">
            <div class="row-title">Downloads &amp; APKs</div>
            <div class="row-sub">Latest panel files</div>
          </div>
          ${CHEVRON_SVG}
        </button>
        <button class="list-row" data-action="open-support" type="button">
          <div class="row-icon icon-svg"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg></div>
          <div class="row-main">
            <div class="row-title">Support</div>
            <div class="row-sub">${esc(b.support_user || "Contact admin")}</div>
          </div>
          ${CHEVRON_SVG}
        </button>
      </div>`;
  }

  function renderStore() {
    return `
      <div class="search-box">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
        <input id="store-search" class="search-input" type="search" placeholder="Search panels, root, iOS, PC…" value="${esc(state.search)}" aria-label="Search panels" />
      </div>
      ${categoryPillsHtml(state.category, false)}
      <div id="store-results" class="product-list">
        ${state.products.length ? state.products.map(productCardHtml).join("") : `
          <div class="empty-state">
            <div class="empty-icon">${uiCe("search", "🔍", "tg-ce-xl")}</div>
            <h3>No matching panels</h3>
            <p>Try clearing your search or switching category.</p>
            <button class="btn btn-secondary btn-sm" data-action="clear-filters" type="button">Reset Filters</button>
          </div>`}
      </div>`;
  }

  function renderKeys() {
    if (!initData) {
      return `
        <div class="empty-state">
          <div class="empty-icon">${uiCe("session", "🔐", "tg-ce-xl")}</div>
          <h3>Open inside Telegram</h3>
          <p>Your purchased keys are tied securely to your Telegram account.</p>
        </div>`;
    }
    if (!state.keys.length) {
      return `
        <div class="empty-state">
          <div class="empty-icon">${uiCe("key", "🔓", "tg-ce-xl")}</div>
          <h3>No keys yet</h3>
          <p>Keys you buy will appear here instantly.</p>
          <button class="btn btn-primary btn-sm" data-action="go-store" type="button">Browse Store</button>
        </div>`;
    }
    const now = Date.now();
    return `
      <div class="section-head" style="margin-top:2px;">
        <h2 class="section-label">${uiCe("key", "🔓", "tg-ce-sm")} My Keys (${state.keysTotal})</h2>
        <button class="section-link" data-action="refresh-keys" type="button">Refresh</button>
      </div>
      ${state.keys.map((k, i) => {
        const expTime = k.expiry_date ? new Date(k.expiry_date).getTime() : 0;
        const active = !expTime || expTime > now;
        return `
          <div class="card anim-item" style="--i:${i}">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin-bottom:9px;">
              <div>
                <div style="font-weight:700;font-size:15.5px;">${esc(k.name)}</div>
                <div class="muted">${esc(k.duration || "License Key")}</div>
              </div>
              <span class="badge ${active ? "badge-in" : "badge-out"}">${active ? "Active" : "Expired"}</span>
            </div>
            <div class="key-code-box">
              <span>${esc(k.key_value)}</span>
              <button class="btn btn-primary btn-sm" data-copy="${esc(k.key_value)}" data-copy-msg="Key copied" type="button">Copy</button>
            </div>
            <div class="key-foot">
              <span>Expires ${esc(fmtDate(k.expiry_date))}</span>
              ${k.download_link ? `<button class="section-link" data-open-url="${esc(safeUrl(k.download_link))}" type="button">Download APK</button>` : ""}
            </div>
          </div>`;
      }).join("")}`;
  }

  function renderWallet() {
    const bal = state.me ? state.me.balance_paise : 0;
    const gw = state.bootstrap && state.bootstrap.payment_gateway === "razorpay" ? "Razorpay UPI QR" : "UPI QR";
    const presets = [100, 200, 500, 1000];
    return `
      <section class="wallet-card anim-item" style="--i:0">
        <div class="wallet-label">Wallet Balance</div>
        <div class="wallet-amount">${esc(fmtInr(bal))}</div>
        <div class="wallet-sub">Instant checkout · ${esc(gw)}</div>
      </section>

      <div class="card anim-item" style="--i:1">
        <h3 class="card-title">${uiCe("money", "💰", "tg-ce-sm")} Add Balance</h3>
        <div class="amount-grid">
          ${presets.map((amt) => `
            <button class="amount-pill ${Number(state.topupRupees) === amt ? "active" : ""}" data-topup-preset="${amt}" type="button">₹${amt}</button>
          `).join("")}
        </div>
        <div class="input-row" style="margin-bottom:10px;">
          <input id="topup-custom-input" class="field-input" type="number" inputmode="numeric" autocomplete="off" min="10" max="50000" step="1" placeholder="Amount in ₹ (10 – 50,000)" value="${esc(state.topupRupees)}" aria-label="Amount in rupees" />
        </div>
        <button class="btn btn-primary btn-block" data-action="create-topup-qr" type="button" ${!initData ? "disabled" : ""}>
          ${initData ? "Generate Payment QR" : "Open in Telegram to Top Up"}
        </button>
      </div>

      <div class="card anim-item" style="--i:2">
        <h3 class="card-title">${uiCe("promo", "🎟", "tg-ce-sm")} Promo Code</h3>
        <div class="input-row">
          <input id="promo-input" class="field-input" type="text" autocomplete="off" autocapitalize="characters" placeholder="Enter code" maxlength="64" style="text-transform:uppercase;" aria-label="Promo code" />
          <button class="btn btn-secondary" data-action="redeem-promo" type="button" ${!initData ? "disabled" : ""}>Apply</button>
        </div>
      </div>

      ${state.me && state.me.is_reseller ? `
        <div class="card anim-item" style="--i:3">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong style="display:inline-flex;align-items:center;gap:6px;">${uiCe("admin", "👑", "tg-ce-sm")} Reseller Discount</strong>
            <span class="badge badge-gold">${esc(state.me.reseller_discount)}% OFF</span>
          </div>
          <p class="muted" style="margin:6px 0 0;">Applied automatically to all plans.</p>
        </div>` : ""}`;
  }

  function renderProfile() {
    const me = state.me;
    const initials = me && me.first_name ? me.first_name.slice(0, 2).toUpperCase() : "HS";
    const avatarHtml = me && me.photo_url
      ? `<img src="${esc(safeUrl(me.photo_url))}" alt="Avatar" />`
      : esc(initials);
    return `
      ${me && me.can_admin ? (() => {
        const badgeCnt = Number(me.open_tickets_count || 0) + Number(me.pending_payments_count || 0);
        return `
          <div class="group-card anim-item" style="--i:0;margin-bottom:12px;">
            <button class="list-row" data-action="open-admin" type="button">
              <div class="row-icon icon-sm">${uiCe("admin", "👑", "tg-ce-md")}</div>
              <div class="row-main">
                <div class="row-title" style="display:flex;align-items:center;gap:6px;">
                  <span>Admin Console</span>
                  ${badgeCnt > 0 ? `<span class="badge badge-gold">${badgeCnt} pending</span>` : ""}
                </div>
                <div class="row-sub">Products, stock, API keys, tickets, payments, broadcast &amp; settings</div>
              </div>
              ${CHEVRON_SVG}
            </button>
          </div>`;
      })() : ""}

      <section class="profile-head anim-item" style="--i:0">
        <div class="avatar">${avatarHtml}</div>
        <div style="min-width:0;flex:1;">
          <div class="profile-name">${esc(me ? me.first_name : "Guest")}</div>
          <div class="profile-sub">${me ? `${me.username ? `@${esc(me.username)} · ` : ""}ID ${esc(me.user_id)}` : "Open inside Telegram for account details"}</div>
          ${me ? `<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;">
            <button class="badge badge-soft" data-copy="${esc(me.user_id)}" data-copy-msg="User ID copied" type="button" style="border:none;">Copy ID</button>
            ${me.is_reseller ? `<span class="badge badge-gold">Reseller ${esc(me.reseller_discount)}%</span>` : ""}
            ${me.is_admin ? `<span class="badge badge-in">Admin</span>` : ""}
          </div>` : ""}
        </div>
      </section>

      ${me ? `
        <div class="stats-row anim-item" style="--i:1">
          <div class="stat-cell"><span class="stat-val">${esc(fmtInr(me.total_spent_paise))}</span><span class="stat-lbl">Total Spent</span></div>
          <div class="stat-cell"><span class="stat-val">${Number(me.keys_count || 0)}</span><span class="stat-lbl">Keys Owned</span></div>
          <div class="stat-cell"><span class="stat-val">${Number(me.total_referrals || 0)}</span><span class="stat-lbl">Referrals</span></div>
          <div class="stat-cell"><span class="stat-val">${esc(fmtInr(me.referral_earnings_paise))}</span><span class="stat-lbl">Referral Earned</span></div>
        </div>
        ${me.referral_link ? `
          <div class="card anim-item" style="--i:2">
            <h3 class="card-title">${uiCe("gift", "🎁", "tg-ce-sm")} Referral Link</h3>
            <div class="key-code-box" style="margin-bottom:10px;">
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(me.referral_link)}</span>
            </div>
            <div class="row-actions">
              <button class="btn btn-secondary btn-sm" data-copy="${esc(me.referral_link)}" data-copy-msg="Link copied" type="button">Copy Link</button>
              <button class="btn btn-primary btn-sm" data-action="share-referral" type="button">Share</button>
            </div>
          </div>` : ""}` : ""}

      <div class="card anim-item" style="--i:3">
        <h3 class="card-title">${uiCe("trophy", "🏆", "tg-ce-sm")} Top Buyers</h3>
        ${state.leaderboard.length ? state.leaderboard.slice(0, 5).map((u) => `
          <div class="leader-row">
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="leader-rank">${u.rank}.</span>
              <span>${esc(u.first_name)}</span>
            </div>
            <span class="leader-amt">${esc(fmtInr(u.total_spent_paise))}</span>
          </div>`).join("") : `<p class="muted" style="margin:0;">No purchases yet.</p>`}
      </div>

      <div class="card anim-item" style="--i:4">
        <h3 class="card-title">${uiCe("chat", "💬", "tg-ce-sm")} Support Ticket</h3>
        <textarea id="ticket-msg" class="field-textarea" placeholder="Write your message or order ID…" maxlength="1500" aria-label="Support message"></textarea>
        <div class="row-actions" style="margin-top:9px;">
          <button class="btn btn-primary btn-sm" data-action="send-ticket" type="button" ${!initData ? "disabled" : ""}>Send Ticket</button>
          <button class="btn btn-secondary btn-sm" data-action="open-support" type="button">Message Support</button>
        </div>
      </div>

      <div class="group-card">
        <button class="list-row" data-action="open-faq" type="button" style="min-height:48px;">
          <div class="row-main"><div class="row-title" style="font-size:15px;">FAQ</div></div>
          ${CHEVRON_SVG}
        </button>
        <button class="list-row" data-action="open-tos" type="button" style="min-height:48px;">
          <div class="row-main"><div class="row-title" style="font-size:15px;">Terms of Service</div></div>
          ${CHEVRON_SVG}
        </button>
      </div>`;
  }

  function render() {
    updateHeader();
    const container = $("view-container");
    cleanupLottie(container);
    container.classList.remove("tab-enter");
    void container.offsetWidth; // trigger smooth CSS tab transition
    container.classList.add("tab-enter");

    if (state.tab === "home") container.innerHTML = renderHome();
    else if (state.tab === "store") container.innerHTML = renderStore();
    else if (state.tab === "keys") container.innerHTML = renderKeys();
    else if (state.tab === "wallet") container.innerHTML = renderWallet();
    else if (state.tab === "admin" && state.me && state.me.can_admin && window.HackStoreAdmin) {
      container.innerHTML = window.HackStoreAdmin.render();
    }
    else container.innerHTML = renderProfile();

    hydrateCustomEmojis(container);
    activateVideos(container);

    const homeSearch = $("home-search");
    if (homeSearch) {
      homeSearch.addEventListener("keydown", async (e) => {
        if (e.key === "Enter") {
          state.search = homeSearch.value;
          state.category = "all";
          await loadProducts();
          setActiveTab("store");
        }
      });
    }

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
              box.innerHTML = state.products.length ? state.products.map(productCardHtml).join("") : `
                <div class="empty-state">
                  <div class="empty-icon">${uiCe("search", "🔍", "tg-ce-xl")}</div>
                  <h3>No matching panels</h3>
                  <p>Try another keyword or category.</p>
                </div>`;
              hydrateCustomEmojis(box);
              activateVideos(box);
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

    const firstInStock = p.plans.find((pl) => pl.stock > 0 || pl.api_auto) || p.plans[0] || null;
    state.selectedPlanId = firstInStock ? firstInStock.id : null;

    let mediaBlock = "";
    if (p.media_url && p.media_type !== "link") {
      mediaBlock = renderMediaEl(p.media_url, p.media_type, "sheet-media", {
        controls: isVideoType(p.media_url, p.media_type),
        muted: false,
        loop: false,
        sheetMode: true,
        tgStartParam: `demo_${p.id}`,
        alt: p.name,
        eager: true,
        fallbackEmojiId: p.emoji_id,
        fallbackEmoji: p.emoji_fallback || "🎮",
      });
    } else if (p.emoji_id) {
      mediaBlock = `<div class="sheet-emoji-hero">${ceHtml(p.emoji_id, p.emoji_fallback || "🎮", "tg-ce-banner")}</div>`;
    }

    const actionLinks = [];
    if (p.demo_url) {
      if (p.demo_is_proxy || isVideoType(p.demo_url, p.demo_type)) {
        actionLinks.push(`<button class="btn btn-secondary btn-sm" data-open-demo="${p.id}" type="button">Watch Demo</button>`);
      } else {
        actionLinks.push(`<button class="btn btn-secondary btn-sm" data-open-url="${esc(safeUrl(p.demo_url))}" type="button">Watch Demo</button>`);
      }
    }
    if (p.download_link) {
      actionLinks.push(`<button class="btn btn-secondary btn-sm" data-open-url="${esc(safeUrl(p.download_link))}" type="button">Download APK</button>`);
    }

    const bodyHtml = `
      ${mediaBlock}
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;">
        <span class="badge badge-soft">${esc(p.type_label)}</span>
        <span class="badge ${(p.total_stock > 0 || p.has_api_auto) ? "badge-in" : "badge-out"}">${p.total_stock > 0 ? `${p.total_stock} in stock` : (p.has_api_auto ? "Auto Key Ready" : "Out of stock")}</span>
        ${state.me && state.me.is_reseller && state.me.reseller_discount > 0 ? `<span class="badge badge-gold">-${esc(state.me.reseller_discount)}% Reseller</span>` : ""}
      </div>
      ${actionLinks.length ? `<div class="row-actions" style="margin-bottom:10px;">${actionLinks.join("")}</div>` : ""}
      <div class="rich-desc">${p.description_html || "Instant key delivery after payment."}</div>
      <div class="section-label" style="margin:0 2px 8px;">Select Plan</div>
      <div class="plan-list" id="sheet-plan-list">
        ${p.plans.length ? p.plans.map((pl) => {
          const disc = discountedPaise(pl.price_paise);
          const hasDisc = disc < pl.price_paise;
          const out = pl.stock <= 0 && !pl.api_auto;
          const stockText = pl.stock > 0 ? `${pl.stock} available` : (pl.api_auto ? "Auto Key · Instant" : "Out of stock");
          const sel = pl.id === state.selectedPlanId;
          return `
            <div class="plan-item ${sel ? "selected" : ""} ${out ? "out" : ""}" data-select-plan="${pl.id}" data-out="${out ? "1" : "0"}" role="button" tabindex="${out ? "-1" : "0"}">
              <div class="plan-left">
                <span class="plan-radio" aria-hidden="true"></span>
                <div>
                  <div class="plan-dur">${esc(pl.duration)}</div>
                  <div class="plan-stock">${stockText}</div>
                </div>
              </div>
              <div class="plan-price-wrap">
                ${hasDisc ? `<span class="plan-strike">${esc(fmtInr(pl.price_paise))}</span>` : ""}
                <span class="plan-price">${esc(fmtInr(disc))}</span>
              </div>
            </div>`;
        }).join("") : `<div style="padding:14px;" class="muted">No plans added yet for this panel.</div>`}
      </div>`;

    openSheet({
      titleHtml: `${productCe(p, "tg-ce-md")}<span>${esc(p.name)}</span>`,
      bodyHtml,
      footerHtml: buildProductFooter(p),
    });
  }

  function buildProductFooter(p) {
    const plan = p.plans.find((pl) => pl.id === state.selectedPlanId);
    if (!plan || (plan.stock <= 0 && !plan.api_auto)) {
      return `<button class="btn btn-secondary btn-block" disabled type="button">Out of Stock</button>`;
    }
    const price = discountedPaise(plan.price_paise);
    if (!initData) {
      return `<button class="btn btn-primary btn-block" type="button" data-action="prompt-tg">Open in Telegram to Buy (${esc(fmtInr(price))})</button>`;
    }
    const bal = state.me ? state.me.balance_paise : 0;
    const canWallet = bal >= price;
    return `
      <div class="row-actions">
        <button class="btn btn-success" data-pay-wallet="${plan.id}" type="button" ${canWallet ? "" : "disabled"}>
          Wallet (${esc(fmtInr(bal))})
        </button>
        <button class="btn btn-primary" data-pay-qr="${plan.id}" type="button">
          Pay ${esc(fmtInr(price))}
        </button>
      </div>`;
  }

  function showDeliveredKeySheet(data) {
    haptic("success");
    const dlBtn = data.download_link
      ? `<button class="btn btn-secondary btn-block" data-open-url="${esc(safeUrl(data.download_link))}" type="button">Download APK</button>`
      : "";
    openSheet({
      titleHtml: `${uiCe("success", "✅", "tg-ce-md")}<span>Key Delivered</span>`,
      bodyHtml: `
        <div style="text-align:center;margin-bottom:14px;">
          ${CHECK_SVG}
          <div style="font-size:17px;font-weight:700;">${esc(data.product || "Panel")}</div>
          <div class="muted">${esc(data.duration || "")} · Expires ${esc(fmtDate(data.expiry))}</div>
        </div>
        <div class="key-code-box" style="padding:13px;justify-content:center;text-align:center;">
          <span>${esc(data.key)}</span>
        </div>
        <p class="muted" style="text-align:center;margin:10px 0 0;">Saved permanently in your Keys tab.</p>`,
      footerHtml: `
        <button class="btn btn-success btn-block" data-copy="${esc(data.key)}" data-copy-msg="Key copied" type="button">Copy Key</button>
        ${dlBtn}
        <button class="btn btn-secondary btn-block" data-action="view-my-keys" type="button">View Keys</button>`,
    });
  }

  function showQrSheet(order) {
    state.activeOrder = order;
    stopQrTimer();
    const upi = safeUrl(order.upi_uri);
    const isFund = String(order.order_type || "").toUpperCase() === "FUND";
    const purposeText = isFund ? "Wallet Balance Top-Up" : "License Key Purchase";
    const forText = order.label || (isFund ? "Wallet Top-Up" : "Store Panel Key");
    const deliveryText = isFund ? "Added instantly to wallet" : "Key delivered instantly";
    openSheet({
      title: "Scan & Pay QR",
      bodyHtml: `
        <div class="qr-wrap">
          <div class="qr-frame" style="margin:4px 0 12px;">
            <img src="data:image/png;base64,${esc(order.qr_image_b64)}" alt="UPI QR Code" style="width:240px;height:240px;" />
          </div>
          <div class="qr-timer" style="margin-bottom:10px;">
            <strong class="num" style="color:var(--text);">${esc(fmtInr(order.amount_paise))}</strong>
            <span>·</span>
            <span id="qr-countdown">15:00</span>
          </div>
          <div class="qr-detail-card">
            <div class="qr-detail-row"><span>For</span><strong>${esc(forText)}</strong></div>
            <div class="qr-detail-row"><span>Purpose</span><span>${esc(purposeText)}</span></div>
            <div class="qr-detail-row"><span>Delivery</span><span>${esc(deliveryText)}</span></div>
            <div class="qr-detail-row"><span>Order ID</span><code>${esc(order.order_id)}</code></div>
          </div>
          <p class="muted" style="margin:10px 0 0;font-size:12.5px;line-height:1.45;">
            Scan with any UPI app (GPay, PhonePe, Paytm, FamPay), pay exact amount <strong>${esc(fmtInr(order.amount_paise))}</strong>, then tap <strong>I've Paid · Verify</strong>.
          </p>
          <div id="qr-status-msg" class="muted" style="margin-top:6px;"></div>
        </div>`,
      footerHtml: `
        <button class="btn btn-primary btn-block" id="verify-qr-btn" data-verify-order="${esc(order.order_id)}" type="button">I've Paid · Verify</button>
        <div class="row-actions">
          ${upi ? `<button class="btn btn-secondary btn-sm" data-open-url="${esc(upi)}" type="button">Open UPI App</button>` : ""}
          <button class="btn btn-secondary btn-sm" data-copy="${esc(order.order_id)}" data-copy-msg="Order ID copied" type="button">Copy ID</button>
        </div>`,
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
    btn.innerHTML = `<span class="spin"></span> Processing…`;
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
        toast(`Added ${fmtInr(res.amount_paise)} to wallet`, "success");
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

  function openDemoSheet(productId) {
    const pool = state.products.concat(state.allProducts);
    const p = pool.find((item) => item.id === Number(productId));
    if (!p || !p.demo_url) return toast("Demo not uploaded yet.");
    const demoUrl = safeUrl(p.demo_url);
    openSheet({
      titleHtml: `${productCe(p, "tg-ce-md")}<span>${esc(p.name)} — Demo</span>`,
      bodyHtml: renderMediaEl(demoUrl, p.demo_type || "video", "sheet-media", {
        controls: true,
        muted: false,
        loop: false,
        sheetMode: true,
        tgStartParam: `demo_${p.id}`,
        alt: `${p.name} demo`,
        eager: true,
      }),
      footerHtml: `<button class="btn btn-primary btn-block" data-open-product="${p.id}" type="button">Back to Panel</button>`,
    });
  }

  function openSetupSheet() {
    const b = state.bootstrap || {};
    const setupUrl = safeUrl(b.setup_video_url);
    const guideLink = safeUrl(b.how_to_video);
    const inlineMedia = setupUrl && b.setup_video_type !== "link"
      ? renderMediaEl(setupUrl, b.setup_video_type || "video", "sheet-media", {
          controls: true,
          muted: false,
          loop: false,
          sheetMode: true,
          tgStartParam: "setup",
          alt: "Setup Guide Video",
          eager: true,
        })
      : (guideLink && isVideoType(guideLink)
          ? renderMediaEl(guideLink, "video", "sheet-media", { controls: true, muted: false, loop: false, sheetMode: true })
          : "");
    openSheet({
      titleHtml: `${uiCe("rocket", "🚀", "tg-ce-md")}<span>Setup Guide</span>`,
      bodyHtml: `
        ${inlineMedia}
        <p class="muted" style="margin-top:0;">${esc(b.setup_video_caption || b.how_to_text || "Follow the quick setup guide to activate your key.")}</p>
        <div class="row-actions" style="flex-direction:column;">
          ${guideLink ? `<button class="btn btn-primary btn-block" data-open-url="${esc(guideLink)}" type="button">Open Tutorial / Channel</button>` : ""}
          ${safeUrl(b.global_channel_link) ? `<button class="btn btn-secondary btn-block" data-open-url="${esc(safeUrl(b.global_channel_link))}" type="button">Open Download Channel</button>` : ""}
        </div>
        ${!inlineMedia && !guideLink ? `<div class="empty-state"><p>Setup video is not configured yet.</p></div>` : ""}`,
    });
  }

  function renderStockListHtml(catFilter = "all") {
    const s = state.stock || { items: [] };
    const filtered = (s.items || []).filter((item) => {
      if (catFilter === "all") return true;
      return item.type === catFilter || item.type === "both";
    });
    if (!filtered.length) {
      return `<div class="empty-state" style="padding:20px 12px;"><p>No panels in this category.</p></div>`;
    }
    return filtered.map((item) => {
      const prod = state.allProducts.find((p) => p.id === item.id) || state.products.find((p) => p.id === item.id);
      const iconHtml = (item.emoji_id || item.emoji_fallback)
        ? ceHtml(item.emoji_id, item.emoji_fallback || "🎮", "tg-ce-md")
        : (prod ? productCe(prod, "tg-ce-md") : uiCe("game", "🎮", "tg-ce-md"));
      const hasAuto = Boolean(item.has_api_auto || (item.plans || []).some((pl) => pl.api_auto));
      const badgeCls = item.total_stock > 0 ? "badge-in" : (hasAuto ? "badge-soft" : "badge-out");
      const badgeTxt = item.total_stock > 0 ? `${item.total_stock} ready` : (hasAuto ? "Auto Key" : "Out");
      return `
        <button class="stock-panel-card" data-open-product="${item.id}" type="button">
          <div class="stock-panel-head">
            <div class="stock-panel-title">
              <div class="row-icon icon-sm">${iconHtml}</div>
              <div style="min-width:0;">
                <div class="stock-panel-name">${esc(item.name)}</div>
                <div class="muted" style="font-size:12px;">${esc(item.type_label || "All Devices")}</div>
              </div>
            </div>
            <span class="badge ${badgeCls}">${badgeTxt}</span>
          </div>
          <div class="stock-plan-grid">
            ${(item.plans && item.plans.length) ? item.plans.map((pl) => {
              const pBadgeCls = pl.stock > 0 ? "st-ready" : (pl.api_auto ? "st-auto" : "st-out");
              const pStatus = pl.stock > 0 ? `${pl.stock}` : (pl.api_auto ? "Auto" : "Out");
              return `
                <div class="stock-plan-chip ${pBadgeCls}">
                  <span>${esc(pl.duration)} · ${esc(fmtInr(pl.price_paise || 0))}</span>
                  <strong>${pStatus}</strong>
                </div>`;
            }).join("") : `<span class="muted" style="font-size:12px;">No plans added</span>`}
          </div>
        </button>`;
    }).join("");
  }

  function openStockSheet(initialCat = "all") {
    const s = state.stock;
    if (!s || !s.items) return toast("Stock is loading…");
    const autoCount = Number(s.auto_api_plans || (s.items || []).reduce((acc, it) => acc + (it.plans || []).filter((pl) => pl.api_auto).length, 0));
    const cats = [
      ["all", "All"],
      ["root", "Root"],
      ["nonroot", "Non-Root"],
      ["ios", "iOS"],
      ["pc", "PC"],
    ];
    openSheet({
      titleHtml: `${uiCe("stock", "📦", "tg-ce-md")}<span>Live Stock</span>`,
      bodyHtml: `
        <div class="stock-kpi-row">
          <div class="stock-kpi"><strong>${Number(s.total_products || s.items.length || 0)}</strong><span>Panels</span></div>
          <div class="stock-kpi"><strong style="color:var(--success);">${Number(s.total_keys || 0)}</strong><span>Ready</span></div>
          <div class="stock-kpi"><strong style="color:var(--primary);">${autoCount}</strong><span>Auto API</span></div>
        </div>
        <div class="chips-row" style="margin-bottom:10px;" id="stock-sheet-cats">
          ${cats.map(([k, lbl]) => `
            <button class="chip-btn ${initialCat === k ? "active" : ""}" data-stock-cat="${k}" type="button">${lbl}</button>
          `).join("")}
        </div>
        <div id="stock-sheet-list" class="stock-list-wrap">${renderStockListHtml(initialCat)}</div>`,
    });
  }

  function openDownloadsSheet() {
    const b = state.bootstrap || {};
    const prodsWithApk = (state.allProducts.length ? state.allProducts : state.products).filter((p) => p.download_link);
    openSheet({
      titleHtml: `${uiCe("disk", "📀", "tg-ce-md")}<span>Downloads &amp; APKs</span>`,
      bodyHtml: `
        ${b.global_channel_link ? `<button class="btn btn-primary btn-block" style="margin-bottom:12px;" data-open-url="${esc(safeUrl(b.global_channel_link))}" type="button">Open Download Channel</button>` : ""}
        ${prodsWithApk.length ? `<div class="group-card">${prodsWithApk.map((p) => `
          <button class="list-row" data-open-url="${esc(safeUrl(p.download_link))}" type="button">
            <div class="row-icon icon-sm">${productCe(p, "tg-ce-md")}</div>
            <div class="row-main">
              <div class="row-title" style="font-size:15px;">${esc(p.name)}</div>
              <div class="row-sub">${esc(p.type_label)}</div>
            </div>
            <span class="badge badge-soft">APK</span>
          </button>`).join("")}</div>` : `<p class="muted">Individual APK links appear once added by admin.</p>`}`,
    });
  }

  document.addEventListener("click", async (e) => {
    const spoiler = e.target.closest("[data-toggle-spoiler]");
    if (spoiler) {
      spoiler.classList.toggle("revealed");
      return;
    }

    const target = e.target.closest("button, article, div[data-select-plan], div[data-action], div[data-open-product]");
    if (!target) {
      if (e.target.id === "sheet-backdrop") closeSheet();
      return;
    }

    if (target.id === "sheet-close-btn") return closeSheet();

    if (target.dataset.tab) {
      haptic("light");
      const nextTab = target.dataset.tab;
      setActiveTab(nextTab);
      if (nextTab === "admin" && window.HackStoreAdmin) {
        window.HackStoreAdmin.open("overview");
      }
      return;
    }
    if (target.dataset.openProduct) return openProductSheet(target.dataset.openProduct);
    if (target.dataset.openDemo) return openDemoSheet(target.dataset.openDemo);
    if (target.dataset.openUrl) return openExternal(target.dataset.openUrl);
    if (target.dataset.copy) return copyText(target.dataset.copy, target.dataset.copyMsg || "Copied", target);

    if (target.dataset.catJump) {
      haptic("light");
      state.category = target.dataset.catJump;
      // Instant 0ms local filter so tapping feels immediate!
      if (state.allProducts.length) {
        const c = state.category;
        state.products = c === "all"
          ? state.allProducts.slice()
          : state.allProducts.filter((p) => p.type === c || p.type === "both");
      }
      setActiveTab("store");
      if (!state.allProducts.length) loadProducts().then(() => { if (state.tab === "store") render(); }).catch(() => {});
      return;
    }
    if (target.dataset.stockCat) {
      haptic("light");
      const ck = target.dataset.stockCat;
      document.querySelectorAll("#stock-sheet-cats .chip-btn").forEach((el) => {
        el.classList.toggle("active", el.dataset.stockCat === ck);
      });
      const box = $("stock-sheet-list");
      if (box) {
        cleanupLottie(box);
        box.innerHTML = renderStockListHtml(ck);
        hydrateCustomEmojis(box);
      }
      return;
    }
    if (target.dataset.catFilter) {
      haptic("light");
      state.category = target.dataset.catFilter;
      // Instant 0ms local filter first, then sync fresh data silently
      if (state.allProducts.length) {
        const c = state.category;
        const q = state.search.trim().toLowerCase();
        state.products = state.allProducts.filter((p) => {
          const catOk = c === "all" || p.type === c || p.type === "both";
          const qOk = !q || p.name.toLowerCase().includes(q) || (p.description_text || "").toLowerCase().includes(q);
          return catOk && qOk;
        });
      }
      render();
      if (!state.allProducts.length) loadProducts().then(() => { if (state.tab === "store") render(); }).catch(() => {});
      return;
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
    if (action === "open-admin" && state.me && state.me.can_admin && window.HackStoreAdmin) {
      setActiveTab("admin");
      return window.HackStoreAdmin.open("overview");
    }
    if (action === "view-my-keys") { closeSheet(); return setActiveTab("keys"); }
    if (action === "clear-filters") { state.category = "all"; state.search = ""; await loadProducts(); return render(); }
    if (action === "refresh-keys") { await loadKeys(); return render(); }
    if (action === "open-setup") return openSetupSheet();
    if (action === "open-stock") return openStockSheet();
    if (action === "open-downloads") return openDownloadsSheet();
    if (action === "prompt-tg") {
      const directUrl = safeUrl(
        (state.bootstrap && state.bootstrap.mini_app_url)
        || (state.bootstrap && state.bootstrap.bot_username ? `https://t.me/${state.bootstrap.bot_username}/app` : "https://t.me/IRFAN_PANEL_STORE_BOT/app")
      );
      if (directUrl) return openExternal(directUrl);
      return toast("Open this store inside Telegram to purchase.", "info");
    }
    if (action === "open-support") {
      const sup = state.bootstrap && state.bootstrap.support_url;
      if (sup) return openExternal(sup);
      return toast("Support: " + ((state.bootstrap && state.bootstrap.support_user) || "Not set"));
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
      state.stock = buildStockFromProducts(state.allProducts);
    }
  }
  async function loadStock() {
    if (state.allProducts.length) {
      state.stock = buildStockFromProducts(state.allProducts);
      return;
    }
    state.stock = await api("/api/stock");
  }
  async function loadLeaderboard() {
    const data = await api("/api/leaderboard");
    state.leaderboard = data.items || [];
  }
  async function loadMe() {
    if (!initData) return;
    try {
      state.me = await api("/api/me");
      syncAdminNav();
    } catch (err) {
      if (err.code === "BANNED") toast(err.message, "error");
    }
  }
  function syncAdminNav() {
    const canAdm = Boolean(state.me && state.me.can_admin);
    const btn = $("nav-admin-btn");
    const nav = document.querySelector(".bottom-nav");
    const dot = $("nav-admin-dot");
    if (btn) btn.classList.toggle("hidden", !canAdm);
    if (nav) nav.style.gridTemplateColumns = canAdm ? "repeat(6, 1fr)" : "repeat(5, 1fr)";
    const pending = Number((state.me && state.me.open_tickets_count) || 0) + Number((state.me && state.me.pending_payments_count) || 0);
    if (dot) dot.classList.toggle("hidden", !(canAdm && pending > 0));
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
    const tabMatch = sp.match(/^tab_(home|store|keys|wallet|profile|admin)$/i);
    if (tabMatch) {
      const t = tabMatch[1].toLowerCase();
      setActiveTab(t);
      if (t === "admin" && state.me && state.me.can_admin && window.HackStoreAdmin) {
        window.HackStoreAdmin.open("overview");
      }
      return;
    }
    const prodMatch = sp.match(/^prod_(\d{1,12})$/i);
    if (prodMatch) openProductSheet(Number(prodMatch[1]));
  }

  async function boot() {
    syncOfflineBanner();
    ensureLottieLoaded();
    // Instant first paint from local cache (zero blank spinner on reopen!)
    let paintedFromCache = false;
    let cacheAgeMs = Infinity;
    try {
      const cachedBs = JSON.parse(localStorage.getItem("hs_bs_v1") || "null");
      const cachedProds = JSON.parse(localStorage.getItem("hs_prods_v1") || "null");
      const cachedAt = Number(localStorage.getItem("hs_cache_ts_v1") || "0");
      if (cachedAt > 0) cacheAgeMs = Date.now() - cachedAt;
      if (cachedBs && cachedProds && Array.isArray(cachedProds)) {
        state.bootstrap = cachedBs;
        state.customEmojis = cachedBs.custom_emojis || {};
        state.allProducts = cachedProds;
        state.products = cachedProds.slice();
        state.stock = buildStockFromProducts(state.allProducts);
        render();
        paintedFromCache = true;
      }
    } catch (_) {}

    try {
      // Phase 1: if cache is fresh (<45s), only refresh user /api/me to save Render bandwidth!
      if (paintedFromCache && cacheAgeMs < 45000) {
        await loadMe();
      } else {
        await Promise.all([
          loadBootstrap(),
          loadProducts(),
          loadMe(),
        ]);
        try {
          if (state.bootstrap) localStorage.setItem("hs_bs_v1", JSON.stringify(state.bootstrap));
          if (state.allProducts.length) localStorage.setItem("hs_prods_v1", JSON.stringify(state.allProducts));
          localStorage.setItem("hs_cache_ts_v1", String(Date.now()));
        } catch (_) {}
      }
      render();
      handleStartParam();

      // Phase 2: secondary data in background (zero blind 48-emoji preload & zero duplicate /api/stock call!)
      state.stock = buildStockFromProducts(state.allProducts);
      Promise.allSettled([
        loadLeaderboard(),
        loadKeys(),
      ]).then(() => {
        if (state.tab === "keys" || state.tab === "profile") render();
      });
    } catch (err) {
      if (paintedFromCache) {
        toast(err.message || "Showing cached store data.", "error");
        return;
      }
      $("view-container").innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">⚠️</div>
          <h3>Could not load store</h3>
          <p>${esc(err.message || "Please try again shortly.")}</p>
          <button class="btn btn-primary btn-sm" onclick="location.reload()" type="button">Retry</button>
        </div>`;
    }
  }

  if (window.HackStoreAdmin) {
    window.HackStoreAdmin.init({
      api, esc, fmtInr, fmtDate, toast, haptic, confirmAction, openSheet, closeSheet, copyText,
      getMe: () => state.me,
      refreshStore: async () => {
        try {
          await Promise.all([loadBootstrap(), loadProducts(), loadStock()]);
          updateHeader();
        } catch (_) {}
      },
      onBadgeUpdate: (info) => {
        if (!state.me) return;
        state.me.open_tickets_count = Number(info.open_tickets_count || 0);
        state.me.pending_payments_count = Number(info.pending_payments_count || 0);
        if (typeof info.maintenance_mode === "boolean") {
          if (state.bootstrap) state.bootstrap.maintenance_mode = info.maintenance_mode;
          updateHeader();
        }
        syncAdminNav();
      },
    });
  }

  boot();
})();
