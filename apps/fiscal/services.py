"""B1 — regras da NFS-e. Emissão SÓ pelo botão (nada automático por etapa).

- Botão "Emitir NFS-e" em todas as colunas do Kanban menos "Novo Pedido" e nunca em cancelado
  (``NFSE_BUTTON_STAGES``), visível só com "NFS-e ativa" ligada nas Configurações.
- Um documento "vivo" por pedido e ambiente; a referência (identificador da DPS) é única, então
  reenviar nunca gera duas notas. Antes de reenviar depois de erro/timeout, consulta a DPS.
- Valor sempre ``order.total_amount`` (P1.5); pedido não pago pode emitir com confirmação (P1.4).
- Sem CPF/CNPJ válido do cliente: erro claro e nenhuma chamada ao governo (P1.7).
- Mover o card nunca depende da Sefin: tudo aqui é chamado pelos botões da NFS-e.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.audit.services import record_audit
from apps.notifications.services import notify_role, notify_user
from apps.orders.models import Order, OrderHistory
from apps.orders.services import require_order_access

from . import builder
from .models import FiscalDocument, FiscalEvent
from .nfse_xml import XmlValidationError
from .providers import get_provider
from .providers.base import AUTHORIZED, CANCELLED, ERROR, NOT_FOUND, PROCESSING, REJECTED, FiscalConfigError, ProviderResult

logger = logging.getLogger("fiscal")


def brl(value) -> str:
    from apps.notifications.whatsapp import format_money_br

    return f"R$ {format_money_br(Decimal(value or 0))}"

NFSE_BUTTON_STAGES = frozenset({
    Order.Stage.AWAITING_PAYMENT, Order.Stage.PAYMENT_CONFIRMED, Order.Stage.PRE_PRESS,
    Order.Stage.PRODUCTION, Order.Stage.READY, Order.Stage.DELIVERED,
})
RETRY_DELAYS_MIN = (1, 2, 5, 15, 30, 60, 60, 60)
MAX_ATTEMPTS = len(RETRY_DELAYS_MIN)
SEND_LEASE = timedelta(minutes=2)
CANCEL_REASON_MIN, CANCEL_REASON_MAX = 15, 255
CANCEL_REASON_CODES = {"1": "Erro na emissão", "2": "Serviço não prestado", "9": "Outros"}
CONFIG_MISSING = "Configure os dados fiscais em Configurações antes de emitir"
NOT_CONFIGURED_NOTICE = "Integração fiscal não configurada"
ST = FiscalDocument.Status


class FiscalError(ValidationError):
    def __init__(self, message: str, *, link: str = "", link_label: str = ""):
        super().__init__(message)
        self.link = link
        self.link_label = link_label


def _config():
    from apps.business.models import BusinessSettings

    return BusinessSettings.load()


def _who(actor) -> str:
    return getattr(actor, "name", "") or getattr(actor, "email", "") or "sistema"


def can_operate(user) -> bool:
    """Emitir, tentar de novo e consultar: administradores e atendimento (produção não)."""
    if not (user and user.is_authenticated and user.is_active):
        return False
    return bool(user.is_administrator or not getattr(user, "is_prepress_production_only", False))


def can_cancel(user) -> bool:
    return bool(user and user.is_authenticated and user.is_administrator)


def nfse_button_visible(order, config=None) -> bool:
    config = config or _config()
    return bool(config.fiscal_enabled and order.stage in NFSE_BUTTON_STAGES)


def latest_document(order) -> FiscalDocument | None:
    docs = list(order.fiscal_documents.all())  # usa o prefetch do Kanban/detalhe
    return max(docs, key=lambda d: (d.created_at, d.pk)) if docs else None


def edited_after_issue(order) -> dict | None:
    """P1.11: pedido alterado depois da NFS-e autorizada (só aviso; nada é reemitido)."""
    for doc in order.fiscal_documents.all():
        if doc.status != ST.AUTHORIZED:
            continue
        current = builder.service_amount(order)
        snapshot = (doc.payload_snapshot or {}).get("pedido", {})
        if current != doc.amount or snapshot.get("itens_hash") != builder.items_fingerprint(order):
            return {"document": doc, "nota": doc.amount, "pedido": current}
    return None


def _event(doc: FiscalDocument, kind: str, status: str, message: str, user=None) -> None:
    FiscalEvent.objects.create(document=doc, kind=kind, status=status, message=(message or "")[:2000], user=user)


def _touch_order(order_id: int) -> None:
    """Muda ``updated_at`` para o polling do Kanban (A6) levar o selo novo às outras telas."""
    Order.objects.filter(pk=order_id).update(updated_at=timezone.now())


def _notify_admins_once(title: str, message: str, link: str) -> None:
    from apps.notifications.models import Notification

    recent = Notification.objects.filter(title=title, created_at__gte=timezone.now() - timedelta(hours=1)).exists()
    if not recent:
        notify_role("administrador", title, message, link)


# ---------------------------------------------------------------------------
# Emissão
# ---------------------------------------------------------------------------

def check_ready(order: Order, config) -> None:
    from django.urls import reverse

    if not config.fiscal_enabled:
        raise FiscalError("A NFS-e está desligada em Configurações.")
    missing = config.fiscal_missing_fields()
    if missing:
        raise FiscalError(f"{CONFIG_MISSING}: {', '.join(missing)}.", link=reverse("business:settings") + "#nota_fiscal", link_label="Abrir Configurações")
    if order.stage == Order.Stage.CANCELLED:
        raise FiscalError("Pedido cancelado não emite NFS-e.")
    if order.stage not in NFSE_BUTTON_STAGES:
        raise FiscalError("Avance o pedido de \"Novo Pedido\" antes de emitir a NFS-e.")
    if order.is_correction:
        raise FiscalError("Pedido de correção/garantia não gera NFS-e.")
    if builder.service_amount(order) <= 0:
        raise FiscalError("Pedido com valor zero não gera NFS-e.")
    try:
        builder.taker(order)
    except builder.TakerError as exc:
        if exc.link_kind == "cliente" and order.cliente_id:
            raise FiscalError(exc.messages[0], link=reverse("payments:customer_edit", args=[order.cliente_id]) + "#dados-nfse",
                              link_label="Cadastrar CPF/CNPJ") from exc
        raise FiscalError(exc.messages[0], link=reverse("orders:edit", args=[order.pk]), link_label="Vincular cliente") from exc


@dataclass
class EmitPreview:
    amount: Decimal
    client_name: str
    document_masked: str
    unpaid: Decimal


def preview(order: Order) -> EmitPreview:
    """Dados da confirmação do botão (valor, cliente, CPF mascarado, falta pagar)."""
    from apps.payments.stone.services.normalizers import mask_document

    data = builder.taker(order)
    return EmitPreview(
        amount=builder.service_amount(order), client_name=data["xNome"],
        document_masked=f"{data['tipo']} {mask_document(data['documento'])}", unpaid=Decimal(order.remaining_amount or 0),
    )


def emit(*, order_id: int, actor, request=None) -> FiscalDocument:
    """Cria a NFS-e do pedido (botão) e envia na hora. Erros de regra viram ``FiscalError`` sem chamar a API."""
    from apps.business.models import BusinessSettings

    with transaction.atomic():
        order = Order.objects.select_for_update().select_related("cliente").get(pk=order_id)
        require_order_access(actor, order)
        if not can_operate(actor):
            raise PermissionDenied("A emissão da NFS-e é feita pelo atendimento ou por administradores.")
        config = BusinessSettings.objects.select_for_update().get(pk=BusinessSettings.load().pk)
        check_ready(order, config)
        environment = config.fiscal_environment
        live = FiscalDocument.objects.filter(order=order, doc_type="nfse", environment=environment, status__in=FiscalDocument.LIVE_STATUSES).first()
        if live:
            raise FiscalError(f"Este pedido já tem {live.badge_label} ({live.get_status_display().lower()}).")
        number = config.fiscal_next_dps_number
        config.fiscal_next_dps_number = number + 1
        config.save(update_fields=["fiscal_next_dps_number"])
        now = timezone.now()
        payload = builder.build_payload(order, config, dps=builder.DpsNumber(config.fiscal_dps_series, number), environment=environment, now=now)
        doc = FiscalDocument.objects.create(
            order=order, environment=environment, provider=get_provider(environment).name,
            reference=payload["dps"]["id"], dps_series=config.fiscal_dps_series, dps_number=number,
            amount=Decimal(payload["valores"]["vServ"]), payload_snapshot=payload, requested_by=actor,
        )
        unpaid = Decimal(order.remaining_amount or 0)
        description = f"NFS-e solicitada por {_who(actor)} ({brl(doc.amount)})."
        if unpaid > 0:
            description += f" Emitida com o pedido em aberto (falta {brl(unpaid)})."
        OrderHistory.objects.create(order=order, user=actor, action="nfse_solicitada", description=description)
        record_audit(actor, "nfse_solicitada", "pedido", order.pk, after={"dps": doc.reference, "valor": str(doc.amount), "ambiente": environment, "em_aberto": str(unpaid)}, request=request)
        _event(doc, FiscalEvent.Kind.REQUEST, doc.status, description, actor)
        _touch_order(order.pk)
    return send(document_id=doc.pk, actor=actor)


def send(*, document_id: int, actor=None) -> FiscalDocument:
    """Envia (ou reenvia) a DPS. Depois de erro/timeout, primeiro consulta se a DPS já virou nota."""
    now = timezone.now()
    with transaction.atomic():
        doc = FiscalDocument.objects.select_for_update().select_related("order").get(pk=document_id)
        if doc.status not in (ST.PENDING, ST.ERROR, ST.CANCEL_PENDING):
            return doc
        if doc.next_attempt_at and doc.next_attempt_at > now:
            return doc  # envio em andamento ("aluguel") ou aguardando a próxima tentativa
        check_first = doc.attempts > 0 or doc.status != ST.PENDING
        doc.attempts += 1
        doc.next_attempt_at = now + SEND_LEASE  # "aluguel": outro processo não envia ao mesmo tempo
        doc.save(update_fields=["attempts", "next_attempt_at", "updated_at"])
    provider = get_provider(doc.environment)
    try:
        result = None
        if check_first:
            found = provider.status(doc.reference)
            _event(doc, FiscalEvent.Kind.QUERY, found.status, found.message, actor)
            if found.status == AUTHORIZED:
                result = found
            elif found.status == ERROR:
                result = found  # sem saber se já virou nota: não reenvia agora
        if result is None:
            if doc.status == ST.CANCEL_PENDING:
                result = ProviderResult(status=CANCELLED, message="Envio interrompido: o pedido foi cancelado antes da autorização.")
            else:
                result = provider.emit(doc.payload_snapshot, reference=doc.reference)
                _event(doc, FiscalEvent.Kind.SEND, result.status, result.message, actor)
    except FiscalConfigError as exc:
        result = ProviderResult(status="config", message=str(exc))
        _event(doc, FiscalEvent.Kind.SEND, ST.ERROR, str(exc), actor)
    except XmlValidationError as exc:
        result = ProviderResult(status=REJECTED, message=str(exc))
        _event(doc, FiscalEvent.Kind.SEND, ST.REJECTED, str(exc), actor)
    return _apply(doc.pk, result, actor)


def _apply(document_id: int, result: ProviderResult, actor=None) -> FiscalDocument:
    now = timezone.now()
    after_commit = []
    with transaction.atomic():
        doc = FiscalDocument.objects.select_for_update().select_related("order").get(pk=document_id)
        was_cancel_pending = doc.status == ST.CANCEL_PENDING
        if doc.status in (ST.AUTHORIZED, ST.CANCELLED) and result.status != AUTHORIZED:
            return doc  # resposta atrasada de outro envio nunca desfaz uma nota já resolvida
        doc.last_response = result.raw or {}
        if result.status == AUTHORIZED:
            doc.status = ST.AUTHORIZED
            doc.access_key = result.access_key or doc.access_key
            doc.number = result.number or doc.number
            doc.issued_at = doc.issued_at or now
            doc.error_message = ""
            doc.next_attempt_at = None
            if result.xml:
                doc.xml_file.save(f"nfse-{doc.order.number}-{doc.number or doc.pk}.xml", ContentFile(result.xml), save=False)
            OrderHistory.objects.create(order=doc.order, user=actor, action="nfse_autorizada",
                                        description=f"NFS-e nº {doc.number or '-'} autorizada ({brl(doc.amount)}).")
            if was_cancel_pending:
                after_commit.append(lambda: _cancel_after_pending(doc.pk))
            else:
                after_commit.append(lambda: _after_authorized(doc.pk))
        elif result.status == CANCELLED and was_cancel_pending:
            doc.status = ST.CANCELLED
            doc.cancelled_at = now
            doc.error_message = result.message
            doc.next_attempt_at = None
        elif result.status == REJECTED:
            doc.status = ST.REJECTED
            doc.error_message = result.message
            doc.next_attempt_at = None
        elif result.status == "config":
            doc.status = ST.ERROR
            doc.error_message = result.message
            doc.next_attempt_at = None  # sem nova tentativa automática até alguém configurar
            after_commit.append(lambda: _notify_admins_once(NOT_CONFIGURED_NOTICE, result.message, "/configuracoes/#nota_fiscal"))
        elif result.status in (ERROR, NOT_FOUND, PROCESSING):
            if was_cancel_pending:
                doc.next_attempt_at = now + timedelta(minutes=5)
            else:
                doc.status = ST.ERROR if result.status != PROCESSING else ST.PROCESSING
                doc.error_message = result.message
                if doc.attempts >= MAX_ATTEMPTS:
                    doc.next_attempt_at = None
                    after_commit.append(lambda: _notify_admins_once(
                        "NFS-e com erro", f"Pedido {doc.order.number}: a NFS-e não saiu depois de {MAX_ATTEMPTS} tentativas.", f"/production/{doc.order_id}/"))
                else:
                    doc.next_attempt_at = now + timedelta(minutes=RETRY_DELAYS_MIN[max(0, doc.attempts - 1)])
        doc.save()
        _touch_order(doc.order_id)
        for callback in after_commit:
            transaction.on_commit(callback)
    return doc


def _after_authorized(document_id: int) -> None:
    doc = FiscalDocument.objects.select_related("order", "requested_by").get(pk=document_id)
    try:
        ensure_pdf(doc)
    except Exception:  # noqa: BLE001 — o PDF pode ser gerado depois, no download
        logger.exception("NFS-e %s: falha ao gerar o PDF", doc.pk)
    if doc.requested_by_id:
        notify_user(doc.requested_by, "NFS-e autorizada", f"{doc.order.number}: {doc.badge_label}", f"/production/{doc.order_id}/")
    if _config().fiscal_send_to_client:
        try:
            send_to_client(document_id=doc.pk, actor=doc.requested_by, automatic=True)
        except Exception:  # noqa: BLE001 — envio ao cliente nunca desfaz a nota
            logger.exception("NFS-e %s: falha ao enviar ao cliente", doc.pk)


def ensure_pdf(doc: FiscalDocument) -> bytes:
    """PDF do ADN quando disponível; senão, o DANFSe simplificado gerado pelo sistema."""
    if doc.pdf_file:
        with doc.pdf_file.open("rb") as handle:
            return handle.read()
    content = b""
    if doc.access_key:
        content = get_provider(doc.environment).download(doc.access_key, "pdf")
    if not content:
        from . import danfse

        content = danfse.render(doc)
    doc.pdf_file.save(f"nfse-{doc.order.number}-{doc.number or doc.pk}.pdf", ContentFile(content), save=False)
    FiscalDocument.objects.filter(pk=doc.pk).update(pdf_file=doc.pdf_file.name)
    return content


# ---------------------------------------------------------------------------
# Ações do detalhe: consultar, tentar de novo, cancelar, enviar ao cliente
# ---------------------------------------------------------------------------

def _document_for(actor, document_id: int) -> FiscalDocument:
    doc = FiscalDocument.objects.select_related("order").get(pk=document_id)
    require_order_access(actor, doc.order)
    return doc


def refresh(*, document_id: int, actor) -> FiscalDocument:
    doc = _document_for(actor, document_id)
    if not can_operate(actor):
        raise PermissionDenied
    if doc.status == ST.PROCESSING:
        return _refresh_processing(doc, actor)
    if doc.status in (ST.PENDING, ST.ERROR, ST.CANCEL_PENDING):
        FiscalDocument.objects.filter(pk=doc.pk).update(next_attempt_at=None)
        return send(document_id=doc.pk, actor=actor)
    return doc


def _refresh_processing(doc: FiscalDocument, actor) -> FiscalDocument:
    result = get_provider(doc.environment).status(doc.reference)
    _event(doc, FiscalEvent.Kind.QUERY, result.status, result.message, actor)
    return _apply(doc.pk, result, actor)


def retry(*, document_id: int, actor, request=None) -> FiscalDocument:
    """"Tentar de novo": erro → reenvia a mesma DPS (com consulta antes); rejeitada → nova DPS."""
    doc = _document_for(actor, document_id)
    if not can_operate(actor):
        raise PermissionDenied
    if doc.status == ST.ERROR:
        FiscalDocument.objects.filter(pk=doc.pk).update(next_attempt_at=None)
        return send(document_id=doc.pk, actor=actor)
    if doc.status == ST.REJECTED:
        return emit(order_id=doc.order_id, actor=actor, request=request)
    raise FiscalError("Só NFS-e com erro ou rejeitada pode ser enviada de novo.")


def cancel(*, document_id: int, actor, reason: str, reason_code: str = "1", request=None) -> FiscalDocument:
    if not can_cancel(actor):
        raise PermissionDenied("Somente administradores podem cancelar a NFS-e.")
    reason = " ".join((reason or "").split())
    if not CANCEL_REASON_MIN <= len(reason) <= CANCEL_REASON_MAX:
        raise FiscalError(f"Explique o motivo do cancelamento da NFS-e ({CANCEL_REASON_MIN} a {CANCEL_REASON_MAX} caracteres).")
    if reason_code not in CANCEL_REASON_CODES:
        reason_code = "9"
    with transaction.atomic():
        doc = FiscalDocument.objects.select_for_update().select_related("order").get(pk=document_id)
        require_order_access(actor, doc.order)
        if doc.status in (ST.PENDING, ST.ERROR, ST.PROCESSING):
            doc.status = ST.CANCEL_PENDING
            doc.cancel_reason, doc.cancelled_by = reason, actor
            doc.payload_snapshot = {**doc.payload_snapshot, "cancelamento": {"cMotivo": reason_code}}
            doc.save()
            _event(doc, FiscalEvent.Kind.CANCEL, doc.status, "Cancelamento pedido antes da autorização.", actor)
            _touch_order(doc.order_id)
            return doc
        if doc.status != ST.AUTHORIZED:
            raise FiscalError("Só NFS-e autorizada pode ser cancelada.")
    result = get_provider(doc.environment).cancel(doc.access_key, reason_code=reason_code, reason=reason, payload=doc.payload_snapshot)
    _event(doc, FiscalEvent.Kind.CANCEL, result.status, result.message, actor)
    if result.status != CANCELLED:
        raise FiscalError(result.message + " Se o prazo de cancelamento do município já passou, procure o contador.")
    with transaction.atomic():
        doc = FiscalDocument.objects.select_for_update().select_related("order").get(pk=doc.pk)
        doc.status = ST.CANCELLED
        doc.cancelled_at, doc.cancelled_by, doc.cancel_reason = timezone.now(), actor, reason
        doc.save()
        OrderHistory.objects.create(order=doc.order, user=actor, action="nfse_cancelada",
                                    description=f"NFS-e nº {doc.number} cancelada por {_who(actor)}. Motivo: {reason}")
        record_audit(actor, "nfse_cancelada", "pedido", doc.order_id, before={"nfse": doc.number, "situacao": "autorizada"},
                     after={"situacao": "cancelada", "motivo": reason, "codigo": reason_code}, request=request)
        _touch_order(doc.order_id)
    return doc


def _cancel_after_pending(document_id: int) -> None:
    """A nota saiu depois que o pedido foi cancelado: cancela automaticamente com o motivo guardado."""
    doc = FiscalDocument.objects.select_related("order", "cancelled_by").get(pk=document_id)
    actor = doc.cancelled_by
    code = (doc.payload_snapshot or {}).get("cancelamento", {}).get("cMotivo", "2")
    if actor is None or not doc.cancel_reason:
        return
    try:
        cancel(document_id=doc.pk, actor=actor, reason=doc.cancel_reason, reason_code=code)
    except (ValidationError, PermissionDenied) as exc:
        _notify_admins_once("NFS-e precisa ser cancelada", f"Pedido {doc.order.number}: {exc}", f"/production/{doc.order_id}/")


def cancel_for_cancelled_order(order: Order, actor, reason: str) -> list[str]:
    """B3 + B1: o pedido foi cancelado com o checkbox "cancelar a NFS-e também" marcado."""
    warnings = []
    for doc in FiscalDocument.objects.filter(order=order, status__in=FiscalDocument.LIVE_STATUSES):
        label = doc.badge_label
        if not can_cancel(actor):
            warnings.append(f"A {label} continua valendo: um administrador precisa cancelá-la.")
            continue
        text = reason if len(reason) >= CANCEL_REASON_MIN else f"Pedido cancelado: {reason}"
        try:
            cancel(document_id=doc.pk, actor=actor, reason=text[:CANCEL_REASON_MAX], reason_code="2")
        except (ValidationError, PermissionDenied) as exc:
            message = exc.messages[0] if isinstance(exc, ValidationError) else str(exc)
            warnings.append(f"A {label} não foi cancelada: {message}")
            OrderHistory.objects.create(order=order, user=actor, action="nfse_cancelamento_pendente", description=f"Pendência: {label} não cancelada ({message}).")
    return warnings


def public_pdf_url(doc: FiscalDocument, host: str) -> str:
    from django.urls import reverse

    return f"{host}{reverse('fiscal:public_pdf', args=[doc.public_token])}" if host else ""


def client_message(doc: FiscalDocument, link: str = "") -> str:
    text = f"PRINT FORNECE\nSegue a NFS-e nº {doc.number} do pedido #{doc.order.number} ({brl(doc.amount)})."
    if doc.is_homologation:
        text += "\nAmbiente de testes: sem valor fiscal."
    if link:
        text += f"\n\nBaixe o PDF: {link}"
    return text


def send_to_client(*, document_id: int, actor, host: str = "", automatic: bool = False) -> dict:
    """Envia o PDF da NFS-e pelo WhatsApp do sistema; se não der, devolve o link wa.me (P1.8)."""
    import urllib.parse

    from apps.notifications.whatsapp import format_whatsapp_phone

    doc = FiscalDocument.objects.select_related("order").get(pk=document_id)
    if not automatic:
        require_order_access(actor, doc.order)
    if doc.status != ST.AUTHORIZED:
        raise FiscalError("Só NFS-e autorizada pode ser enviada ao cliente.")
    order = doc.order
    link = public_pdf_url(doc, host)
    phone = format_whatsapp_phone(order.client_whatsapp)
    fallback = f"https://wa.me/{phone}?text={urllib.parse.quote(client_message(doc, link))}" if phone and link else ""
    error = ""
    try:
        from apps.whatsapp import services as chat
        from apps.whatsapp.models import Mensagem

        conversa = chat.conversa_do_pedido(order, actor)
        if conversa is None:
            raise chat.ChatErro("WhatsApp do sistema não configurado para este pedido.")
        pdf = ensure_pdf(doc)
        caption = f"PRINT FORNECE - NFS-e nº {doc.number} do pedido #{order.number}"
        msg = chat.enviar_midia(conversa, chat.Arquivo(pdf, f"NFS-e-{doc.number or doc.pk}.pdf", "application/pdf"),
                                legenda=caption, usuario=actor, pedido=order, forcar_documento=True)
        if msg.status == Mensagem.Status.FALHOU:
            error = msg.erro or "O WhatsApp não aceitou o arquivo."
    except Exception as exc:  # noqa: BLE001 — chat ausente ou provedor fora: cai no wa.me
        error = str(exc) or "WhatsApp do sistema indisponível."
    if error:
        _event(doc, FiscalEvent.Kind.CLIENT, "falhou", error, actor)
        return {"sent": False, "fallback_url": fallback, "message": "A NFS-e não foi enviada pelo WhatsApp do sistema."}
    now = timezone.now()
    FiscalDocument.objects.filter(pk=doc.pk).update(sent_to_client_at=now)
    OrderHistory.objects.create(order=order, user=actor, action="nfse_enviada_cliente",
                                description=f"NFS-e nº {doc.number} enviada ao cliente pelo WhatsApp do sistema.")
    _event(doc, FiscalEvent.Kind.CLIENT, "enviada", "PDF enviado pelo WhatsApp do sistema.", actor)
    _touch_order(order.pk)
    return {"sent": True, "fallback_url": "", "message": "NFS-e enviada ao cliente pelo WhatsApp."}


def process_pending(*, limit: int = 50) -> dict[str, int]:
    """Comando ``consultar_nfse_pendentes``: reenvia/consulta o que ficou pendente. Seguro em paralelo."""
    now = timezone.now()
    counts = {"verificadas": 0, "autorizadas": 0}
    ids = list(
        FiscalDocument.objects.filter(status__in=[ST.PENDING, ST.ERROR, ST.PROCESSING, ST.CANCEL_PENDING], next_attempt_at__isnull=False, next_attempt_at__lte=now)
        .order_by("next_attempt_at").values_list("pk", flat=True)[:limit]
    )
    ids += list(
        FiscalDocument.objects.filter(status=ST.PENDING, next_attempt_at__isnull=True, created_at__lte=now - SEND_LEASE)
        .values_list("pk", flat=True)[:limit]
    )
    for pk in dict.fromkeys(ids):
        doc = FiscalDocument.objects.get(pk=pk)
        doc = _refresh_processing(doc, None) if doc.status == ST.PROCESSING else send(document_id=pk, actor=None)
        counts["verificadas"] += 1
        counts["autorizadas"] += int(doc.status == ST.AUTHORIZED)
    return counts
