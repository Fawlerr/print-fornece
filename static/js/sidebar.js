/* Menu lateral (sidebar) recolhível.
 *
 * Computador (>= 1024 px): três estados, lembrados no navegador (localStorage "pf.sidebar"):
 *   - "open"      ícone + texto (padrão)
 *   - "collapsed" só ícones; nome do item em dica (tooltip) e no aria-label
 *   - "hidden"    some por completo; o conteúdo ocupa a largura toda
 * Tablet (769–1023 px): começa só com ícones; o botão abre o menu inteiro por cima do conteúdo.
 * Celular (<= 768 px): gaveta por cima do conteúdo, com fundo escurecido, Esc, arrastar para a esquerda,
 *   foco preso dentro da gaveta e rolagem do fundo travada.
 *
 * O estado é aplicado antes da primeira pintura por um script curto no <head> de base.html
 * (classes "sidebar-collapsed" / "sidebar-hidden" no <html>), para a página não "pular".
 */
(() => {
  "use strict";

  const KEY = "pf.sidebar";
  const STATES = ["open", "collapsed", "hidden"];
  const root = document.documentElement;
  const sidebar = document.getElementById("sidebar");
  if (!sidebar) return;
  const overlay = document.querySelector(".menu-overlay");
  const toggles = document.querySelectorAll("[data-sidebar-toggle], [data-menu-open]");
  const collapseBtn = sidebar.querySelector("[data-sidebar-collapse]");
  const hideBtn = sidebar.querySelector("[data-sidebar-hide]");

  const mqMobile = window.matchMedia("(max-width: 768px)");
  const mqTablet = window.matchMedia("(min-width: 769px) and (max-width: 1023px)");
  const mode = () => (mqMobile.matches ? "mobile" : mqTablet.matches ? "tablet" : "desktop");

  const storage = {
    get() {
      try { const v = window.localStorage.getItem(KEY); return STATES.includes(v) ? v : "open"; } catch (e) { return "open"; }
    },
    set(v) {
      try { window.localStorage.setItem(KEY, v); } catch (e) { /* navegador sem localStorage: só não lembra */ }
    },
  };

  // ---------- Rótulos (tooltip e leitores de tela no modo só ícones) ----------
  const items = sidebar.querySelectorAll("nav a, nav button");
  items.forEach((el) => {
    const label = el.querySelector("span:not([class])") || el.querySelector("span");
    const text = label ? label.textContent.trim() : "";
    if (text) el.dataset.sidebarLabel = text;
  });

  const tip = document.createElement("div");
  tip.className = "sidebar-tooltip";
  tip.setAttribute("role", "tooltip");
  tip.hidden = true;
  document.body.appendChild(tip);

  const iconsOnly = () => {
    const m = mode();
    return (m === "desktop" && root.classList.contains("sidebar-collapsed")) ||
      (m === "tablet" && !root.classList.contains("sidebar-flyout"));
  };

  const showTip = (el) => {
    if (!iconsOnly() || !el.dataset.sidebarLabel) return;
    const r = el.getBoundingClientRect();
    tip.textContent = el.dataset.sidebarLabel;
    tip.hidden = false;
    tip.style.top = `${Math.round(r.top + r.height / 2)}px`;
    tip.style.left = `${Math.round(r.right + 10)}px`;
  };
  const hideTip = () => { tip.hidden = true; };
  items.forEach((el) => {
    el.addEventListener("mouseenter", () => showTip(el));
    el.addEventListener("mouseleave", hideTip);
    el.addEventListener("focus", () => showTip(el));
    el.addEventListener("blur", hideTip);
  });
  sidebar.addEventListener("scroll", hideTip, { passive: true });

  const syncLabels = () => {
    const only = iconsOnly();
    items.forEach((el) => {
      if (!el.dataset.sidebarLabel) return;
      if (only) el.setAttribute("aria-label", el.dataset.sidebarLabel);
      else el.removeAttribute("aria-label");
    });
    if (!only) hideTip();
  };

  // ---------- Estados ----------
  const setIcon = (btn, icon, label) => {
    if (!btn) return;
    const i = btn.querySelector("i");
    if (i) i.className = `fa-solid ${icon}`;
    btn.setAttribute("aria-label", label);
    btn.title = label;
  };

  const syncButtons = () => {
    const m = mode();
    const collapsed = root.classList.contains("sidebar-collapsed");
    const hidden = root.classList.contains("sidebar-hidden");
    let expanded;
    if (m === "mobile") expanded = sidebar.classList.contains("open");
    else if (m === "tablet") expanded = root.classList.contains("sidebar-flyout");
    else expanded = !hidden;
    toggles.forEach((btn) => {
      btn.setAttribute("aria-controls", "sidebar");
      btn.setAttribute("aria-expanded", String(expanded));
      const label = m === "desktop" ? (hidden ? "Mostrar menu" : "Esconder menu") : (expanded ? "Fechar menu" : "Abrir menu");
      btn.setAttribute("aria-label", label);
      btn.title = m === "desktop" ? `${label} (Ctrl + B recolhe)` : label;
    });
    setIcon(collapseBtn, collapsed ? "fa-angles-right" : "fa-angles-left", collapsed ? "Expandir menu (Ctrl + B)" : "Recolher menu (Ctrl + B)");
    if (collapseBtn) collapseBtn.setAttribute("aria-expanded", String(!collapsed));
    syncLabels();
  };

  const applyDesktop = (state, remember = true) => {
    root.classList.toggle("sidebar-collapsed", state === "collapsed");
    root.classList.toggle("sidebar-hidden", state === "hidden");
    if (remember) storage.set(state);
    syncButtons();
  };

  const currentDesktop = () =>
    root.classList.contains("sidebar-hidden") ? "hidden" : root.classList.contains("sidebar-collapsed") ? "collapsed" : "open";

  // Último estado visível, para o "Mostrar menu" voltar a ele.
  let lastVisible = storage.get() === "collapsed" ? "collapsed" : "open";

  // ---------- Gaveta (celular) e menu por cima (tablet) ----------
  let lastFocus = null;
  const focusables = () => [...sidebar.querySelectorAll("a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex='-1'])")]
    .filter((el) => el.offsetParent !== null);

  const openDrawer = () => {
    lastFocus = document.activeElement;
    sidebar.classList.add("open");
    if (overlay) overlay.classList.add("open");
    root.classList.add("sidebar-drawer-open");
    syncButtons();
    const first = focusables()[0];
    if (first) first.focus({ preventScroll: true });
  };

  const openFlyout = () => {
    lastFocus = document.activeElement;
    root.classList.add("sidebar-flyout");
    if (overlay) overlay.classList.add("open");
    syncButtons();
  };

  const closeOverlays = () => {
    const wasOpen = sidebar.classList.contains("open") || root.classList.contains("sidebar-flyout");
    sidebar.classList.remove("open");
    root.classList.remove("sidebar-drawer-open", "sidebar-flyout");
    if (overlay) overlay.classList.remove("open");
    syncButtons();
    if (wasOpen) {
      const back = lastFocus && lastFocus !== document.body && document.contains(lastFocus) && !sidebar.contains(lastFocus)
        ? lastFocus : document.querySelector("[data-sidebar-toggle]");
      if (back) back.focus({ preventScroll: true });
    }
    lastFocus = null;
  };

  const onToggle = () => {
    const m = mode();
    if (m === "mobile") {
      if (sidebar.classList.contains("open")) closeOverlays(); else openDrawer();
    } else if (m === "tablet") {
      if (root.classList.contains("sidebar-flyout")) closeOverlays(); else openFlyout();
    } else if (root.classList.contains("sidebar-hidden")) {
      applyDesktop(lastVisible);
    } else {
      lastVisible = currentDesktop();
      applyDesktop("hidden");
    }
  };

  const toggleCollapsed = () => {
    if (mode() !== "desktop") { onToggle(); return; }
    const next = currentDesktop() === "open" ? "collapsed" : "open";
    lastVisible = next;
    applyDesktop(next);
  };

  toggles.forEach((btn) => btn.addEventListener("click", onToggle));
  if (collapseBtn) collapseBtn.addEventListener("click", toggleCollapsed);
  if (hideBtn) hideBtn.addEventListener("click", () => { lastVisible = currentDesktop() === "hidden" ? lastVisible : currentDesktop(); applyDesktop("hidden"); });
  document.querySelectorAll("[data-menu-close]").forEach((el) => el.addEventListener("click", closeOverlays));
  sidebar.querySelectorAll("nav a").forEach((a) => a.addEventListener("click", () => { if (mode() !== "desktop") closeOverlays(); }));

  // ---------- Teclado ----------
  const isTyping = (el) => el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && (sidebar.classList.contains("open") || root.classList.contains("sidebar-flyout"))) {
      closeOverlays();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && (event.key === "b" || event.key === "B")) {
      if (isTyping(event.target)) return;
      event.preventDefault();
      if (mode() === "desktop" && root.classList.contains("sidebar-hidden")) applyDesktop(lastVisible);
      else toggleCollapsed();
      return;
    }
    // Foco preso dentro da gaveta enquanto ela está aberta.
    if (event.key === "Tab" && (sidebar.classList.contains("open") || root.classList.contains("sidebar-flyout"))) {
      const list = focusables();
      if (!list.length) return;
      const first = list[0];
      const last = list[list.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      else if (!sidebar.contains(document.activeElement)) { event.preventDefault(); first.focus(); }
    }
  });

  // ---------- Arrastar para a esquerda fecha a gaveta ----------
  let startX = null;
  let startY = null;
  let dx = 0;
  sidebar.addEventListener("touchstart", (e) => {
    if (!sidebar.classList.contains("open") || e.touches.length !== 1) return;
    startX = e.touches[0].clientX;
    startY = e.touches[0].clientY;
    dx = 0;
  }, { passive: true });
  sidebar.addEventListener("touchmove", (e) => {
    if (startX === null) return;
    const mx = e.touches[0].clientX - startX;
    const my = e.touches[0].clientY - startY;
    if (Math.abs(my) > Math.abs(mx) && dx === 0) { startX = null; return; } // rolagem vertical
    dx = Math.min(0, mx);
    sidebar.style.transition = "none";
    sidebar.style.transform = `translateX(${dx}px)`;
  }, { passive: true });
  sidebar.addEventListener("touchend", () => {
    if (startX === null) return;
    sidebar.style.transition = "";
    sidebar.style.transform = "";
    if (dx < -60) closeOverlays();
    startX = null;
    dx = 0;
  });

  // ---------- Mudança de tamanho da tela ----------
  const onModeChange = () => {
    closeOverlays();
    syncButtons();
  };
  mqMobile.addEventListener("change", onModeChange);
  mqTablet.addEventListener("change", onModeChange);

  syncButtons();
  // Liga as animações só depois da primeira pintura (o estado inicial não anima).
  window.setTimeout(() => root.classList.remove("sidebar-preload"), 60);
})();

/* Menu "⋯" do topo (celular) e topo mais baixo depois de rolar. */
(() => {
  "use strict";
  const more = document.querySelector(".topbar-more");
  const btn = more && more.querySelector("[data-topbar-more]");
  if (more && btn) {
    const panel = more.querySelector(".topbar-more-panel");
    const close = () => { more.classList.remove("is-open"); btn.setAttribute("aria-expanded", "false"); };
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = more.classList.toggle("is-open");
      btn.setAttribute("aria-expanded", String(open));
      if (open) { const first = panel && panel.querySelector("button:not([style*='display: none'])"); if (first) first.focus({ preventScroll: true }); }
    });
    if (panel) panel.addEventListener("click", (e) => { if (e.target.closest("button")) close(); });
    document.addEventListener("click", (e) => { if (!more.contains(e.target)) close(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && more.classList.contains("is-open")) { close(); btn.focus(); } });
  }
  const root = document.documentElement;
  let ticking = false;
  const onScroll = () => {
    if (ticking) return;
    ticking = true;
    window.setTimeout(() => {
      const y = window.scrollY;
      if (y > 48) root.classList.add("is-scrolled");
      else if (y < 8) root.classList.remove("is-scrolled");
      ticking = false;
    }, 50);
  };
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();
})();
