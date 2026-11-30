/*
 * Ações rápidas nos cards do Kanban (B3).
 * - "Cancelar" em Novo / Aguardando pagamento: abre o modal só com o motivo.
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

  window.PFKanbanActions = { postForm, refreshBoard, announce, csrfToken };
})();
