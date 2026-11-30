/*
 * Ações rápidas nos cards do Kanban.
 * - B3: "Cancelar" em Novo / Aguardando pagamento: abre o modal só com o motivo.
 * - B2: "Avisar pronto" em Em Produção: move para Pronto e avisa o cliente no WhatsApp.
 * - B1: "Emitir NFS-e" / "Tentar de novo": confirma (valor, cliente, CPF mascarado, falta pagar) e emite.
 * Usa delegação de eventos, então funciona também nos cards trocados pelo polling (A6).
 * Quem decide as regras é sempre o servidor; aqui só mostramos o resultado.
 */
(() => {
  "use strict";

  const csrfToken = () => {
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : (document.querySelector("input[name='csrfmiddlewaretoken']")?.value || "");
  };

  const postForm = async (url, formData) => {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest", "X-CSRFToken": csrfToken() },
      body: formData,
    });
    let data = {};
    if ((response.headers.get("content-type") || "").includes("application/json")) data = await response.json();
    return { ok: response.ok && data.ok !== false, status: response.status, data };
  };

  const refreshBoard = () => {
    document.dispatchEvent(new CustomEvent("pf:kanban-refreshed"));
    if (window.PFKanbanLive && typeof window.PFKanbanLive.poll === "function") window.PFKanbanLive.poll();
  };

  const announce = (message) => {
    let status = document.querySelector("[data-kanban-actions-status]");
    if (!status) {
      status = document.createElement("div");
      status.className = "sr-only";
      status.dataset.kanbanActionsStatus = "";
      status.setAttribute("aria-live", "polite");
      document.body.append(status);
    }
    status.textContent = message;
  };

  // ---------- B3: cancelar pelo card ----------
  const dialog = document.getElementById("kanban-cancel-dialog");
  if (dialog) {
    const form = dialog.querySelector("[data-cancel-form]");
    const reason = dialog.querySelector("[data-cancel-reason]");
    const numberSlot = dialog.querySelector("[data-cancel-order-number]");
    const errorBox = dialog.querySelector("[data-cancel-error]");
    const submit = form.querySelector("[type=submit]");
    let currentCard = null;

    const showError = (message, detailUrl) => {
      errorBox.textContent = message;
      if (detailUrl) {
        const link = document.createElement("a");
        link.href = detailUrl + "#cancelar";
        link.textContent = " Abrir o pedido";
        errorBox.append(link);
      }
      errorBox.hidden = false;
    };

    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-kanban-cancel]");
      if (!button) return;
      event.preventDefault();
      event.stopPropagation();
      currentCard = button.closest(".order-card");
      form.action = button.dataset.kanbanCancel;
      numberSlot.textContent = button.dataset.orderNumber || "";
      reason.value = "";
      errorBox.hidden = true;
      submit.disabled = false;
      submit.textContent = "Confirmar cancelamento";
      if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
      reason.focus();
    });

    dialog.querySelectorAll("[data-close-cancel-dialog]").forEach((btn) => btn.addEventListener("click", () => dialog.close()));
    reason.addEventListener("input", () => reason.setCustomValidity(""));

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (reason.value.trim().length < 5) {
        reason.setCustomValidity("Informe o motivo (pelo menos 5 caracteres).");
        reason.reportValidity();
        return;
      }
      submit.disabled = true;
      submit.textContent = "Cancelando…";
      errorBox.hidden = true;
      try {
        const { ok, data } = await postForm(form.action, new FormData(form));
        if (!ok) {
          showError(data.message || "Não foi possível cancelar o pedido.", data.detail_url);
          submit.disabled = false;
          submit.textContent = "Confirmar cancelamento";
          return;
        }
        dialog.close();
        if (currentCard) currentCard.remove();
        announce(data.message || "Pedido cancelado.");
        (data.warnings || []).forEach((warning) => window.alert(warning));
        refreshBoard();
      } catch (_e) {
        showError("Sem conexão. Tente de novo.");
        submit.disabled = false;
        submit.textContent = "Confirmar cancelamento";
      }
    });
  }

  // ---------- Aviso flutuante (fica fora do card, que pode ser trocado pelo polling) ----------
  const toast = ({ message, link, linkLabel, onConfirm, confirmLabel, icon = "fa-brands fa-whatsapp", newTab = true }) => {
    document.querySelector(".kanban-toast")?.remove();
    const box = document.createElement("div");
    box.className = "kanban-toast";
    box.setAttribute("role", "status");
    const text = document.createElement("p");
    text.textContent = message;
    box.append(text);
    const actions = document.createElement("div");
    actions.className = "kanban-toast__actions";
    if (link) {
      const a = document.createElement("a");
      a.className = "btn btn-primary";
      a.href = link;
      if (newTab) { a.target = "_blank"; a.rel = "noopener"; }
      a.innerHTML = `<i class="${icon}" aria-hidden="true"></i> `;
      a.append(linkLabel || "Enviar pelo seu WhatsApp");
      a.addEventListener("click", () => {
        if (onConfirm) setTimeout(() => {
          text.textContent = "Conseguiu enviar a mensagem?";
          a.remove();
          const yes = document.createElement("button");
          yes.type = "button";
          yes.className = "btn btn-primary";
          yes.textContent = confirmLabel || "Sim, enviei";
          yes.addEventListener("click", async () => { yes.disabled = true; await onConfirm(); box.remove(); });
          actions.prepend(yes);
        }, 300);
      });
      actions.append(a);
    }
    const close = document.createElement("button");
    close.type = "button";
    close.className = "btn btn-secondary";
    close.textContent = "Fechar";
    close.addEventListener("click", () => box.remove());
    actions.append(close);
    box.append(actions);
    document.body.append(box);
    if (!link) setTimeout(() => box.remove(), 6000);
    return box;
  };

  // ---------- B2: avisar pedido pronto ----------
  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-kanban-notify-ready]");
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    const name = button.dataset.clientName || "o cliente";
    const resend = button.dataset.resend === "1";
    const notifiedAt = button.dataset.notifiedAt || "";
    const question = resend
      ? (notifiedAt ? `Este cliente já foi avisado em ${notifiedAt}. Avisar ${name} de novo?` : `Avisar ${name} que o pedido está pronto?`)
      : `Mover para Pronto pra Retirada e avisar ${name} no WhatsApp?`;
    if (!window.confirm(question)) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.textContent = "Avisando…";
    const body = new FormData();
    if (resend) body.append("force", "1");
    try {
      const { ok, data } = await postForm(button.dataset.kanbanNotifyReady, body);
      if (!ok) {
        window.alert(data.message || "Não foi possível avisar o cliente.");
        button.disabled = false;
        button.innerHTML = original;
        return;
      }
      announce(data.message || "");
      if (data.sent || data.skipped) {
        toast({ message: data.message });
      } else if (data.fallback_url) {
        toast({
          message: data.message,
          link: data.fallback_url,
          onConfirm: async () => {
            const result = await postForm(data.manual_url, new FormData());
            if (result.ok) refreshBoard();
          },
        });
      } else {
        toast({ message: data.message || "Movido para Pronto pra Retirada." });
      }
      refreshBoard();
    } catch (_e) {
      window.alert("Sem conexão. Tente de novo.");
      button.disabled = false;
      button.innerHTML = original;
    }
  });

  // ---------- B1: emitir NFS-e / tentar de novo ----------
  const nfseFailure = (data) => {
    toast({ message: data.message || "A NFS-e não foi emitida.", link: data.link || "", linkLabel: data.link_label || "Abrir", icon: "fa-solid fa-arrow-right", newTab: false });
  };

  document.addEventListener("click", async (event) => {
    const emitButton = event.target.closest("[data-kanban-nfse-emit]");
    const retryButton = event.target.closest("[data-kanban-nfse-retry]");
    const button = emitButton || retryButton;
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    const original = button.innerHTML;
    button.disabled = true;
    try {
      if (emitButton) {
        const response = await fetch(button.dataset.nfsePreview, { credentials: "same-origin", headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" } });
        const info = await response.json().catch(() => ({}));
        if (!response.ok || !info.ok) {
          nfseFailure(info);
          button.disabled = false;
          return;
        }
        let question = `Emitir NFS-e de ${info.amount} para ${info.client_name} (${info.document})?`;
        if (info.unpaid) question += `\n\nAtenção: este pedido ainda não foi pago (falta ${info.unpaid}). Emitir a NFS-e mesmo assim?`;
        if (!window.confirm(question)) { button.disabled = false; return; }
      } else if (!window.confirm("Tentar emitir a NFS-e de novo?")) {
        button.disabled = false;
        return;
      }
      button.textContent = "Emitindo…";
      const { ok, data } = await postForm(button.dataset.kanbanNfseEmit || button.dataset.kanbanNfseRetry, new FormData());
      if (ok) toast({ message: data.message || "NFS-e enviada." });
      else nfseFailure(data);
      refreshBoard();
    } catch (_e) {
      window.alert("Sem conexão. Tente de novo.");
    }
    button.disabled = false;
    button.innerHTML = original;
  });

  window.PFKanbanActions = { postForm, refreshBoard, announce, csrfToken, toast };
})();
