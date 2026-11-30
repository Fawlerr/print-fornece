from __future__ import annotations

import datetime
from decimal import Decimal

from django.conf import settings
from django.db import models


def default_shirt_discount_models() -> list[str]:
    """Todos os modelos de camisa do catálogo participam por padrão."""
    from apps.orders.calculator import SHIRTS

    return list(SHIRTS.keys())


def default_business_days() -> list[int]:
    """Segunda (0) a sexta (4)."""
    return [0, 1, 2, 3, 4]


class BusinessSettings(models.Model):
    """Configurações de negócio editáveis pelo administrador (registro único, pk=1).

    Valores de regra (desconto, horário, senha, impressão) vivem aqui, no banco,
    e nunca em código. Toda leitura passa por ``BusinessSettings.load()``.
    """

    class DiscountType(models.TextChoices):
        FIXED = "fixo", "Valor fixo (R$ por camisa)"
        PERCENT = "percentual", "Percentual (% por camisa)"

    # A1 — desconto por camisa (mesmo modelo, cor e tamanho)
    shirt_discount_enabled = models.BooleanField(
        "desconto por camisa ativo",
        default=False,
        help_text="Enquanto o valor não for definido, mantenha desativado.",
    )
    shirt_discount_type = models.CharField(
        "tipo de desconto", max_length=12, choices=DiscountType.choices, default=DiscountType.FIXED
    )
    shirt_discount_value = models.DecimalField(
        "valor do desconto", max_digits=8, decimal_places=2, default=Decimal("0.00"),
        help_text="Em R$ por camisa (valor fixo) ou em % (percentual).",
    )
    shirt_discount_min_quantity = models.PositiveSmallIntegerField(
        "quantidade mínima", default=6,
        help_text="Mínimo de camisas do mesmo modelo, cor e tamanho para ganhar o desconto.",
    )
    shirt_discount_models = models.JSONField(
        "modelos participantes", default=default_shirt_discount_models, blank=True,
    )

    # A3 — horário de funcionamento (padrão: segunda a sexta, 8h às 17h)
    business_days = models.JSONField("dias de funcionamento", default=default_business_days, blank=True)
    business_open_time = models.TimeField("abre às", default=datetime.time(8, 0))
    business_close_time = models.TimeField("fecha às", default=datetime.time(17, 0))

    # A4 — impressão da nota
    auto_print_enabled = models.BooleanField(
        "impressão automática da nota ativa", default=True,
        help_text="Liga/desliga para todo o sistema. Cada computador ainda precisa ser marcado como estação de impressão.",
    )
    receipt_paper_width = models.PositiveSmallIntegerField(
        "largura do papel da nota", choices=[(80, "80 mm (térmica)"), (58, "58 mm (térmica)")], default=80,
    )

    # A5 — senha (PIN) de gerente para cancelar pedidos. Só o hash é guardado.
    cancellation_pin_hash = models.CharField("hash da senha de cancelamento", max_length=128, blank=True, default="", editable=False)
    cancellation_pin_updated_at = models.DateTimeField("senha de cancelamento alterada em", null=True, blank=True, editable=False)
    cancellation_pin_updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, editable=False,
        related_name="cancellation_pin_updates", verbose_name="senha de cancelamento alterada por",
    )

    # Link de pagamento no cartão (Pagar.me). O valor base é sempre o saldo em aberto do pedido.
    link_max_parcelas = models.PositiveSmallIntegerField("parcelas no máximo", default=6)
    link_parcelas_sem_juros = models.PositiveSmallIntegerField(
        "parcelas sem juros", default=3, help_text="Até esta quantidade o cliente paga só o saldo.",
    )
    link_parcela_minima = models.DecimalField("valor mínimo de cada parcela (R$)", max_digits=10, decimal_places=2, default=Decimal("50.00"))
    link_juros_mensal = models.DecimalField(
        "juros ao mês acima das parcelas sem juros (%)", max_digits=5, decimal_places=2, default=Decimal("2.99"),
        help_text="Tabela Price, pago pelo cliente. Use 0 para não cobrar juros.",
    )
    link_repassar_taxa = models.BooleanField(
        "repassar a taxa do cartão ao cliente", default=False,
        help_text="Desligado: o link cobra exatamente o saldo do pedido (regra aprovada).",
    )
    link_taxa_percentual = models.DecimalField("taxa repassada (%)", max_digits=5, decimal_places=2, default=Decimal("0.00"))
    link_validade_horas = models.PositiveSmallIntegerField("validade do link (horas)", default=72)
    link_mensagem_padrao = models.TextField(
        "mensagem padrão do link",
        default=(
            "PRINT FORNECE\n"
            "Olá, {cliente}. Segue o link para pagamento no cartão de crédito do pedido #{pedido}.\n\n"
            "Valor: R$ {valor}\n"
            "Parcelamento: {parcelas}\n"
            "Link válido até {validade}.\n\n"
            "{link}"
        ),
        help_text="Variáveis: {cliente}, {pedido}, {valor}, {parcelas}, {validade}, {link}. Sem emojis.",
    )

    # B1 — Nota fiscal de serviço (NFS-e) pelo Emissor Nacional. Emissão só pelo botão (nada automático).
    class FiscalEnvironment(models.TextChoices):
        HOMOLOGATION = "homologacao", "Produção Restrita (testes, sem valor fiscal)"
        PRODUCTION = "producao", "Produção (nota com valor fiscal)"

    class SimplesNacional(models.TextChoices):
        NOT_OPTING = "1", "Não optante"
        MEI = "2", "MEI"
        ME_EPP = "3", "ME/EPP (Simples Nacional)"

    class SimplesRegime(models.TextChoices):
        ALL_SN = "1", "Tributos federais e municipal pelo Simples Nacional"
        FEDERAL_SN = "2", "Federais pelo SN; ISSQN pela NFS-e"
        NONE_SN = "3", "Federais e ISSQN fora do SN"

    fiscal_enabled = models.BooleanField(
        "NFS-e ativa", default=False,
        help_text="Mostra o botão \"Emitir NFS-e\" nos cards e no detalhe. Não emite nada sozinho.",
    )
    fiscal_environment = models.CharField(
        "ambiente da NFS-e", max_length=12, choices=FiscalEnvironment.choices, default=FiscalEnvironment.HOMOLOGATION,
    )
    fiscal_cnpj = models.CharField("CNPJ do prestador (empresa)", max_length=18, blank=True, default="")
    fiscal_municipal_registration = models.CharField("inscrição municipal (IM)", max_length=15, blank=True, default="",
                                                     help_text="Deixe vazio se o município não exigir na DPS.")
    fiscal_municipality_ibge = models.CharField("código IBGE do município", max_length=7, default="2408102",
                                                help_text="Natal/RN = 2408102.")
    fiscal_simples_nacional = models.CharField("opção pelo Simples Nacional", max_length=1, choices=SimplesNacional.choices, default=SimplesNacional.ME_EPP)
    fiscal_simples_regime = models.CharField("regime de apuração no Simples", max_length=1, choices=SimplesRegime.choices, default=SimplesRegime.ALL_SN,
                                             help_text="Usado só quando a empresa é ME/EPP do Simples Nacional.")
    fiscal_special_regime = models.CharField("regime especial de tributação (regEspTrib)", max_length=1, default="0",
                                             help_text="0 = nenhum. Confirme com o contador.")
    fiscal_service_code = models.CharField("código de tributação nacional (cTribNac)", max_length=6, blank=True, default="",
                                           help_text="6 dígitos (item + subitem + desdobro da LC 116). Ex.: 130501. Peça ao contador.")
    fiscal_municipal_tax_code = models.CharField("código de tributação municipal (cTribMun)", max_length=3, blank=True, default="",
                                                 help_text="Opcional, 3 dígitos, se o município usar.")
    fiscal_nbs_code = models.CharField("código NBS", max_length=9, blank=True, default="", help_text="Opcional, 9 dígitos.")
    fiscal_iss_rate = models.DecimalField("alíquota do ISS (%)", max_digits=5, decimal_places=2, null=True, blank=True,
                                          help_text="Informe só se o contador mandar (no Simples ME/EPP costuma ser exigida).")
    fiscal_iss_withheld = models.BooleanField("ISS retido pelo tomador", default=False)
    fiscal_total_tax_sn_percent = models.DecimalField(
        "percentual aproximado de tributos do Simples (%)", max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="Opcional (pTotTribSN). Vazio = \"não informado\".",
    )
    fiscal_ibscbs_enabled = models.BooleanField("informar grupo IBS/CBS (Reforma Tributária)", default=False,
                                                help_text="Ligue quando o contador confirmar CST, classificação e indicador de operação.")
    fiscal_ibscbs_cst = models.CharField("CST do IBS/CBS", max_length=3, blank=True, default="")
    fiscal_ibscbs_class_code = models.CharField("cClassTrib do IBS/CBS", max_length=6, blank=True, default="")
    fiscal_ibscbs_operation_code = models.CharField("indicador da operação (cIndOp)", max_length=6, blank=True, default="")
    fiscal_dps_series = models.PositiveIntegerField("série da DPS", default=1, help_text="De 1 a 49999. Normalmente 1.")
    fiscal_next_dps_number = models.PositiveBigIntegerField("próximo número da DPS", default=1)
    fiscal_service_description_template = models.TextField(
        "descrição do serviço na NFS-e",
        default="Impressão DTF sob encomenda - Pedido #{pedido}",
        help_text="Variáveis: {pedido}, {cliente}. Os itens do pedido são listados logo abaixo.",
    )
    fiscal_send_to_client = models.BooleanField("enviar a NFS-e ao cliente pelo WhatsApp quando autorizada", default=True)
    updated_at = models.DateTimeField("atualizado em", auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="business_settings_updates", verbose_name="atualizado por",
    )

    class Meta:
        db_table = "pf_business_settings"
        verbose_name = "Configurações do negócio"
        verbose_name_plural = "Configurações do negócio"

    def __str__(self) -> str:
        return "Configurações do negócio"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @property
    def has_cancellation_pin(self) -> bool:
        return bool(self.cancellation_pin_hash)

    def set_cancellation_pin(self, raw_pin: str, actor=None) -> None:
        """Guarda a senha de cancelamento com hash seguro (hasher padrão do Django)."""
        from django.contrib.auth.hashers import make_password
        from django.utils import timezone

        self.cancellation_pin_hash = make_password(raw_pin)
        self.cancellation_pin_updated_at = timezone.now()
        self.cancellation_pin_updated_by = actor if getattr(actor, "is_authenticated", False) else None

    def check_cancellation_pin(self, raw_pin: str) -> bool:
        from django.contrib.auth.hashers import check_password

        if not self.cancellation_pin_hash or not raw_pin:
            return False
        return check_password(raw_pin, self.cancellation_pin_hash)

    @classmethod
    def load(cls) -> "BusinessSettings":
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj

    # ----- B1: NFS-e -----
    @property
    def fiscal_cnpj_digits(self) -> str:
        import re

        return re.sub(r"\D", "", self.fiscal_cnpj or "")

    @property
    def fiscal_is_production(self) -> bool:
        return self.fiscal_environment == self.FiscalEnvironment.PRODUCTION

    def fiscal_missing_fields(self) -> list[str]:
        """Dados fiscais obrigatórios ainda vazios (sem eles o botão de emitir mostra erro)."""
        missing = []
        if len(self.fiscal_cnpj_digits) != 14:
            missing.append("CNPJ do prestador")
        if len((self.fiscal_municipality_ibge or "").strip()) != 7:
            missing.append("código IBGE do município")
        if len((self.fiscal_service_code or "").strip()) != 6:
            missing.append("código de tributação nacional (cTribNac)")
        if self.fiscal_ibscbs_enabled and not (self.fiscal_ibscbs_cst and self.fiscal_ibscbs_class_code and self.fiscal_ibscbs_operation_code):
            missing.append("dados do IBS/CBS")
        return missing
