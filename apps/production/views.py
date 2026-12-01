from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Prefetch, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, TemplateView

from apps.accounts.models import User
from apps.orders.forms import OrderFilterForm, OrderNoteForm
from apps.orders.models import Order, OrderAttachment, OrderHistory, OrderItem, OrderNote
from apps.orders.services import add_note as create_note
from apps.orders.services import remove_attachment as soft_remove_attachment
from apps.orders.services import require_order_access
from apps.notifications.whatsapp import get_whatsapp_share_links
from .capacity import get_daily_capacity_overview, evaluate_order_capacity

from .services import (
    cancel_order,
    cancellation_requires_pin,
    finish_order,
    mark_ready_notified_manually,
    move_order_stage,
    notify_order_ready,
    restore_order,
)


FULL_KANBAN_STAGES = [
    Order.Stage.NEW,
    Order.Stage.AWAITING_PAYMENT,
    Order.Stage.PAYMENT_CONFIRMED,
    Order.Stage.PRE_PRESS,
    Order.Stage.PRODUCTION,
    Order.Stage.READY,
    Order.Stage.DELIVERED,
]


def kanban_stage_config(user) -> tuple[list[str], dict]:
    """Colunas visíveis para o usuário e a etapa anterior/seguinte de cada coluna."""
    is_prepress_only = getattr(user, "is_prepress_production_only", False)
    if is_prepress_only:
        # Paula vê a partir de Pagamento Confirmado
        stages = FULL_KANBAN_STAGES[2:]
    else:
        stages = list(FULL_KANBAN_STAGES)
    neighbors = {
        Order.Stage.NEW: (None, Order.Stage.AWAITING_PAYMENT),
        Order.Stage.AWAITING_PAYMENT: (Order.Stage.NEW, Order.Stage.PAYMENT_CONFIRMED),
        Order.Stage.PAYMENT_CONFIRMED: (None if is_prepress_only else Order.Stage.AWAITING_PAYMENT, Order.Stage.PRE_PRESS),
        Order.Stage.PRE_PRESS: (Order.Stage.PAYMENT_CONFIRMED, Order.Stage.PRODUCTION),
        Order.Stage.PRODUCTION: (Order.Stage.PRE_PRESS, Order.Stage.READY),
        Order.Stage.READY: (Order.Stage.PRODUCTION, Order.Stage.DELIVERED),
        Order.Stage.DELIVERED: (Order.Stage.READY, None),
    }
    return stages, neighbors


def _nfse_enabled() -> bool:
    from apps.business.models import BusinessSettings

    return BusinessSettings.load().fiscal_enabled


def kanban_cards_queryset():
    return Order.objects.select_related("responsible", "notified_whatsapp_by", "ready_notified_by").prefetch_related(
        Prefetch("attachments", queryset=OrderAttachment.objects.filter(removed_at__isnull=True)),
        Prefetch("items", queryset=OrderItem.objects.all()),
        "fiscal_documents",
    ).annotate(
        attachment_count=Count("attachments", filter=Q(attachments__removed_at__isnull=True))
    )


class KanbanView(LoginRequiredMixin, TemplateView):
    template_name = "production/kanban.html"

    def get_context_data(self, **kwargs):
        from datetime import timedelta
        from django.utils import timezone

        context = super().get_context_data(**kwargs)
        user = self.request.user
        form = OrderFilterForm(self.request.GET or None)
        recent_delivered_cutoff = timezone.now() - timedelta(days=7)

        active_stages_list, previous_next = kanban_stage_config(user)

        orders = kanban_cards_queryset().filter(
            Q(stage__in=active_stages_list) &
            (~Q(stage=Order.Stage.DELIVERED) | Q(stage=Order.Stage.DELIVERED, stage_updated_at__gte=recent_delivered_cutoff) | Q(stage=Order.Stage.DELIVERED, finished_at__gte=recent_delivered_cutoff) | Q(stage=Order.Stage.DELIVERED, created_at__gte=recent_delivered_cutoff))
        )
        if form.is_valid():
            data = form.cleaned_data
            if data.get("search"):
                term = data["search"]
                orders = orders.filter(Q(number__icontains=term) | Q(client_name__icontains=term) | Q(client_whatsapp__icontains=term))
            for field in ("stage", "payment_status", "priority"):
                if data.get(field):
                    orders = orders.filter(**{field: data[field]})
            if data.get("material_type"):
                mat = data["material_type"]
                if mat == "dtf_uv":
                    orders = orders.filter(
                        Q(items__material_code__icontains="uv") |
                        Q(items__material_name__icontains="uv") |
                        (Q(items__isnull=True) & Q(description__icontains="uv"))
                    ).distinct()
                elif mat == "dtf_textil":
                    orders = orders.filter(
                        (Q(items__material_code="dtf_textil") |
                         Q(items__material_name__icontains="textil") |
                         Q(items__material_name__icontains="têxtil") |
                         (Q(items__isnull=True) & ~Q(description__icontains="uv")))
                        & ~Q(items__material_code__icontains="uv")
                    ).distinct()
            if data.get("responsible"):
                orders = orders.filter(responsible_id=data["responsible"])
            orders = orders.order_by("-created_at" if data.get("order") == "newest" else "created_at")

        columns = {stage: [] for stage in active_stages_list}
        for order in orders:
            if order.stage in columns:
                columns[order.stage].append(order)

        kanban_columns = []
        for stage in active_stages_list:
            is_locked = False
            if getattr(user, "is_attendance_sales_only", False) and stage in {Order.Stage.PRE_PRESS, Order.Stage.PRODUCTION}:
                is_locked = True

            label = Order.Stage(stage).label
            if stage == Order.Stage.DELIVERED:
                label = "Entregues (Últimos dias)"

            kanban_columns.append({
                "stage": stage,
                "label": label,
                "orders": columns[stage],
                "previous_stage": previous_next[stage][0],
                "next_stage": previous_next[stage][1],
                "finalize": stage == Order.Stage.READY,
                "is_locked": is_locked,
            })

        context.update({
            "filter_form": form,
            "columns": columns,
            "kanban_columns": kanban_columns,
            "stage_choices": Order.Stage.choices,
            "active_users": User.objects.filter(is_active=True).only("id", "name").order_by("name"),
            "daily_capacity": get_daily_capacity_overview(),
            "kanban_now": timezone.now().isoformat(),
            "nfse_enabled": _nfse_enabled(),
        })
        return context


class OrderDetailView(LoginRequiredMixin, DetailView):
    template_name = "production/detail.html"
    context_object_name = "order"

    def get_queryset(self):
        return Order.objects.select_related("responsible", "created_by", "cancelled_by", "ready_notified_by").prefetch_related(
            Prefetch("attachments", queryset=OrderAttachment.objects.filter(removed_at__isnull=True).select_related("created_by")),
            Prefetch("items", queryset=OrderItem.objects.all()),
            Prefetch("notes", queryset=OrderNote.objects.select_related("user")),
            Prefetch("history", queryset=OrderHistory.objects.select_related("user")),
            "fiscal_documents__events__user",
        )

    def get_object(self, queryset=None):
        order = super().get_object(queryset)
        require_order_access(self.request.user, order)
        return order

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        order = self.object
        from apps.orders.forms import QuickPaymentForm
        context["note_form"] = OrderNoteForm()
        context["payment_form"] = QuickPaymentForm(initial={"paid_amount": f"{order.remaining_amount:.2f}".replace(".", ",")})
        context["active_stages"] = [
            Order.Stage.NEW,
            Order.Stage.AWAITING_PAYMENT,
            Order.Stage.PAYMENT_CONFIRMED,
            Order.Stage.PRE_PRESS,
            Order.Stage.PRODUCTION,
            Order.Stage.READY,
        ]
        order = self.object
        host = self.request.build_absolute_uri('/')[:-1]
        quote_url = f"{host}{reverse('orders:public_quote', kwargs={'token': order.quote_token})}"
        
        wa_links = get_whatsapp_share_links(order, host=host)
        context["whatsapp_links"] = wa_links
        context["whatsapp_share_url"] = wa_links["quote_url"]
        context["public_quote_url"] = quote_url
        context["capacity_warnings"] = evaluate_order_capacity(order=order)
        from apps.business.models import BusinessSettings
        context["cancellation_pin_configured"] = BusinessSettings.load().has_cancellation_pin
        # B3: só para exibir o modal certo; o backend decide de novo ao cancelar.
        context["cancellation_requires_pin"] = cancellation_requires_pin(order)
        from apps.payments import links as payment_links
        from apps.payments.models import LinkPagamento

        context["links_pagamento"] = LinkPagamento.objects.filter(order=order).select_related("criado_por")[:10]
        context["link_ativo"] = payment_links.link_ativo(order)
        context["pode_gerar_link"] = payment_links.pode_gerar(self.request.user)
        context.update(_nfse_context(order, self.request.user))
        return context


def _nfse_context(order, user) -> dict:
    """B1: seção "Nota fiscal (NFS-e)" do detalhe."""
    from apps.business.models import BusinessSettings
    from apps.fiscal import services as fiscal

    config = BusinessSettings.load()
    docs = sorted(order.fiscal_documents.all(), key=lambda d: (d.created_at, d.pk), reverse=True)
    latest = docs[0] if docs else None
    context = {
        "nfse_enabled": config.fiscal_enabled,
        "nfse_docs": docs,
        "nfse_doc": latest,
        "nfse_edited": fiscal.edited_after_issue(order),
        "nfse_can_operate": fiscal.can_operate(user),
        "nfse_can_cancel": fiscal.can_cancel(user),
        "nfse_cancel_codes": fiscal.CANCEL_REASON_CODES.items(),
        "nfse_has_authorized": any(d.status == "autorizada" for d in docs),
        "nfse_can_emit": bool(
            fiscal.nfse_button_visible(order, config) and fiscal.can_operate(user)
            and not (latest and latest.is_live and latest.environment == config.fiscal_environment)
        ),
        "nfse_preview": None,
        "nfse_problem": None,
    }
    if context["nfse_can_emit"]:
        try:
            fiscal.check_ready(order, config)
            context["nfse_preview"] = fiscal.preview(order)
        except fiscal.FiscalError as exc:
            context["nfse_problem"] = {"message": exc.messages[0], "link": exc.link, "link_label": exc.link_label}
    return context


@login_required
def kanban_updates(request):
    """A6: cards alterados desde ``since`` (polling curto do Kanban, sem recarregar a página).

    Devolve o HTML do card já renderizado, para atualizar selos (ex.: APROVADO),
    pagamento e coluna em tempo real.
    """
    from datetime import datetime, timedelta

    from django.template.loader import render_to_string

    now = timezone.now()
    since = None
    raw = (request.GET.get("since") or "").strip().replace(" ", "+")
    if raw:
        try:
            since = datetime.fromisoformat(raw)
            if timezone.is_naive(since):
                since = timezone.make_aware(since)
        except ValueError:
            since = None
    if since is None or since < now - timedelta(hours=1):
        since = now - timedelta(minutes=2)

    stages, neighbors = kanban_stage_config(request.user)
    nfse_enabled = _nfse_enabled()
    payload = []
    for order in kanban_cards_queryset().filter(updated_at__gt=since).order_by("updated_at")[:100]:
        visible = order.stage in stages
        html = ""
        if visible:
            previous_stage, next_stage = neighbors.get(order.stage, (None, None))
            html = render_to_string("production/_kanban_card.html", {
                "order": order,
                "previous_stage": previous_stage,
                "next_stage": next_stage,
                "finalize": order.stage == Order.Stage.READY,
                "nfse_enabled": nfse_enabled,
            }, request=request)
        payload.append({"id": order.pk, "stage": order.stage, "visible": visible, "html": html})
    return JsonResponse({"now": now.isoformat(), "orders": payload})


def _order_for_request(request, pk: int) -> Order:
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    return order


@login_required
@require_POST
def move_stage(request, pk: int):
    new_stage = request.POST.get("stage")
    if request.content_type and request.content_type.startswith("application/json"):
        try:
            new_stage = json.loads(request.body or "{}").get("stage")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({"message": "Dados inválidos."}, status=400)
    try:
        order = move_order_stage(order_id=pk, new_stage=new_stage or "", actor=request.user, request=request)
    except Order.DoesNotExist:
        return JsonResponse({"message": "Pedido não encontrado."}, status=404)
    except PermissionDenied:
        return JsonResponse({"message": "Acesso negado."}, status=403)
    except ValidationError as exc:
        return JsonResponse({"message": exc.messages[0]}, status=422)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or (request.content_type or "").startswith("application/json"):
        return JsonResponse({"ok": True, "stage": order.stage})
    messages.success(request, "Etapa atualizada.")
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def add_note(request, pk: int):
    order = _order_for_request(request, pk)
    form = OrderNoteForm(request.POST)
    if form.is_valid():
        create_note(order=order, text=form.cleaned_data["text"], actor=request.user, request=request)
        messages.success(request, "Observação adicionada.")
    else:
        messages.error(request, "Escreva uma observação antes de salvar.")
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def add_attachment(request, pk: int):
    order = _order_for_request(request, pk)
    files = request.FILES.getlist("attachments")
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.headers.get("Accept") == "application/json"
    if not files:
        if is_ajax:
            return JsonResponse({"success": False, "errors": ["Selecione ao menos um arquivo para anexar."]}, status=400)
        messages.error(request, "Selecione ao menos um arquivo para anexar.")
        return redirect("production:detail", pk=pk)
    try:
        from apps.orders.services import save_order_attachments
        count = save_order_attachments(order=order, files=files, actor=request.user, request=request)
        msg = f"{count} anexo(s) adicionado(s) com sucesso ao pedido."
        messages.success(request, msg)
        if is_ajax:
            return JsonResponse({"success": True, "redirect_url": reverse("production:detail", kwargs={"pk": pk}), "message": msg})
    except ValidationError as exc:
        if is_ajax:
            return JsonResponse({"success": False, "errors": [exc.messages[0]]}, status=400)
        messages.error(request, exc.messages[0])
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def remove_attachment(request, pk: int, attachment_pk: int):
    order = _order_for_request(request, pk)
    attachment = get_object_or_404(OrderAttachment, pk=attachment_pk, order=order, removed_at__isnull=True)
    reason = request.POST.get("removal_reason") or request.POST.get("reason", "").strip()
    try:
        soft_remove_attachment(attachment=attachment, actor=request.user, reason=reason, request=request)
        messages.success(request, "Anexo removido do pedido.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect("production:detail", pk=pk)


def _order_action(request, pk: int, action, success_message: str):
    try:
        action(order_id=pk, actor=request.user, request=request)
        messages.success(request, success_message)
    except Order.DoesNotExist:
        messages.error(request, "Pedido não encontrado.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def finalize(request, pk: int):
    return _order_action(request, pk, finish_order, "Pedido finalizado com sucesso.")


def _wants_json(request) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or (request.content_type or "").startswith("application/json")


@login_required
@require_POST
def cancel(request, pk: int):
    reason = (request.POST.get("cancellation_reason") or request.POST.get("reason", "")).strip()
    pin = request.POST.get("cancellation_pin", "")
    as_json = _wants_json(request)
    try:
        order = cancel_order(order_id=pk, actor=request.user, reason=reason, pin=pin, request=request)
    except Order.DoesNotExist:
        if as_json:
            return JsonResponse({"ok": False, "message": "Pedido não encontrado."}, status=404)
        messages.error(request, "Pedido não encontrado.")
        return redirect("production:detail", pk=pk)
    except PermissionDenied:
        if as_json:
            return JsonResponse({"ok": False, "message": "Você não tem permissão para cancelar este pedido."}, status=403)
        messages.error(request, "Você não tem permissão para cancelar este pedido.")
        return redirect("production:detail", pk=pk)
    except ValidationError as exc:
        if as_json:
            return JsonResponse({"ok": False, "message": exc.messages[0], "detail_url": reverse("production:detail", args=[pk])}, status=422)
        messages.error(request, exc.messages[0])
        return redirect("production:detail", pk=pk)
    warnings = list(getattr(order, "_cancel_warnings", []) or [])
    if request.POST.get("cancel_nfse") == "1":
        from apps.fiscal.services import cancel_for_cancelled_order

        warnings += cancel_for_cancelled_order(order, request.user, reason)
    if as_json:
        return JsonResponse({"ok": True, "stage": order.stage, "message": "Pedido cancelado.", "warnings": warnings})
    messages.success(request, "Pedido cancelado com sucesso.")
    for warning in warnings:
        messages.warning(request, warning)
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def restore(request, pk: int):
    return _order_action(request, pk, restore_order, "Pedido restaurado para Pedido novo.")


@login_required
@require_POST
def mark_whatsapp_notified(request, pk: int):
    order = _order_for_request(request, pk)
    order.notified_whatsapp = True
    order.notified_whatsapp_at = timezone.now()
    order.notified_whatsapp_by = request.user
    order.save(update_fields=["notified_whatsapp", "notified_whatsapp_at", "notified_whatsapp_by", "updated_at"])

    user_display = request.user.name or request.user.email
    OrderHistory.objects.create(
        order=order,
        user=request.user,
        action="cliente_avisado_whatsapp",
        description=f"Cliente avisado no WhatsApp por {user_display}.",
    )
    from apps.audit.services import record_audit
    record_audit(
        request.user,
        "notificacao_whatsapp",
        "pedido",
        order.pk,
        after={"notified_whatsapp": True, "by": user_display, "at": order.notified_whatsapp_at.isoformat()},
        request=request,
    )
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or (request.content_type or "").startswith("application/json"):
        return JsonResponse({"ok": True, "message": "Cliente marcado como avisado!"})
    messages.success(request, f"Cliente marcado como avisado no WhatsApp ({user_display}).")
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def notify_ready(request, pk: int):
    """B2: "Avisar pedido pronto" — move para Pronto pra Retirada e avisa o cliente (form ou XHR)."""
    from django.utils.html import format_html

    as_json = _wants_json(request)
    force = (request.POST.get("force") or "") in {"1", "true", "on"}
    host = request.build_absolute_uri("/")[:-1]
    try:
        result = notify_order_ready(order_id=pk, actor=request.user, host=host, force=force, request=request)
    except Order.DoesNotExist:
        if as_json:
            return JsonResponse({"ok": False, "message": "Pedido não encontrado."}, status=404)
        messages.error(request, "Pedido não encontrado.")
        return redirect("production:kanban")
    except PermissionDenied:
        if as_json:
            return JsonResponse({"ok": False, "message": "Acesso negado."}, status=403)
        messages.error(request, "Você não tem permissão para mover este pedido.")
        return redirect("production:detail", pk=pk)
    except ValidationError as exc:
        if as_json:
            return JsonResponse({"ok": False, "message": exc.messages[0]}, status=422)
        messages.error(request, exc.messages[0])
        return redirect("production:detail", pk=pk)

    if as_json:
        return JsonResponse({
            "ok": True,
            "stage": result.order.stage,
            "moved": result.moved,
            "sent": result.sent,
            "skipped": result.skipped,
            "fallback_url": "" if result.sent else result.fallback_url,
            "manual_url": reverse("production:mark_ready_notified_manual", args=[pk]),
            "message": result.message,
            "errors": result.errors,
        })
    if result.sent:
        messages.success(request, result.message)
    elif result.skipped:
        messages.info(request, result.message)
    elif result.fallback_url:
        messages.warning(request, format_html('{} <a href="{}" target="_blank" rel="noopener">Enviar pelo seu WhatsApp</a>', result.message, result.fallback_url))
    else:
        messages.warning(request, result.message)
    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def mark_ready_notified_manual(request, pk: int):
    """B2: registra que o aviso de pronto foi enviado pelo WhatsApp do aparelho."""
    try:
        mark_ready_notified_manually(order_id=pk, actor=request.user, request=request)
    except Order.DoesNotExist:
        return JsonResponse({"ok": False, "message": "Pedido não encontrado."}, status=404)
    except PermissionDenied:
        return JsonResponse({"ok": False, "message": "Acesso negado."}, status=403)
    except ValidationError as exc:
        if _wants_json(request):
            return JsonResponse({"ok": False, "message": exc.messages[0]}, status=422)
        messages.error(request, exc.messages[0])
        return redirect("production:detail", pk=pk)
    if _wants_json(request):
        return JsonResponse({"ok": True, "message": "Aviso de pronto registrado."})
    messages.success(request, "Aviso de pronto registrado.")
    return redirect("production:detail", pk=pk)
