from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.audit.services import record_audit
from apps.notifications.services import notify_role, notify_user
from apps.orders.models import Order, OrderHistory, OrderStageHistory
from apps.orders.services import ACTIVE_STAGES, require_order_access

from .models import CancellationAttempt


def _stage_label(stage: str) -> str:
    return Order.Stage(stage).label


@transaction.atomic
def move_order_stage(*, order_id: int, new_stage: str, actor, request=None) -> Order:
    order = Order.objects.select_for_update().select_related("responsible").get(pk=order_id)
    require_order_access(actor, order)
    if new_stage not in ACTIVE_STAGES:
        raise ValidationError("Etapa inválida para movimentação.")
    if order.stage not in ACTIVE_STAGES:
        raise ValidationError("Pedido indisponível para movimentação.")
    if order.stage == new_stage:
        return order

    # Sector restrictions:
    if getattr(actor, "is_attendance_sales_only", False) and new_stage in {Order.Stage.PRE_PRESS, Order.Stage.PRODUCTION}:
        raise PermissionDenied("A etapa de produção é restrita à equipe técnica / pré-impressão.")
    if getattr(actor, "is_prepress_production_only", False) and new_stage in {Order.Stage.NEW, Order.Stage.AWAITING_PAYMENT}:
        raise PermissionDenied("A movimentação de etapas comerciais é restrita ao atendimento.")

    previous_stage = order.stage
    order.stage = new_stage
    order.stage_updated_at = timezone.now()
    update_fields = ["stage", "stage_updated_at", "updated_at"]

    if new_stage == Order.Stage.DELIVERED:
        if not order.finished_at:
            order.finished_at = timezone.now()
            update_fields.append("finished_at")

    # Baixa automática de estoque de insumos e consumo de metros quando atinge 'Pronto para retirada' ou 'Entregue'
    if new_stage in {Order.Stage.READY, Order.Stage.DELIVERED}:
        from apps.inventory.services import deduct_order_stock
        deduct_order_stock(order, actor)

    order.save(update_fields=list(set(update_fields)))
    message = f"Movido de {_stage_label(previous_stage)} para {_stage_label(new_stage)}"
    OrderStageHistory.objects.create(order=order, previous_stage=previous_stage, new_stage=new_stage, user=actor)
    OrderHistory.objects.create(order=order, user=actor, action="mudanca_etapa", description=message)
    record_audit(actor, "mudanca_etapa", "pedido", order.pk, before={"etapa": previous_stage}, after={"etapa": new_stage}, request=request)
    transaction.on_commit(lambda: _notify_stage_change(order, message))
    return order


def _notify_stage_change(order: Order, message: str) -> None:
    link = f"/production/{order.pk}/"
    notify_role("administrador", "Pedido atualizado", f"{order.number}: {message}", link)
    if order.responsible_id:
        notify_user(order.responsible, "Etapa atualizada", f"{order.number}: {message}", link)


@transaction.atomic
def finish_order(*, order_id: int, actor, request=None) -> Order:
    order = Order.objects.select_for_update().select_related("responsible").get(pk=order_id)
    require_order_access(actor, order)
    if order.stage != Order.Stage.READY:
        raise ValidationError("Somente pedidos prontos podem ser finalizados.")
    order.stage = Order.Stage.DELIVERED
    order.finished_at = timezone.now()
    order.stage_updated_at = timezone.now()
    order.save(update_fields=["stage", "finished_at", "stage_updated_at", "updated_at"])
    OrderStageHistory.objects.create(order=order, previous_stage=Order.Stage.READY, new_stage=Order.Stage.DELIVERED, user=actor)
    OrderHistory.objects.create(order=order, user=actor, action="finalizacao", description="Pedido entregue/finalizado.")
    record_audit(actor, "finalizacao", "pedido", order.pk, before={"etapa": Order.Stage.READY}, after={"etapa": Order.Stage.DELIVERED}, request=request)
    transaction.on_commit(lambda: notify_role("administrador", "Pedido entregue", f"{order.number} foi entregue/finalizado.", f"/production/{order.pk}/"))
    return order


MAX_CANCEL_ATTEMPTS = 5
CANCEL_LOCKOUT = timedelta(minutes=15)
MIN_REASON_LENGTH = 5
PIN_NOT_CONFIGURED = "O administrador precisa definir a senha de cancelamento."


def _request_ip(request) -> str | None:
    if request is None:
        return None
    return request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get("REMOTE_ADDR") or None


def _recent_failures(actor) -> list:
    since = timezone.now() - CANCEL_LOCKOUT
    return list(CancellationAttempt.objects.filter(user=actor, success=False, created_at__gte=since).order_by("created_at").values_list("created_at", flat=True))


FREE_CANCEL_STAGES = frozenset({Order.Stage.NEW, Order.Stage.AWAITING_PAYMENT})
PIN_CANCEL_STAGES = frozenset({Order.Stage.PAYMENT_CONFIRMED, Order.Stage.PRE_PRESS, Order.Stage.PRODUCTION, Order.Stage.READY})
AUTH_FREE = "livre"
AUTH_PIN = "senha de gerente"
PAYMENT_JUST_CONFIRMED = "O pagamento deste pedido acabou de ser confirmado. Para cancelar, informe a senha de gerente."


def cancellation_requires_pin(order: Order) -> bool:
    """B3: cancelamento livre só antes do pagamento confirmado e sem dinheiro recebido.

    Exige a senha de gerente quando o pedido está de "Pagamento confirmado" até "Pronto",
    quando já entrou algum valor (entrada/parcial) ou quando há NFS-e autorizada.
    A decisão final é sempre tomada no backend com o pedido travado.
    """
    if order.stage not in FREE_CANCEL_STAGES:
        return True
    if (order.paid_amount or 0) > 0:
        return True
    fiscal = getattr(order, "fiscal_documents", None)
    if fiscal is not None and fiscal.filter(status="autorizada").exists():
        return True
    return False


def cancel_order(*, order_id: int, actor, reason: str = "", pin: str = "", request=None) -> Order:
    """Cancela um pedido (mudança de status, nunca apaga).

    B3 — regras validadas somente no backend:
    - motivo obrigatório sempre;
    - Novo/Aguardando pagamento sem valor recebido: cancelamento livre, sem senha;
    - demais etapas (até "Pronto"), valor recebido ou NFS-e autorizada: senha de gerente (A5),
      comparada com o hash, com bloqueio após ``MAX_CANCEL_ATTEMPTS`` erros em ``CANCEL_LOCKOUT``;
    - "Entregue" não pode ser cancelado.
    Toda tentativa de senha (certa ou errada) é registrada, fora da transação do cancelamento.
    """
    from apps.business.models import BusinessSettings

    reason = (reason or "").strip()
    order = Order.objects.get(pk=order_id)
    require_order_access(actor, order)
    if order.stage == Order.Stage.CANCELLED:
        raise ValidationError("Este pedido já está cancelado.")
    if order.stage in (Order.Stage.DELIVERED, "finalizado"):
        raise ValidationError("Pedidos finalizados não podem ser cancelados.")
    if len(reason) < MIN_REASON_LENGTH:
        raise ValidationError("Informe o motivo do cancelamento (pelo menos 5 caracteres).")

    if not cancellation_requires_pin(order):
        # A etapa é conferida de novo dentro da transação, com o pedido travado.
        return _cancel_order_authorized(order_id=order_id, actor=actor, reason=reason, request=request, authorization=AUTH_FREE)

    config = BusinessSettings.load()
    if not config.has_cancellation_pin:
        raise ValidationError(PIN_NOT_CONFIGURED)

    failures = _recent_failures(actor)
    if len(failures) >= MAX_CANCEL_ATTEMPTS:
        unlock_at = failures[0] + CANCEL_LOCKOUT
        minutes = max(1, int((unlock_at - timezone.now()).total_seconds() // 60) + 1)
        raise ValidationError(f"Muitas tentativas erradas. Tente novamente em {minutes} minuto(s).")

    ip = _request_ip(request)
    if not config.check_cancellation_pin(pin or ""):
        CancellationAttempt.objects.create(order=order, user=actor, ip=ip, success=False)
        record_audit(actor, "cancelamento_senha_incorreta", "pedido", order.pk, request=request)
        remaining = MAX_CANCEL_ATTEMPTS - len(failures) - 1
        if remaining <= 0:
            raise ValidationError(f"Senha de cancelamento incorreta. Cancelamento bloqueado por {int(CANCEL_LOCKOUT.total_seconds() // 60)} minutos.")
        raise ValidationError(f"Senha de cancelamento incorreta. Restam {remaining} tentativa(s).")

    CancellationAttempt.objects.create(order=order, user=actor, ip=ip, success=True)
    return _cancel_order_authorized(order_id=order_id, actor=actor, reason=reason, request=request, authorization=AUTH_PIN)


@transaction.atomic
def _cancel_order_authorized(*, order_id: int, actor, reason: str, request=None, authorization: str = AUTH_PIN) -> Order:
    order = Order.objects.select_for_update().select_related("responsible").get(pk=order_id)
    if order.stage == Order.Stage.CANCELLED:
        raise ValidationError("Este pedido já está cancelado.")
    if order.stage in (Order.Stage.DELIVERED, "finalizado"):
        raise ValidationError("Pedidos finalizados não podem ser cancelados.")
    if authorization == AUTH_FREE and cancellation_requires_pin(order):
        # Corrida: o pagamento entrou (ex.: webhook da Stone) entre abrir o modal e confirmar.
        raise ValidationError(PAYMENT_JUST_CONFIRMED)
    previous_stage = order.stage
    order.stage = Order.Stage.CANCELLED
    order.cancelled_at = timezone.now()
    order.cancelled_by = actor
    order.cancellation_reason = reason
    order.stage_updated_at = timezone.now()
    order.save(update_fields=["stage", "cancelled_at", "cancelled_by", "cancellation_reason", "stage_updated_at", "updated_at"])
    OrderStageHistory.objects.create(order=order, previous_stage=previous_stage, new_stage=Order.Stage.CANCELLED, user=actor)
    who = getattr(actor, "name", "") or getattr(actor, "email", "")
    if authorization == AUTH_FREE:
        description = f"Pedido cancelado por {who} (cancelamento livre, antes do pagamento). Motivo: {reason}"
    else:
        description = f"Pedido cancelado por {who}, autorizado com a senha de gerente. Motivo: {reason}"
    OrderHistory.objects.create(order=order, user=actor, action="cancelamento", description=description)
    record_audit(
        actor, "cancelamento", "pedido", order.pk,
        before={"etapa": previous_stage},
        after={"etapa": Order.Stage.CANCELLED, "motivo": reason, "autorizacao": authorization},
        request=request,
    )
    transaction.on_commit(lambda: notify_role("administrador", "Pedido cancelado", f"{order.number} foi cancelado.", f"/production/{order.pk}/"))
    transaction.on_commit(lambda: _cancel_pending_payment_links(order, actor))
    return order


LINK_STILL_ACTIVE = "O pedido foi cancelado, mas o link de pagamento continua ativo. Cancele-o em Pagamentos."


def _cancel_pending_payment_links(order: Order, actor) -> list[str]:
    """B3/P3.3: cancela links de pagamento ativos do pedido cancelado (fora da transação).

    Falha na Stone/Pagar.me nunca desfaz o cancelamento do pedido: registra no histórico
    e devolve o aviso para a tela.
    """
    import logging

    from apps.payments import links as payment_links
    from apps.payments.models import LinkPagamento

    warnings: list[str] = []
    for link in LinkPagamento.objects.filter(order=order, status=LinkPagamento.Status.ATIVO):
        try:
            payment_links.cancelar(link, actor, "Pedido cancelado")
        except Exception as exc:  # noqa: BLE001 — qualquer falha externa vira aviso, nunca erro
            logging.getLogger("pagamentos").warning("Falha ao cancelar link %s do pedido %s: %s", link.pk, order.pk, exc)
            OrderHistory.objects.create(order=order, user=actor, action="link_pagamento_cancelamento_falhou", description=LINK_STILL_ACTIVE)
            warnings.append(LINK_STILL_ACTIVE)
    order._cancel_warnings = warnings
    return warnings


@transaction.atomic
def restore_order(*, order_id: int, actor, request=None) -> Order:
    if not actor.is_administrator:
        raise PermissionDenied("Somente administradores podem restaurar pedidos.")
    order = Order.objects.select_for_update().select_related("responsible").get(pk=order_id)
    if order.stage != Order.Stage.CANCELLED:
        raise ValidationError("Somente pedidos cancelados podem ser restaurados.")
    order.stage = Order.Stage.NEW
    order.cancelled_at = None
    order.cancelled_by = None
    order.stage_updated_at = timezone.now()
    order.save(update_fields=["stage", "cancelled_at", "cancelled_by", "stage_updated_at", "updated_at"])
    OrderStageHistory.objects.create(order=order, previous_stage=Order.Stage.CANCELLED, new_stage=Order.Stage.NEW, user=actor)
    OrderHistory.objects.create(order=order, user=actor, action="restauracao", description="Pedido restaurado para Pedido novo.")
    record_audit(actor, "restauracao", "pedido", order.pk, before={"etapa": Order.Stage.CANCELLED}, after={"etapa": Order.Stage.NEW}, request=request)
    return order



# ---------------------------------------------------------------------------
# B2 — "Avisar pedido pronto": move para Pronto pra Retirada e avisa o cliente
# ---------------------------------------------------------------------------

READY_RESEND_WINDOW = timedelta(minutes=2)
READY_ONLY_FROM_PRODUCTION = "O aviso de pronto só pode ser usado em pedidos Em Produção."
READY_RECENTLY_NOTIFIED = "Este cliente já foi avisado há instantes."


@dataclass
class ReadyResult:
    order: Order
    moved: bool = False
    sent: bool = False
    skipped: bool = False
    fallback_url: str = ""
    message: str = ""
    errors: list[str] = field(default_factory=list)


def _actor_name(actor) -> str:
    return getattr(actor, "name", "") or getattr(actor, "email", "")


def notify_order_ready(*, order_id: int, actor, host: str = "", send_message: bool = True, force: bool = False, request=None) -> ReadyResult:
    """B2: um clique move o pedido de Em Produção para Pronto pra Retirada e avisa o cliente.

    - Em Produção: move (reaproveita ``move_order_stage``: permissões, histórico, baixa de estoque).
    - Já em Pronto: não move de novo, só reenvia o aviso ("Avisar de novo").
    - Dois cliques / dois usuários: o pedido é travado e o aviso é "reservado" antes do envio;
      um segundo pedido nos próximos ``READY_RESEND_WINDOW`` não reenvia (a menos que ``force``).
    - Falha do WhatsApp nunca desfaz a mudança de etapa: devolve o link wa.me para enviar pelo aparelho.
    """
    from apps.notifications.whatsapp import get_whatsapp_share_links

    moved = False
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_id)
        require_order_access(actor, order)
        if order.stage == Order.Stage.PRODUCTION:
            move_order_stage(order_id=order.pk, new_stage=Order.Stage.READY, actor=actor, request=request)
            moved = True
        elif order.stage != Order.Stage.READY:
            raise ValidationError(READY_ONLY_FROM_PRODUCTION)
        order.refresh_from_db()
        recent = order.ready_notified_at and order.ready_notified_at >= timezone.now() - READY_RESEND_WINDOW
        if not moved and recent and not force:
            return ReadyResult(order=order, skipped=True, message=READY_RECENTLY_NOTIFIED)
        previous = (order.ready_notified_at, order.ready_notified_by_id, order.ready_notified_channel)
        if send_message:
            # Reserva o aviso com o pedido travado: outro clique simultâneo cai no "recent".
            order.ready_notified_at = timezone.now()
            order.ready_notified_by = actor
            order.ready_notified_channel = Order.ReadyChannel.SYSTEM
            order.save(update_fields=["ready_notified_at", "ready_notified_by", "ready_notified_channel", "updated_at"])

    links = get_whatsapp_share_links(order, host=host)
    fallback_url = links.get("ready_url", "") if links.get("ready_url", "#") != "#" else ""
    result = ReadyResult(order=order, moved=moved, fallback_url=fallback_url)
    if not send_message:
        result.message = "Pedido movido para Pronto pra Retirada."
        return result

    if not links.get("phone"):
        _release_ready_claim(order, previous)
        result.errors.append("Pedido sem WhatsApp válido; avise o cliente por outro meio.")
        result.message = "Movido para Pronto. " + result.errors[0] if moved else result.errors[0]
        return result

    error = ""
    try:
        from apps.whatsapp import services as chat
        from apps.whatsapp.models import Mensagem

        msg = chat.enviar_mensagem_do_pedido(order, links["ready_message"], usuario=actor, descricao="Aviso de pronto para retirada")
        if msg.status == Mensagem.Status.FALHOU:
            error = msg.erro or "O WhatsApp não aceitou a mensagem."
    except Exception as exc:  # noqa: BLE001 — ChatErro ou falha do provedor: cai no envio pelo aparelho
        error = str(exc) or "O WhatsApp do sistema não está disponível."

    if error:
        _release_ready_claim(order, previous)
        result.errors.append(error)
        prefix = "Movido para Pronto. " if moved else ""
        result.message = f"{prefix}O WhatsApp do sistema não enviou: envie pelo seu WhatsApp."
        return result

    now = timezone.now()
    Order.objects.filter(pk=order.pk).update(
        notified_whatsapp=True, notified_whatsapp_at=now, notified_whatsapp_by=actor, updated_at=now,
    )
    order.refresh_from_db()
    OrderHistory.objects.create(
        order=order, user=actor, action="aviso_pronto",
        description=f"Cliente avisado que o pedido está pronto, por {_actor_name(actor)} (WhatsApp do sistema).",
    )
    record_audit(actor, "aviso_pronto", "pedido", order.pk, after={"canal": "sistema", "moveu": moved}, request=request)
    result.order = order
    result.sent = True
    result.message = "Pedido em Pronto pra Retirada e cliente avisado." if moved else "Cliente avisado de novo."
    return result


def _release_ready_claim(order: Order, previous: tuple) -> None:
    at, by_id, channel = previous
    Order.objects.filter(pk=order.pk).update(
        ready_notified_at=at, ready_notified_by_id=by_id, ready_notified_channel=channel, updated_at=timezone.now(),
    )
    order.refresh_from_db()


def mark_ready_notified_manually(*, order_id: int, actor, request=None) -> Order:
    """B2: a pessoa enviou o aviso de pronto pelo WhatsApp do aparelho (wa.me)."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_id)
        require_order_access(actor, order)
        if order.stage not in {Order.Stage.READY, Order.Stage.DELIVERED}:
            raise ValidationError("Só pedidos prontos podem ser marcados como avisados de pronto.")
        now = timezone.now()
        order.ready_notified_at = now
        order.ready_notified_by = actor
        order.ready_notified_channel = Order.ReadyChannel.MANUAL
        order.notified_whatsapp = True
        order.notified_whatsapp_at = now
        order.notified_whatsapp_by = actor
        order.save(update_fields=[
            "ready_notified_at", "ready_notified_by", "ready_notified_channel",
            "notified_whatsapp", "notified_whatsapp_at", "notified_whatsapp_by", "updated_at",
        ])
        OrderHistory.objects.create(
            order=order, user=actor, action="aviso_pronto",
            description=f"Cliente avisado que o pedido está pronto, por {_actor_name(actor)} (WhatsApp do aparelho).",
        )
        record_audit(actor, "aviso_pronto", "pedido", order.pk, after={"canal": "manual"}, request=request)
    return order
