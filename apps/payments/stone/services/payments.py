"""Domain service for safely persisting Stone/Pagar.me payment state."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.payments.models import (
    Cliente,
    StoneEventoPagamento as EventoPagamento,
    StoneMetodoPagamento as MetodoPagamento,
    StonePagamento as Pagamento,
)

from .stone import (
    StoneAPIError,
    StoneIdempotencyExpiredError,
    StoneInProgressError,
    StoneService,
    StoneValidationError,
    provider_error_summary,
    stone_response_summary,
)

logger = logging.getLogger("pagamentos")


REMOTE_STATUS_MAP = {
    "paid": Pagamento.Status.PAID,
    "captured": Pagamento.Status.PAID,
    "partial_capture": Pagamento.Status.PAID,
    "pending": Pagamento.Status.PENDING,
    "processing": Pagamento.Status.PENDING,
    "waiting_payment": Pagamento.Status.PENDING,
    "authorized_pending_capture": Pagamento.Status.PENDING,
    "waiting_capture": Pagamento.Status.PENDING,
    "pending_refund": Pagamento.Status.PENDING,
    "waiting_cancellation": Pagamento.Status.PENDING,
    "failed": Pagamento.Status.FAILED,
    "not_authorized": Pagamento.Status.FAILED,
    "with_error": Pagamento.Status.FAILED,
    "chargedback": Pagamento.Status.FAILED,
    "canceled": Pagamento.Status.CANCELED,
    "cancelled": Pagamento.Status.CANCELED,
    "voided": Pagamento.Status.CANCELED,
    "partial_void": Pagamento.Status.CANCELED,
    "refunded": Pagamento.Status.REFUNDED,
    "partial_refunded": Pagamento.Status.REFUNDED,
}


def record_event(*, tipo: str, descricao: str, pagamento: Pagamento | None = None, cliente: Cliente | None = None, dados: dict | None = None) -> EventoPagamento:
    """Persist a small, non-sensitive audit record."""
    return EventoPagamento.objects.create(
        pagamento=pagamento,
        cliente=cliente or (pagamento.cliente if pagamento else None),
        tipo=tipo,
        descricao=descricao,
        dados=dados or {},
    )


def sync_customer(
    customer: Cliente,
    *,
    service: StoneService | None = None,
    update_existing: bool = False,
) -> Cliente:
    """Create a remote customer, or explicitly synchronize a local edit."""
    service = service or StoneService()
    if customer.stone_customer_id:
        if not update_existing:
            return customer
        response = service.update_customer(customer)
        remote_id = str(response.get("id") or customer.stone_customer_id)
        if remote_id != customer.stone_customer_id:
            raise StoneAPIError("A Stone retornou um identificador inesperado ao atualizar o cliente.")
        with transaction.atomic():
            locked = Cliente.objects.select_for_update().get(pk=customer.pk)
            record_event(
                tipo="cliente_atualizado_stone",
                descricao="Cliente atualizado na Stone.",
                cliente=locked,
                dados={"stone_customer_id": remote_id},
            )
            return locked

    response = service.create_customer(customer)
    remote_id = str(response.get("id") or "")
    if not remote_id:
        raise StoneAPIError("A Stone não retornou o identificador do cliente.")
    with transaction.atomic():
        locked = Cliente.objects.select_for_update().get(pk=customer.pk)
        conflicting_customer = (
            Cliente.objects.select_for_update().filter(stone_customer_id=remote_id).exclude(pk=locked.pk).first()
        )
        if conflicting_customer:
            raise StoneValidationError("O identificador Stone retornado já está vinculado a outro cliente local.")
        if locked.stone_customer_id and locked.stone_customer_id != remote_id:
            raise StoneAPIError("O cliente foi sincronizado concorrentemente com outro identificador Stone.")
        if not locked.stone_customer_id:
            locked.stone_customer_id = remote_id
            locked.save(update_fields=["stone_customer_id", "updated_at"])
            record_event(
                tipo="cliente_sincronizado",
                descricao="Cliente sincronizado com a Stone.",
                cliente=locked,
                dados={"stone_customer_id": remote_id},
            )
        return locked


def _pick_charge(response: dict[str, Any]) -> dict[str, Any]:
    charges = response.get("charges")
    if isinstance(charges, list) and charges and isinstance(charges[0], dict):
        return charges[0]
    # GET /charges/{id} returns the charge itself.
    if response.get("id") and (response.get("payment_method") or response.get("last_transaction")):
        return response
    raise StoneAPIError("A Stone não retornou os dados da cobrança criada.")


def _pick_transaction(charge: dict[str, Any]) -> dict[str, Any]:
    transaction_data = charge.get("last_transaction")
    return transaction_data if isinstance(transaction_data, dict) else {}


def _status_from_response(charge: dict[str, Any], transaction_data: dict[str, Any]) -> str:
    remote_status = str(transaction_data.get("status") or charge.get("status") or "pending").lower()
    return REMOTE_STATUS_MAP.get(remote_status, Pagamento.Status.PENDING)


def _parse_remote_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    return parse_datetime(value)


def _safe_response_summary(response: dict[str, Any], charge: dict[str, Any], transaction_data: dict[str, Any]) -> dict[str, Any]:
    """Store technical identifiers/statuses only, never card or customer data."""
    return stone_response_summary(response)


def sync_saved_card_data(customer: Cliente, card: dict[str, Any]) -> None:
    """Persist only provider wallet metadata after a successful card response."""
    remote_id = str(card.get("id") or "")
    if not remote_id:
        return
    existing = MetodoPagamento.objects.filter(stone_payment_method_id=remote_id).exclude(cliente=customer).first()
    if existing:
        raise StoneValidationError("O card_id retornado pela Stone já está vinculado a outro cliente local.")
    last_four = str(card.get("last_four_digits") or card.get("last_four") or "")[-4:]
    MetodoPagamento.objects.update_or_create(
        stone_payment_method_id=remote_id,
        defaults={
            "cliente": customer,
            "tipo": MetodoPagamento.Tipo.CARTAO,
            "bandeira": str(card.get("brand") or "")[:30],
            "ultimos_4": last_four,
            "validade_mes": card.get("exp_month") if isinstance(card.get("exp_month"), int) else None,
            "validade_ano": card.get("exp_year") if isinstance(card.get("exp_year"), int) else None,
            "ativo": True,
        },
    )


def _sync_saved_card(customer: Cliente | None, transaction_data: dict[str, Any]) -> None:
    if not customer:
        return
    card = transaction_data.get("card")
    if isinstance(card, dict):
        sync_saved_card_data(customer, card)


def _pix_transaction_is_ready(payment: Pagamento, transaction_data: dict[str, Any]) -> bool:
    """A PIX is usable only after Stone returns both a transaction and QR data."""
    return bool(transaction_data.get("id") and (transaction_data.get("qr_code") or payment.pix_qr_code))


def _pix_event_data(
    *,
    payment: Pagamento,
    status: str,
    previous_status: str,
    transaction_data: dict[str, Any],
    provider_error: dict[str, str],
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "status_anterior": previous_status,
        "status_atual": status,
        "stone_order_id": payment.stone_order_id or None,
        "stone_charge_id": payment.stone_payment_id or None,
        "stone_transaction_id": payment.stone_transaction_id or None,
        "pix_qr_code_recebido": bool(transaction_data.get("qr_code")),
    }
    if provider_error:
        data["provider_error"] = provider_error
    return data


def _record_pix_events(
    *,
    payment: Pagamento,
    status: str,
    previous_status: str,
    transaction_data: dict[str, Any],
    provider_error: dict[str, str],
    event_type: str,
) -> None:
    """Audit the distinct order, PIX transaction and QR-code milestones."""
    details = _pix_event_data(
        payment=payment,
        status=status,
        previous_status=previous_status,
        transaction_data=transaction_data,
        provider_error=provider_error,
    )
    if payment.stone_payment_id and not payment.eventos.filter(tipo="cobranca_criada_stone").exists():
        record_event(
            tipo="cobranca_criada_stone",
            descricao="Cobrança criada na Stone.",
            pagamento=payment,
            dados=details,
        )

    if status == Pagamento.Status.FAILED:
        if not payment.eventos.filter(tipo="pix_falhou").exists() or previous_status != status:
            record_event(
                tipo="pix_falhou",
                descricao="Falha ao gerar a transação PIX na Stone.",
                pagamento=payment,
                dados=details,
            )
        if payment.eventos.filter(tipo="pix_gerado").exists() and not payment.eventos.filter(
            tipo="auditoria_pix_corrigida"
        ).exists():
            record_event(
                tipo="auditoria_pix_corrigida",
                descricao="Correção de auditoria: a Stone confirmou falha na transação PIX; nenhum QR Code foi gerado.",
                pagamento=payment,
                dados=details,
            )
        return

    if _pix_transaction_is_ready(payment, transaction_data):
        if event_type == "pix_criacao" and not payment.eventos.filter(tipo="pix_gerado").exists():
            record_event(
                tipo="pix_gerado",
                descricao="Transação PIX e QR Code gerados pela Stone.",
                pagamento=payment,
                dados=details,
            )
        elif previous_status != status:
            record_event(
                tipo="status_atualizado_stone",
                descricao=f"Status PIX atualizado de {previous_status} para {status} pela Stone.",
                pagamento=payment,
                dados=details,
            )
        elif event_type == "status_consultado":
            record_event(
                tipo="status_consultado",
                descricao="Status PIX consultado na Stone sem alteração.",
                pagamento=payment,
                dados=details,
            )
        return

    if event_type == "pix_criacao" or previous_status != status or not payment.eventos.filter(
        tipo="pix_aguardando_dados"
    ).exists():
        record_event(
            tipo="pix_aguardando_dados",
            descricao="Cobrança PIX criada, mas a Stone ainda não retornou transação e QR Code utilizáveis.",
            pagamento=payment,
            dados=details,
        )


def apply_stone_response(payment_id: int, response: dict[str, Any], *, event_type: str = "stone_atualizado") -> Pagamento:
    """Atomically copy the safe, provider-authoritative response into a payment."""
    charge = _pick_charge(response)
    transaction_data = _pick_transaction(charge)
    status = _status_from_response(charge, transaction_data)
    paid_at = _parse_remote_datetime(charge.get("paid_at") or transaction_data.get("paid_at"))
    response_summary = _safe_response_summary(response, charge, transaction_data)
    provider_error = provider_error_summary(transaction_data)

    with transaction.atomic():
        payment = Pagamento.objects.select_for_update().select_related("cliente").get(pk=payment_id)
        previous_status = payment.status
        if response_summary.get("order_id"):
            payment.stone_order_id = str(response_summary["order_id"])
        payment.stone_payment_id = str(charge.get("id") or payment.stone_payment_id or "")
        payment.stone_transaction_id = str(transaction_data.get("id") or payment.stone_transaction_id or "")
        payment.status = status
        payment.response_data = response_summary
        if status == Pagamento.Status.FAILED:
            payment.last_error_message = provider_error.get(
                "message", "A Stone retornou status de falha para esta transação."
            )
        else:
            payment.last_error_message = ""
        payment.submission_started_at = None
        if payment.is_pix:
            payment.pix_qr_code = str(transaction_data.get("qr_code") or payment.pix_qr_code or "")
            payment.pix_qr_code_url = str(transaction_data.get("qr_code_url") or payment.pix_qr_code_url or "")
        if status == Pagamento.Status.PAID and not payment.paid_at:
            payment.paid_at = paid_at or timezone.now()
        payment.save()
        _sync_saved_card(payment.cliente, transaction_data)
        if status == Pagamento.Status.PAID:
            reconcile_order_payment(payment, source="stone_sync")
        if payment.is_pix:
            _record_pix_events(
                payment=payment,
                status=status,
                previous_status=previous_status,
                transaction_data=transaction_data,
                provider_error=provider_error,
                event_type=event_type,
            )
            return payment
        details = {"status_anterior": previous_status, "status_atual": status}
        if event_type == "pix_gerado":
            description = "PIX gerado pela Stone."
        elif previous_status != status:
            description = f"Status atualizado de {previous_status} para {status} pela Stone."
        else:
            description = "Status consultado na Stone sem alteração."
        record_event(tipo=event_type, descricao=description, pagamento=payment, dados=details)
        return payment


def _record_stone_error(payment_id: int, error: StoneAPIError) -> None:
    """Retain a generic error; no remote body, card token or personal data."""
    with transaction.atomic():
        payment = Pagamento.objects.select_for_update().get(pk=payment_id)
        payment.last_error_message = error.user_message[:255]
        error_details = {
            "tipo_erro": type(error).__name__,
            "http_status": getattr(error, "http_status", None),
            "error_code": getattr(error, "error_code", ""),
            "error_type": getattr(error, "error_type", ""),
            "error_parameter": getattr(error, "error_parameter", ""),
            "trace_id": getattr(error, "trace_id", ""),
            "detailed_errors": getattr(error, "detailed_errors", []),
            "response_json": getattr(error, "response_json", {}),
        }
        if not payment.response_data:
            payment.response_data = {}
        payment.response_data["last_error"] = error_details

        if isinstance(error, StoneValidationError) and not payment.stone_payment_id:
            payment.status = Pagamento.Status.FAILED
            payment.submission_started_at = None
        payment.save(update_fields=["status", "last_error_message", "response_data", "submission_started_at", "updated_at"])
        record_event(
            tipo="erro_stone",
            descricao=error.user_message,
            pagamento=payment,
            dados=error_details,
        )


def reconcile_order_payment(
    payment: Pagamento,
    *,
    user=None,
    source: str = "stone",
) -> Any | None:
    """Atomically synchronize a confirmed Stone payment with the Order and Cash Register.
    Guarantees idempotency: never generates duplicate OrderPayment records.
    """
    from apps.orders.models import Order, OrderHistory, OrderPayment
    from apps.orders.services import _snapshot_receipt_on_payment
    from apps.audit.services import record_audit

    # Try resolving order if not directly linked
    if not payment.order_id and payment.referencia:
        import re
        match = re.search(r"#?([0-9]{3,})", payment.referencia)
        if match:
            matched_order = Order.objects.filter(number__endswith=match.group(1)).first()
            if matched_order:
                payment.order = matched_order
                payment.save(update_fields=["order"])

    order = payment.order
    if not order:
        return None

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        payment = Pagamento.objects.select_for_update().get(pk=payment.pk)

        # Idempotency check: if this Stone payment was already recorded in OrderPayment, skip
        existing_op = OrderPayment.objects.filter(stone_payment=payment).first()
        if existing_op:
            return order

        # Map Stone payment method to OrderPayment method
        if payment.is_pix:
            method_code = Order.PaymentMethod.PIX
            method_name = "PIX"
        else:
            method_code = Order.PaymentMethod.CREDIT_CARD
            method_name = "Cartão de Crédito"

        amount = payment.valor
        notes = f"Stone V5 ({payment.stone_payment_id or payment.stone_order_id or payment.pk})"
        actor = user or order.responsible or order.created_by

        OrderPayment.objects.create(
            order=order,
            payment_method=method_code,
            amount=amount,
            notes=notes,
            stone_payment=payment,
            recorded_by=actor,
        )

        # Soma ao que já estava pago, como o registro manual de pagamento faz. Recalcular só pelos
        # OrderPayment apagava o sinal digitado no cadastro do pedido (que não gera OrderPayment).
        # A idempotência vem do `existing_op` acima: cada cobrança Stone entra uma única vez.
        all_splits = list(order.payments.all())
        total_paid = (order.paid_amount or Decimal("0.00")) + amount
        if total_paid > order.total_amount and order.total_amount > Decimal("0.00"):
            order.paid_amount = order.total_amount
        else:
            order.paid_amount = total_paid

        # Method resolution on Order header
        distinct_methods = set(sp.payment_method for sp in all_splits)
        if len(distinct_methods) > 1:
            order.payment_method = Order.PaymentMethod.MULTIPLE
        elif distinct_methods:
            order.payment_method = list(distinct_methods)[0]

        # Transition status
        stage_change = None
        if order.paid_amount >= order.total_amount and order.total_amount > Decimal("0.00"):
            order.payment_status = Order.PaymentStatus.PAID
            order.payment_confirmed_at = payment.paid_at or timezone.now()
            order.payment_confirmed_by = actor
            _snapshot_receipt_on_payment(order, actor)

            # Auto-advance stage if in initial stages
            if order.stage in {Order.Stage.NEW, Order.Stage.AWAITING_PAYMENT}:
                prev_stage = order.stage
                order.stage = Order.Stage.PAYMENT_CONFIRMED
                order.stage_updated_at = timezone.now()
                stage_change = prev_stage
        else:
            order.payment_status = Order.PaymentStatus.PARTIAL

        order.save()
        if stage_change is not None:
            # Depois do save: o sinal do histórico marca a impressão da nota direto no banco, e um
            # order.save() posterior com o objeto em memória apagaria essa marcação.
            from apps.orders.services import record_stage_change

            record_stage_change(order, stage_change, Order.Stage.PAYMENT_CONFIRMED, actor)
            order.refresh_from_db(fields=["receipt_print_requested_at"])

        # Audit & History
        desc = f"Pagamento de R$ {amount:.2f} confirmado via Stone ({method_name}). Saldo pago: R$ {order.paid_amount:.2f} de R$ {order.total_amount:.2f}."
        OrderHistory.objects.create(
            order=order,
            user=actor,
            action="pagamento_stone_confirmado",
            description=desc,
        )
        record_audit(
            actor,
            "pagamento_stone_confirmado",
            "pedido",
            order.pk,
            after={
                "valor_adicionado": str(amount),
                "total_pago": str(order.paid_amount),
                "status_pagamento": order.payment_status,
                "stone_payment_id": payment.stone_payment_id,
                "origem": source,
            },
        )
        record_event(
            tipo="pedido_reconciliado",
            descricao=f"Pedido #{order.number} reconciliado com sucesso via Stone.",
            pagamento=payment,
            dados={"order_id": order.pk, "paid_amount": str(order.paid_amount), "status": order.payment_status},
        )
        return order


def create_payment(
    *,
    customer: Cliente,
    amount,
    reference: str,
    method: str,
    installments: int,
    idempotency_key,
    order: Any | None = None,
    card_token: str | None = None,
    saved_method: MetodoPagamento | None = None,
    service: StoneService | None = None,
) -> Pagamento:
    """Create a local payment once and submit it to Stone with that same key."""
    service = service or StoneService()
    service.require_server_credentials()
    card_account_type = ""
    if method == Pagamento.Metodo.CARTAO:
        if bool(card_token) == bool(saved_method):
            raise StoneValidationError("Informe exatamente um token de cartão ou um método salvo.")
        if saved_method and (saved_method.cliente_id != customer.pk or not saved_method.ativo):
            raise StoneValidationError("O método de pagamento salvo não pertence a este cliente ou está inativo.")
        card_account_type = service.require_card_account_type()

    now = timezone.now()
    idempotency_expires_at = now + timedelta(seconds=settings.STONE_IDEMPOTENCY_TTL_SECONDS)
    with transaction.atomic():
        payment, created = Pagamento.objects.get_or_create(
            idempotency_key=idempotency_key,
            defaults={
                "order": order,
                "cliente": customer,
                "cliente_nome": customer.nome,
                "cliente_documento": customer.cpf_cnpj or "",
                "cliente_email": customer.email or "",
                "cliente_telefone": customer.telefone or "",
                "valor": amount,
                "metodo": method,
                "parcelas": installments,
                "referencia": reference,
                "attempted_at": now,
            },
        )
        payment = Pagamento.objects.select_for_update().get(pk=payment.pk)
        if order and not payment.order_id:
            payment.order = order
            payment.save(update_fields=["order"])
        if not created:
            if payment.cliente_id != customer.pk or payment.valor != amount or payment.metodo != method:
                raise StoneValidationError("A chave de idempotência já pertence a outra cobrança.")
            if payment.stone_payment_id:
                return payment
            if payment.status == Pagamento.Status.FAILED:
                raise StoneValidationError("Esta tentativa já foi rejeitada. Gere uma nova cobrança após corrigir os dados.")
            if payment.idempotency_expires_at and payment.idempotency_expires_at <= now:
                record_event(
                    tipo="idempotencia_expirada",
                    descricao="A janela de idempotência expirou; tentativa bloqueada para evitar cobrança duplicada.",
                    pagamento=payment,
                )
                raise StoneIdempotencyExpiredError()
            if payment.submission_started_at:
                record_event(
                    tipo="tentativa_em_processamento",
                    descricao="Novo envio bloqueado enquanto a tentativa original ainda está em processamento.",
                    pagamento=payment,
                )
                raise StoneInProgressError()
            record_event(tipo="tentativa_reprocessada", descricao="Cobrança pendente reenviada com a mesma chave de idempotência.", pagamento=payment)
        else:
            record_event(tipo="pagamento_criado", descricao="Cobrança criada localmente e aguardando envio à Stone.", pagamento=payment)
        payment.attempted_at = now
        payment.submission_started_at = now
        payment.idempotency_expires_at = idempotency_expires_at
        payment.save(update_fields=["attempted_at", "submission_started_at", "idempotency_expires_at", "updated_at"])

    try:
        customer = sync_customer(customer, service=service)
        order_code = f"PFST-{payment.idempotency_key.hex}"[:52]
        if method == Pagamento.Metodo.PIX:
            response = service.create_pix_payment(
                customer=customer,
                amount=amount,
                reference=reference,
                order_code=order_code,
                idempotency_key=str(payment.idempotency_key),
            )
            return apply_stone_response(payment.pk, response, event_type="pix_criacao")
        if method == Pagamento.Metodo.CARTAO:
            card_id = saved_method.stone_payment_method_id if saved_method else None
            if card_token and card_account_type == "psp":
                wallet_card = service.create_customer_card(
                    customer=customer,
                    card_token=card_token,
                    idempotency_key=str(payment.idempotency_key),
                )
                card_id = str(wallet_card.get("id") or "")
                if not card_id:
                    raise StoneAPIError("A Stone não retornou card_id ao registrar o cartão na wallet.")
                sync_saved_card_data(customer, wallet_card)
            response = service.create_card_payment(
                customer=customer,
                amount=amount,
                reference=reference,
                order_code=order_code,
                idempotency_key=str(payment.idempotency_key),
                installments=installments,
                card_token=card_token if card_account_type == "gateway" else None,
                card_id=card_id,
            )
            return apply_stone_response(payment.pk, response, event_type="pagamento_cartao_criado")
        raise StoneValidationError("Método de pagamento não suportado.")
    except StoneAPIError as error:
        _record_stone_error(payment.pk, error)
        raise
    except Exception as exc:
        wrapped = StoneValidationError(str(exc) or "Erro ao validar dados para envio à Stone.")
        _record_stone_error(payment.pk, wrapped)
        raise wrapped from exc


def create_order_stone_payment(
    *,
    order: Any,
    amount: Decimal,
    method: str,
    installments: int = 1,
    card_token: str | None = None,
    saved_method: MetodoPagamento | None = None,
    user=None,
    service: StoneService | None = None,
) -> Pagamento:
    """Create and dispatch a Stone payment directly for an Order."""
    from apps.payments.models import Cliente
    from apps.payments.stone.services.normalizers import only_digits
    import uuid

    if amount <= Decimal("0.00"):
        raise StoneValidationError("O valor da cobrança deve ser maior que zero.")

    # Resolve or create Cliente for the order
    customer = order.cliente
    if not customer:
        digits_phone = only_digits(order.client_whatsapp)
        customer = Cliente.objects.filter(telefone__endswith=digits_phone[-8:]).first() if digits_phone else None
        if not customer:
            customer = Cliente.objects.create(
                nome=order.client_name,
                telefone=order.client_whatsapp,
            )
            order.cliente = customer
            order.save(update_fields=["cliente", "updated_at"])

    reference = f"Pedido #{order.number}"
    payment = create_payment(
        customer=customer,
        amount=amount,
        reference=reference,
        method=method,
        installments=installments,
        idempotency_key=uuid.uuid4(),
        order=order,
        card_token=card_token,
        saved_method=saved_method,
        service=service,
    )
    if not payment.order_id:
        payment.order = order
        payment.save(update_fields=["order"])

    if payment.status == Pagamento.Status.PAID:
        reconcile_order_payment(payment, user=user, source="stone_immediate")

    return payment


def active_order_pix_payment(order: Any) -> Pagamento | None:
    """Return a reusable, non-expired pending PIX charge matching the order's remaining amount."""
    remaining = getattr(order, "remaining_amount", Decimal("0.00"))
    if remaining <= Decimal("0.00"):
        return None
    expires_in = int(getattr(settings, "STONE_PIX_EXPIRES_IN", 86400) or 86400)
    usable_window = max(300, expires_in - 300)
    cutoff = timezone.now() - timedelta(seconds=usable_window)
    return (
        Pagamento.objects.filter(
            order=order,
            metodo=Pagamento.Metodo.PIX,
            status=Pagamento.Status.PENDING,
            valor=remaining,
            created_at__gte=cutoff,
        )
        .exclude(pix_qr_code="")
        .order_by("-created_at", "-pk")
        .first()
    )


def get_or_create_public_pix(
    order: Any,
    *,
    service: StoneService | None = None,
) -> tuple[Pagamento, bool]:
    """Generate or reuse a Stone PIX charge from the public quote page (idempotent)."""
    from apps.orders.models import Order, OrderHistory

    with transaction.atomic():
        order = Order.objects.select_for_update().select_related("cliente", "responsible", "created_by").get(pk=order.pk)
        if not order.client_approved_at:
            raise StoneValidationError("Aprove o orçamento antes de gerar o PIX.")
        if order.stage == Order.Stage.CANCELLED:
            raise StoneValidationError("Este pedido foi cancelado e não pode receber cobrança.")
        if order.stage == Order.Stage.DELIVERED:
            raise StoneValidationError("Este pedido já foi entregue.")
        if order.payment_status == Order.PaymentStatus.PAID or order.remaining_amount < Decimal("1.00"):
            raise StoneValidationError("Este pedido não possui saldo em aberto para pagamento.")

        existing = active_order_pix_payment(order)
        if existing:
            return existing, True

        payment = create_order_stone_payment(
            order=order,
            amount=order.remaining_amount,
            method=Pagamento.Metodo.PIX,
            user=None,
            service=service,
        )
        OrderHistory.objects.create(
            order=order,
            user=None,
            action="pix_publico_gerado",
            description=f"PIX de R$ {payment.valor:.2f} gerado pelo cliente na página do orçamento.",
        )
        return payment, False


def refresh_payment(payment: Pagamento, *, service: StoneService | None = None) -> Pagamento:
    service = service or StoneService()
    service.require_server_credentials()
    response = service.get_payment(payment.stone_payment_id)
    return apply_stone_response(payment.pk, response, event_type="status_consultado")


def process_stone_webhook(payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Idempotently process an incoming webhook notification from Stone / Pagar.me V5."""
    from apps.payments.models import StoneLogIntegracao
    from .logger import IntegrationLogger, generate_trace_id

    trace_id = generate_trace_id()
    event_id = str(payload.get("id") or "")
    event_type = str(payload.get("event") or payload.get("type") or "webhook_desconhecido")
    data = payload.get("data")
    data = data if isinstance(data, dict) else payload

    # 1. Log webhook received immediately
    IntegrationLogger.record(
        trace_id=trace_id,
        nivel="INFO",
        tipo_evento="webhook_recebido",
        mensagem=f"Webhook Stone recebido: {event_type} (ID: {event_id or 'sem_id'})",
        endpoint="/payments/stone/webhook/",
        metodo_http="POST",
        request_headers=headers or {},
        request_body=payload,
        webhook_event_id=event_id,
    )

    # 2. Idempotency verification: check if this event was already processed
    if event_id:
        already_processed = StoneLogIntegracao.objects.filter(
            webhook_event_id=event_id,
            tipo_evento="webhook_processado_sucesso",
        ).exists()
        if already_processed:
            IntegrationLogger.record(
                trace_id=trace_id,
                nivel="INFO",
                tipo_evento="webhook_ignorado_duplicado",
                mensagem=f"Webhook {event_id} ({event_type}) já processado anteriormente. Ignorando de forma idempotente.",
                endpoint="/payments/stone/webhook/",
                metodo_http="POST",
                request_headers=headers or {},
                request_body=payload,
                webhook_event_id=event_id,
            )
            return {"status": "already_processed", "event_id": event_id, "event": event_type}

    # 3. Locate local StonePagamento
    charge_id = str(data.get("id") or data.get("charge_id") or "")
    order_data = data.get("order") if isinstance(data.get("order"), dict) else {}
    order_id = str(order_data.get("id") or data.get("order_id") or "")
    order_code = str(order_data.get("code") or data.get("code") or "")
    last_tx = data.get("last_transaction") if isinstance(data.get("last_transaction"), dict) else {}
    transaction_id = str(last_tx.get("id") or "")

    # 3a. Pagamento feito por link de pagamento (order_code "PFL-..."): fluxo próprio, sempre consultando a API.
    from apps.payments import links as payment_links

    link = payment_links.localizar_por_codigo(order_code)
    if link is not None:
        result = payment_links.processar_webhook(link, data)
        IntegrationLogger.record(
            trace_id=trace_id,
            nivel="SUCCESS",
            tipo_evento="webhook_processado_sucesso",
            mensagem=f"Webhook {event_id} ({event_type}) do link {link.order_code} processado: {result.get('link_status', result.get('status'))}.",
            endpoint="/payments/stone/webhook/",
            metodo_http="POST",
            webhook_event_id=event_id,
        )
        return {"event_id": event_id, "event": event_type, **result}

    payment = None
    if charge_id:
        payment = Pagamento.objects.filter(stone_payment_id=charge_id).first()
    if not payment and order_id:
        payment = Pagamento.objects.filter(stone_order_id=order_id).first()
    if not payment and transaction_id:
        payment = Pagamento.objects.filter(stone_transaction_id=transaction_id).first()
    if not payment and order_code:
        payment = Pagamento.objects.filter(referencia__icontains=order_code).first()

    if not payment:
        IntegrationLogger.record(
            trace_id=trace_id,
            nivel="WARNING",
            tipo_evento="webhook_pagamento_nao_encontrado",
            mensagem=f"Pagamento não localizado localmente para charge_id={charge_id}, order_id={order_id}, code={order_code}",
            endpoint="/payments/stone/webhook/",
            metodo_http="POST",
            request_body=payload,
            webhook_event_id=event_id,
        )
        return {"status": "payment_not_found", "event_id": event_id, "event": event_type}

    # 4. Apply status update. O corpo do webhook não é assinado de forma documentada pela V5, então ele é
    # tratado só como aviso: o estado aplicado vem de uma consulta autenticada à API (cobrança ou pedido).
    try:
        service = StoneService()
        if payment.stone_payment_id:
            authoritative = service.get_payment(payment.stone_payment_id)
        elif payment.stone_order_id:
            authoritative = service.get_order(payment.stone_order_id)
        else:
            raise StoneAPIError("Pagamento local sem identificador Stone para confirmar o webhook.")
        updated_payment = apply_stone_response(payment.pk, authoritative, event_type=f"webhook_{event_type}")

        # If confirmed paid, reconcile order immediately
        if updated_payment.status == Pagamento.Status.PAID:
            reconcile_order_payment(updated_payment, source="stone_webhook")

        IntegrationLogger.record(
            trace_id=trace_id,
            nivel="SUCCESS",
            tipo_evento="webhook_processado_sucesso",
            mensagem=f"Webhook {event_id} ({event_type}) processado com sucesso. Status do pagamento: {updated_payment.status}.",
            endpoint="/payments/stone/webhook/",
            metodo_http="POST",
            request_body=payload,
            order_id=updated_payment.stone_order_id,
            charge_id=updated_payment.stone_payment_id,
            transaction_id=updated_payment.stone_transaction_id,
            webhook_event_id=event_id,
        )
        return {
            "status": "success",
            "event_id": event_id,
            "event": event_type,
            "payment_id": updated_payment.pk,
            "order_id": updated_payment.order_id,
            "payment_status": updated_payment.status,
        }
    except Exception as exc:
        logger.exception("Erro ao processar webhook Stone: %s", exc)
        IntegrationLogger.record(
            trace_id=trace_id,
            nivel="ERROR",
            tipo_evento="webhook_erro_processamento",
            mensagem=f"Falha ao processar webhook {event_id}: {str(exc)}",
            endpoint="/payments/stone/webhook/",
            metodo_http="POST",
            request_body=payload,
            webhook_event_id=event_id,
            error_message=str(exc),
        )
        raise
