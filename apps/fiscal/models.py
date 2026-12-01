"""B1 — NFS-e emitida pelo Emissor Nacional (Sefin Nacional), sempre por botão.

Um pedido pode ter vários documentos ao longo do tempo (tentativa rejeitada, nota cancelada e
reemitida...), mas no máximo UM documento "vivo" por tipo e ambiente. Isso é garantido no serviço
com o pedido travado (MariaDB não tem índice único parcial).
"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models


def fiscal_storage():
    """Arquivos da NFS-e ficam fora de MEDIA_ROOT: só saem por view com login (ou token não adivinhável)."""
    return FileSystemStorage(location=str(settings.FISCAL_MEDIA_ROOT))


def _upload_to(instance, filename):
    return f"{instance.created_at:%Y/%m}/{filename}" if instance.created_at else f"novos/{filename}"


class FiscalDocument(models.Model):
    class DocType(models.TextChoices):
        NFSE = "nfse", "NFS-e"

    class Status(models.TextChoices):
        PENDING = "pendente", "Enviando"
        PROCESSING = "processando", "Processando"
        AUTHORIZED = "autorizada", "Autorizada"
        REJECTED = "rejeitada", "Rejeitada"
        ERROR = "erro", "Erro"
        CANCEL_PENDING = "cancelamento_pendente", "Cancelamento pendente"
        CANCELLED = "cancelada", "Cancelada"

    class Environment(models.TextChoices):
        HOMOLOGATION = "homologacao", "Produção Restrita (sem valor fiscal)"
        PRODUCTION = "producao", "Produção"

    class Trigger(models.TextChoices):
        MANUAL = "manual", "Botão"

    LIVE_STATUSES = (Status.PENDING, Status.PROCESSING, Status.AUTHORIZED, Status.CANCEL_PENDING)
    RETRYABLE_STATUSES = (Status.REJECTED, Status.ERROR)

    order = models.ForeignKey("orders.Order", on_delete=models.PROTECT, related_name="fiscal_documents", verbose_name="pedido")
    doc_type = models.CharField("tipo", max_length=8, choices=DocType.choices, default=DocType.NFSE)
    status = models.CharField("situação", max_length=24, choices=Status.choices, default=Status.PENDING)
    environment = models.CharField("ambiente", max_length=12, choices=Environment.choices)
    provider = models.CharField("emissor", max_length=30)
    reference = models.CharField("identificador da DPS", max_length=60, unique=True)
    trigger = models.CharField("origem", max_length=12, choices=Trigger.choices, default=Trigger.MANUAL)
    dps_series = models.PositiveIntegerField("série da DPS")
    dps_number = models.PositiveBigIntegerField("número da DPS")
    number = models.CharField("número da NFS-e", max_length=20, blank=True, default="")
    access_key = models.CharField("chave de acesso", max_length=50, blank=True, default="", db_index=True)
    verification_code = models.CharField("código de verificação", max_length=60, blank=True, default="")
    amount = models.DecimalField("valor da nota", max_digits=12, decimal_places=2)
    payload_snapshot = models.JSONField("dados enviados (sem segredos)", default=dict, blank=True)
    last_response = models.JSONField("última resposta do emissor (resumo)", default=dict, blank=True)
    error_message = models.TextField("último erro", blank=True, default="")
    attempts = models.PositiveSmallIntegerField("tentativas de envio", default=0)
    next_attempt_at = models.DateTimeField("próxima tentativa", null=True, blank=True)
    pdf_file = models.FileField("PDF (DANFSe)", storage=fiscal_storage, upload_to=_upload_to, blank=True)
    xml_file = models.FileField("XML autorizado", storage=fiscal_storage, upload_to=_upload_to, blank=True)
    public_token = models.UUIDField("token do link público do PDF", default=uuid.uuid4, unique=True, editable=False)
    issued_at = models.DateTimeField("autorizada em", null=True, blank=True)
    cancelled_at = models.DateTimeField("cancelada em", null=True, blank=True)
    cancel_reason = models.TextField("motivo do cancelamento", blank=True, default="")
    sent_to_client_at = models.DateTimeField("enviada ao cliente em", null=True, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pf_fiscal_documents"
        ordering = ["-created_at", "-pk"]
        verbose_name = "NFS-e"
        verbose_name_plural = "NFS-e"
        indexes = [
            models.Index(fields=["order", "doc_type"], name="pf_fiscal_order_type"),
            models.Index(fields=["status", "next_attempt_at"], name="pf_fiscal_status_next"),
            models.Index(fields=["status", "issued_at"], name="pf_fiscal_status_issued"),
        ]

    def __str__(self) -> str:
        return f"NFS-e {self.number or self.reference} ({self.get_status_display()})"

    @property
    def is_live(self) -> bool:
        return self.status in self.LIVE_STATUSES

    @property
    def is_homologation(self) -> bool:
        return self.environment == self.Environment.HOMOLOGATION

    @property
    def badge_label(self) -> str:
        if self.status == self.Status.AUTHORIZED:
            return f"NFS-e nº {self.number}" if self.number else "NFS-e autorizada"
        if self.status in (self.Status.PENDING, self.Status.PROCESSING):
            return "NFS-e emitindo…"
        if self.status in self.RETRYABLE_STATUSES:
            return "NFS-e com erro"
        if self.status == self.Status.CANCEL_PENDING:
            return "NFS-e cancelando…"
        return "NFS-e cancelada"


class FiscalEvent(models.Model):
    """Cada chamada ao emissor (ou ação da equipe) — para suporte e auditoria. Nunca guarda certificado/senha."""

    class Kind(models.TextChoices):
        REQUEST = "solicitacao", "Solicitação"
        SEND = "envio", "Envio"
        QUERY = "consulta", "Consulta"
        CANCEL = "cancelamento", "Cancelamento"
        DOWNLOAD = "download", "Download"
        CLIENT = "cliente", "Envio ao cliente"

    document = models.ForeignKey(FiscalDocument, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=14, choices=Kind.choices)
    status = models.CharField(max_length=24, blank=True, default="")
    message = models.TextField(blank=True, default="")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pf_fiscal_events"
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.status}"
