from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import models
from django.utils import timezone


def attachment_upload_path(instance: "OrderAttachment", filename: str) -> str:
    """Never retain a client-provided path or executable-looking physical name."""
    extension = Path(filename).suffix.lower()
    token = uuid.uuid4().hex
    return f"order_attachments/{instance.order_id or 'unassigned'}/{token}{extension}"


class Order(models.Model):
    class Shift(models.TextChoices):
        MORNING = "manha", "Manhã"
        AFTERNOON = "tarde", "Tarde"

    class PaymentStatus(models.TextChoices):
        UNPAID = "nao_pago", "Não pago"
        PARTIAL = "parcial", "Parcialmente pago"
        PAID = "pago", "Pago"

    class PaymentMethod(models.TextChoices):
        PIX = "pix", "PIX"
        CREDIT_CARD = "cartao_credito", "Cartão de Crédito"
        DEBIT_CARD = "cartao_debito", "Cartão de Débito"
        CARD = "cartao", "Cartão (Geral)"
        CASH = "dinheiro", "Dinheiro (À Vista)"
        TRANSFER = "transferencia", "Transferência"
        ON_DELIVERY = "na_retirada", "Pagamento na Retirada"
        CREDIT_BALANCE = "saldo_credito", "Saldo do Plano / Crédito"
        MULTIPLE = "multiplo", "Múltiplas Formas"
        OTHER = "outro", "Outro"

    class Priority(models.TextChoices):
        NORMAL = "normal", "Normal"
        URGENT = "urgente", "Urgente"

    class Stage(models.TextChoices):
        NEW = "novo", "Novo Pedido"
        AWAITING_PAYMENT = "aguardando_pagamento", "Aguardando Pagamento"
        PAYMENT_CONFIRMED = "pagamento_confirmado", "Pagamento Confirmado"
        PRE_PRESS = "pre_impressao", "Pré-Impressão"
        PRODUCTION = "em_producao", "Em Produção"
        READY = "pronto_retirada", "Pronto pra Retirada"
        DELIVERED = "entregue", "Entregue"
        CANCELLED = "cancelado", "Cancelado"

    number = models.CharField("número", max_length=30, unique=True)
    quote_token = models.CharField("token do orçamento", max_length=64, default=uuid.uuid4, db_index=True, editable=False)
    client_name = models.CharField("nome do cliente", max_length=150)
    client_whatsapp = models.CharField("WhatsApp do cliente", max_length=25)
    description = models.TextField("descrição", blank=True, default="")
    total_amount = models.DecimalField("valor total", max_digits=12, decimal_places=2)
    payment_status = models.CharField(max_length=15, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID)
    paid_amount = models.DecimalField("valor pago", max_digits=12, decimal_places=2, default=0)
    payment_method = models.CharField(max_length=20, choices=PaymentMethod.choices, null=True, blank=True)
    payment_confirmed_at = models.DateTimeField("pagamento confirmado em", null=True, blank=True)
    payment_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="confirmed_order_payments",
    )
    # These values are frozen when a payment becomes paid.  A receipt generated
    # later must reflect the sale, not a subsequently edited customer or amount.
    receipt_client_name = models.CharField("cliente no comprovante", max_length=150, blank=True)
    receipt_seller_name = models.CharField("vendedor no comprovante", max_length=150, blank=True)
    receipt_total_amount = models.DecimalField("total no comprovante", max_digits=12, decimal_places=2, null=True, blank=True)
    receipt_paid_amount = models.DecimalField("valor pago no comprovante", max_digits=12, decimal_places=2, null=True, blank=True)
    receipt_payment_method = models.CharField("forma de pagamento no comprovante", max_length=20, blank=True)
    receipt_generated_at = models.DateTimeField("comprovante gerado em", null=True, blank=True)
    due_at = models.DateTimeField("entrega prevista", null=True, blank=True)
    shift = models.CharField("turno de produção", max_length=10, choices=Shift.choices, default=Shift.MORNING, blank=True)
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.NORMAL)
    internal_notes = models.TextField("observações internas", blank=True)
    stage = models.CharField(max_length=30, choices=Stage.choices, default=Stage.NEW)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="responsible_orders")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_orders")
    stage_updated_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="cancelled_orders")
    cancellation_reason = models.TextField("motivo do cancelamento", blank=True, default="")
    cliente = models.ForeignKey("payments.Cliente", on_delete=models.SET_NULL, null=True, blank=True, related_name="pedidos_vinculados", verbose_name="cliente cadastrado")
    is_correction = models.BooleanField("pedido de correção / garantia", default=False)
    correction_reason = models.CharField("motivo da correção / defeito", max_length=255, blank=True, default="")
    discount_advance = models.DecimalField("abatimento / entrada já paga", max_digits=12, decimal_places=2, default=0)
    discount_reason = models.CharField("motivo do abatimento / desconto", max_length=255, blank=True, default="")
    # A6 — aprovação do orçamento pelo cliente (link do WhatsApp)
    client_approved_at = models.DateTimeField("aprovado pelo cliente em", null=True, blank=True)
    client_approved_ip = models.GenericIPAddressField("IP da aprovação", null=True, blank=True)
    client_approved_fingerprint = models.CharField("versão do orçamento aprovada", max_length=16, blank=True, default="")
    # A4 — impressão automática da nota ao entrar em "Pagamento confirmado"
    receipt_print_requested_at = models.DateTimeField("impressão da nota solicitada em", null=True, blank=True)
    receipt_auto_printed_at = models.DateTimeField("nota impressa automaticamente em", null=True, blank=True)
    notified_whatsapp = models.BooleanField("cliente avisado no WhatsApp", default=False)
    notified_whatsapp_at = models.DateTimeField("cliente avisado em", null=True, blank=True)
    notified_whatsapp_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="whatsapp_notifications_sent",
        verbose_name="cliente avisado por",
    )
    # B2 — aviso específico de "pronto para retirada" (o notified_whatsapp vale para qualquer aviso)
    class ReadyChannel(models.TextChoices):
        SYSTEM = "sistema", "WhatsApp do sistema"
        MANUAL = "manual", "WhatsApp do aparelho"
        NONE = "nenhum", "Só moveu"

    ready_notified_at = models.DateTimeField("avisado de pronto em", null=True, blank=True)
    ready_notified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ready_notifications_sent",
        verbose_name="avisado de pronto por",
    )
    ready_notified_channel = models.CharField("canal do aviso de pronto", max_length=10, choices=ReadyChannel.choices, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pf_orders"
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(fields=["stage"], name="pf_order_stage"),
            models.Index(fields=["payment_status"], name="pf_order_payment"),
            models.Index(fields=["created_at"], name="pf_order_created"),
            models.Index(fields=["responsible"], name="pf_order_responsible"),
            models.Index(fields=["due_at"], name="pf_order_due"),
            models.Index(fields=["shift"], name="pf_order_shift"),
            models.Index(fields=["stage", "due_at"], name="pf_order_stage_due"),
            models.Index(fields=["stage", "stage_updated_at"], name="pf_order_stage_move"),
            # A2: consultas por período no fechamento de caixa
            models.Index(fields=["payment_confirmed_at"], name="pf_order_paid_at"),
        ]

    def __str__(self) -> str:
        return f"{self.number} — {self.client_name}"

    @property
    def is_uv(self) -> bool:
        label = self.primary_material_label.lower()
        return "uv" in label

    @property
    def remaining_amount(self):
        return max(0, self.total_amount - self.paid_amount)

    @property
    def primary_material_label(self) -> str:
        if self.is_correction:
            return "Correção / Defeito"
        items = list(self.items.all())
        if not items:
            desc = (self.description or "").lower()
            has_uv = "uv" in desc
            has_textil = "textil" in desc or "têxtil" in desc or ("dtf" in desc and not has_uv)
            if has_uv and has_textil:
                return "DTF Têxtil + UV"
            if has_uv:
                return "DTF UV"
            if "camisa" in desc or "camiseta" in desc:
                return "Camiseta"
            return "DTF Têxtil"

        has_uv = False
        has_textil = False
        has_camisas = False
        has_service = False
        other_labels = []

        for item in items:
            mat_name_lower = (item.material_name or "").lower()
            mat_code_lower = (item.material_code or "").lower()

            if item.kind == OrderItem.Kind.PRODUCT or "camisa" in mat_code_lower or "camisa" in mat_name_lower:
                has_camisas = True
            elif "uv" in mat_code_lower or "uv" in mat_name_lower:
                has_uv = True
            elif "dtf" in mat_name_lower or "textil" in mat_code_lower or "textil" in mat_name_lower or "têxtil" in mat_name_lower:
                has_textil = True
            elif item.kind == OrderItem.Kind.SERVICE:
                has_service = True
            elif item.kind == OrderItem.Kind.MATERIAL:
                other_labels.append(item.material_name)

        labels = []
        if has_textil and has_uv:
            labels.append("DTF Têxtil + UV")
        elif has_textil:
            labels.append("DTF Têxtil")
        elif has_uv:
            labels.append("DTF UV")

        if has_camisas:
            labels.append("Camisetas")
        if has_service and not labels:
            labels.append("Serviço")
        if not labels:
            if other_labels:
                labels.append(other_labels[0])
            else:
                labels.append("DTF Têxtil")

        return " + ".join(labels)

    @property
    def is_active_stage(self) -> bool:
        return self.stage in {
            self.Stage.NEW,
            self.Stage.AWAITING_PAYMENT,
            self.Stage.PAYMENT_CONFIRMED,
            self.Stage.PRE_PRESS,
            self.Stage.PRODUCTION,
            self.Stage.READY,
        }

    @property
    def is_late(self) -> bool:
        return bool(self.due_at and self.due_at < timezone.now() and self.is_active_stage)

    @property
    def total_meters(self) -> Decimal:
        """Soma total de metros de material/DTF impressos neste pedido."""
        items = list(self.items.all()) if hasattr(self, "items") else []
        total = Decimal("0.00")
        for it in items:
            kind = getattr(it, "kind", "")
            if kind == "material" or "metro" in (getattr(it, "billing_unit", "") or "").lower():
                if getattr(it, "calculation_snapshot", None) and "film_used_m" in it.calculation_snapshot:
                    total += Decimal(str(it.calculation_snapshot["film_used_m"]))
                elif getattr(it, "billing_quantity", None):
                    total += Decimal(str(it.billing_quantity))
                elif getattr(it, "used_length_cm", None):
                    total += Decimal(str(it.used_length_cm)) / Decimal("100")
        return total

    @property
    def estimated_production_time(self) -> dict:
        from apps.business.hours import get_business_hours

        from .calculator import calculate_order_production_time
        return calculate_order_production_time(self.total_meters, start_time=self.created_at, business_hours=get_business_hours())

    @property
    def estimated_production_minutes(self) -> int:
        return self.estimated_production_time["production_minutes"]

    @property
    def estimated_production_display(self) -> str:
        return self.estimated_production_time["display"]

    @property
    def shirt_discount_total(self) -> Decimal:
        """Total de desconto por camisa do pedido (usa os itens pré-carregados quando houver)."""
        return sum((item.discount_total or Decimal("0.00") for item in self.items.all()), Decimal("0.00"))

    @property
    def primary_attachment(self) -> OrderAttachment | None:
        attachments = getattr(self, "_prefetched_objects_cache", {}).get("attachments")
        if attachments is not None:
            active = [a for a in attachments if getattr(a, "removed_at", None) is None]
            return active[0] if active else None
        return self.attachments.filter(removed_at__isnull=True).order_by("pk").first()


class OrderAttachment(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="attachments")
    original_name = models.CharField("nome original", max_length=255)
    file = models.FileField(upload_to=attachment_upload_path, blank=True)
    content_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="uploaded_order_attachments")
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="removed_order_attachments")
    removal_reason = models.TextField("motivo da remoção / cancelamento", blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pf_order_attachments"
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["order", "removed_at"], name="pf_attachment_active")]

    @property
    def is_active(self) -> bool:
        return self.removed_at is None

    def __str__(self) -> str:
        return self.original_name


class OrderItem(models.Model):
    """Historical item rows used by the calculator and the sales receipt."""

    class Kind(models.TextChoices):
        MATERIAL = "material", "Material / DTF"
        PRODUCT = "produto", "Produto / Camisa"
        SERVICE = "servico", "Serviço Extra"
        ADJUSTMENT = "ajuste", "Ajuste"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="items")
    position = models.PositiveSmallIntegerField(default=1)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.MATERIAL)
    material_code = models.CharField(max_length=60)
    material_name = models.CharField(max_length=160)
    category = models.CharField(max_length=100)
    product_color = models.CharField("cor do produto", max_length=40, blank=True)
    product_size = models.CharField("tamanho do produto", max_length=10, blank=True)
    film_width_cm = models.PositiveSmallIntegerField(null=True, blank=True)
    art_width_cm = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    art_height_cm = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    art_quantity = models.PositiveIntegerField(null=True, blank=True)
    items_per_row = models.PositiveIntegerField(null=True, blank=True)
    rows = models.PositiveIntegerField(null=True, blank=True)
    used_length_cm = models.PositiveIntegerField(null=True, blank=True)
    charged_length_cm = models.PositiveIntegerField(null=True, blank=True)
    billing_quantity = models.DecimalField(max_digits=10, decimal_places=2)
    billing_unit = models.CharField(max_length=30)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    line_total = models.DecimalField(max_digits=12, decimal_places=2)
    # Desconto por camisa (A1). Pedidos anteriores ficam com 0 — nunca são recalculados.
    discount_per_unit = models.DecimalField("desconto por unidade", max_digits=12, decimal_places=2, default=0)
    discount_total = models.DecimalField("desconto total do item", max_digits=12, decimal_places=2, default=0)
    pricing_rule = models.CharField(max_length=120)
    calculation_detail = models.CharField(max_length=255, blank=True)
    calculation_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pf_order_items"
        ordering = ["position", "pk"]
        indexes = [models.Index(fields=["order", "created_at"], name="pf_item_order_date")]

    def __str__(self) -> str:
        return f"{self.order.number} - {self.material_name}"

    def _snapshot_decimal(self, key: str) -> Decimal | None:
        raw = (self.calculation_snapshot or {}).get(key)
        if raw in (None, ""):
            return None
        try:
            return Decimal(str(raw))
        except Exception:
            return None

    @property
    def table_unit_price(self) -> Decimal | None:
        """Preço de tabela da camisa (gravado no momento da venda)."""
        return self._snapshot_decimal("table_unit_price")

    @property
    def wholesale_unit_price(self) -> Decimal | None:
        """Preço de atacado da camisa, quando a linha atingiu o atacado."""
        return self._snapshot_decimal("wholesale_unit_price")

    @property
    def price_before_discount(self) -> Decimal:
        return (self.unit_price or Decimal("0.00")) + (self.discount_per_unit or Decimal("0.00"))

    @property
    def has_shirt_discount(self) -> bool:
        return bool(self.discount_total and self.discount_total > 0)


class OrderHistory(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="history")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="order_history_entries")
    action = models.CharField(max_length=60)
    description = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pf_order_history"
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["order", "created_at"], name="pf_history_order_date")]


class OrderNote(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="notes")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="order_notes")
    text = models.TextField("texto")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pf_order_notes"
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["order", "created_at"], name="pf_note_order_date")]


class OrderStageHistory(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="stage_history")
    previous_stage = models.CharField(max_length=30, choices=Order.Stage.choices, null=True, blank=True)
    new_stage = models.CharField(max_length=30, choices=Order.Stage.choices)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="order_stage_changes")
    # B5: metros do pedido no momento do movimento (o ranking não muda se o pedido for editado depois).
    meters = models.DecimalField("metros no movimento", max_digits=10, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pf_order_stage_history"
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["order", "created_at"], name="pf_stage_order_date"),
            models.Index(fields=["new_stage", "created_at"], name="pf_stage_new_date"),
            models.Index(fields=["user", "created_at"], name="pf_stage_user_date"),
        ]


class OrderPrintLog(models.Model):
    """A4: cada impressão da nota (automática ou reimpressão), com quem, quando e onde."""

    class Source(models.TextChoices):
        AUTOMATIC = "automatica", "Impressão automática"
        REPRINT = "reimpressao", "Reimpressão"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="print_logs", verbose_name="pedido")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="receipt_prints", verbose_name="impresso por")
    source = models.CharField("origem", max_length=20, choices=Source.choices)
    device = models.CharField("dispositivo", max_length=60, blank=True)
    created_at = models.DateTimeField("impresso em", auto_now_add=True)

    class Meta:
        db_table = "pf_order_print_logs"
        ordering = ["-created_at", "-pk"]
        verbose_name = "Impressão de nota"
        verbose_name_plural = "Impressões de nota"
        indexes = [models.Index(fields=["order", "created_at"], name="pf_print_order_date")]

    def __str__(self) -> str:
        return f"{self.order.number} · {self.get_source_display()} · {self.created_at:%d/%m/%Y %H:%M}"


class OrderPayment(models.Model):
    """Representa cada parcela ou pagamento individual de um pedido (suporta pagamentos múltiplos)."""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="payments", verbose_name="pedido")
    payment_method = models.CharField("forma de pagamento", max_length=20, choices=Order.PaymentMethod.choices)
    amount = models.DecimalField("valor pago", max_digits=12, decimal_places=2)
    notes = models.CharField("observação", max_length=255, blank=True, default="")
    stone_payment = models.ForeignKey(
        "payments.StonePagamento",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="order_payments",
        verbose_name="pagamento Stone vinculado",
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="recorded_order_payments",
        verbose_name="registrado por",
    )
    created_at = models.DateTimeField("registrado em", auto_now_add=True)

    class Meta:
        db_table = "pf_order_payments"
        ordering = ["created_at", "pk"]
        verbose_name = "Pagamento do Pedido"
        verbose_name_plural = "Pagamentos do Pedido"
        indexes = [
            models.Index(fields=["order", "created_at"], name="pf_pay_order_created"),
            models.Index(fields=["payment_method"], name="pf_pay_method"),
            # A2: relatório de formas de pagamento por período
            models.Index(fields=["created_at"], name="pf_pay_created"),
        ]

    def __str__(self) -> str:
        return f"{self.order.number} - {self.get_payment_method_display()}: R$ {self.amount:.2f}"

