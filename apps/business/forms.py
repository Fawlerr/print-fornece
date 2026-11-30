from __future__ import annotations

from decimal import Decimal

from django import forms

from apps.orders.calculator import SHIRTS

from .hours import WEEKDAY_CHOICES
from .models import BusinessSettings


class BusinessHoursSettingsForm(forms.ModelForm):
    business_days = forms.TypedMultipleChoiceField(
        label="Dias de funcionamento",
        coerce=int,
        widget=forms.CheckboxSelectMultiple,
        choices=WEEKDAY_CHOICES,
    )

    class Meta:
        model = BusinessSettings
        fields = ["business_days", "business_open_time", "business_close_time"]
        widgets = {
            "business_open_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "business_close_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        }

    def clean(self):
        cleaned = super().clean()
        opens, closes = cleaned.get("business_open_time"), cleaned.get("business_close_time")
        if opens and closes and opens >= closes:
            self.add_error("business_close_time", "O horário de fechamento deve ser depois da abertura.")
        if not cleaned.get("business_days"):
            self.add_error("business_days", "Escolha ao menos um dia de funcionamento.")
        return cleaned


class CancellationPinForm(forms.Form):
    """Define/troca a senha de gerente para cancelar pedidos (nunca mostra a atual)."""

    new_pin = forms.CharField(
        label="Nova senha de cancelamento",
        min_length=4,
        max_length=32,
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "inputmode": "numeric"}),
        help_text="De 4 a 32 caracteres. Pode ser só números (PIN).",
    )
    confirm_pin = forms.CharField(
        label="Repita a nova senha",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "inputmode": "numeric"}),
    )

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("new_pin") and cleaned.get("new_pin") != cleaned.get("confirm_pin"):
            self.add_error("confirm_pin", "As senhas não conferem.")
        return cleaned

    def save(self, commit=True):
        self.instance.set_cancellation_pin(self.cleaned_data["new_pin"])
        return self.instance


class PaymentLinkSettingsForm(forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = [
            "link_max_parcelas", "link_parcelas_sem_juros", "link_parcela_minima", "link_juros_mensal",
            "link_repassar_taxa", "link_taxa_percentual", "link_validade_horas", "link_mensagem_padrao",
        ]
        widgets = {"link_mensagem_padrao": forms.Textarea(attrs={"rows": 8})}

    def clean(self):
        cleaned = super().clean()
        maximo = cleaned.get("link_max_parcelas")
        sem_juros = cleaned.get("link_parcelas_sem_juros")
        if maximo is not None and not 1 <= maximo <= 12:
            self.add_error("link_max_parcelas", "Use de 1 a 12 parcelas.")
        if maximo and sem_juros is not None and not 1 <= sem_juros <= maximo:
            self.add_error("link_parcelas_sem_juros", "Deve ficar entre 1 e o máximo de parcelas.")
        for campo, teto in (("link_juros_mensal", Decimal("15")), ("link_taxa_percentual", Decimal("20"))):
            valor = cleaned.get(campo)
            if valor is not None and not Decimal("0") <= valor <= teto:
                self.add_error(campo, f"Use um valor entre 0 e {teto}%.")
        if (cleaned.get("link_parcela_minima") or Decimal("0")) < Decimal("1"):
            self.add_error("link_parcela_minima", "A parcela mínima deve ser de pelo menos R$ 1,00.")
        horas = cleaned.get("link_validade_horas")
        if horas is not None and not 1 <= horas <= 720:
            self.add_error("link_validade_horas", "Use de 1 a 720 horas (30 dias).")
        mensagem = cleaned.get("link_mensagem_padrao") or ""
        if "{link}" not in mensagem:
            self.add_error("link_mensagem_padrao", "A mensagem precisa conter {link}.")
        else:
            try:
                mensagem.format(cliente="", pedido="", valor="", parcelas="", validade="", link="")
            except (KeyError, IndexError, ValueError):
                self.add_error("link_mensagem_padrao", "Use apenas as variáveis {cliente}, {pedido}, {valor}, {parcelas}, {validade} e {link}.")
        return cleaned


class ReceiptPrintSettingsForm(forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = ["auto_print_enabled", "receipt_paper_width"]


class ShirtDiscountSettingsForm(forms.ModelForm):
    shirt_discount_models = forms.MultipleChoiceField(
        label="Modelos participantes",
        required=False,
        widget=forms.CheckboxSelectMultiple,
        choices=[(code, shirt.name) for code, shirt in SHIRTS.items()],
    )

    class Meta:
        model = BusinessSettings
        fields = [
            "shirt_discount_enabled",
            "shirt_discount_type",
            "shirt_discount_value",
            "shirt_discount_min_quantity",
            "shirt_discount_models",
        ]
        widgets = {
            "shirt_discount_value": forms.NumberInput(attrs={"inputmode": "decimal", "step": "0.01", "min": "0"}),
            "shirt_discount_min_quantity": forms.NumberInput(attrs={"inputmode": "numeric", "min": "2", "step": "1"}),
        }

    def clean_shirt_discount_min_quantity(self):
        value = self.cleaned_data["shirt_discount_min_quantity"]
        if value < 2:
            raise forms.ValidationError("A quantidade mínima deve ser de pelo menos 2 camisas.")
        return value

    def clean(self):
        cleaned = super().clean()
        enabled = cleaned.get("shirt_discount_enabled")
        value = cleaned.get("shirt_discount_value") or Decimal("0")
        kind = cleaned.get("shirt_discount_type")
        if value < 0:
            self.add_error("shirt_discount_value", "O desconto não pode ser negativo.")
        if kind == BusinessSettings.DiscountType.PERCENT and value > 100:
            self.add_error("shirt_discount_value", "O percentual deve ficar entre 0 e 100.")
        if enabled and value <= 0:
            self.add_error("shirt_discount_value", "Defina o valor do desconto antes de ativá-lo.")
        if enabled and not cleaned.get("shirt_discount_models"):
            self.add_error("shirt_discount_models", "Escolha ao menos um modelo de camisa.")
        return cleaned


class FiscalSettingsForm(forms.ModelForm):
    """B1 — Nota fiscal (NFS-e). Os códigos e alíquotas são preenchidos com o contador."""

    class Meta:
        model = BusinessSettings
        fields = [
            "fiscal_enabled", "fiscal_environment", "fiscal_cnpj", "fiscal_municipal_registration", "fiscal_municipality_ibge",
            "fiscal_simples_nacional", "fiscal_simples_regime", "fiscal_special_regime",
            "fiscal_service_code", "fiscal_municipal_tax_code", "fiscal_nbs_code", "fiscal_iss_rate", "fiscal_iss_withheld",
            "fiscal_total_tax_sn_percent", "fiscal_ibscbs_enabled", "fiscal_ibscbs_cst", "fiscal_ibscbs_class_code",
            "fiscal_ibscbs_operation_code", "fiscal_dps_series", "fiscal_next_dps_number",
            "fiscal_service_description_template", "fiscal_send_to_client",
        ]
        widgets = {"fiscal_service_description_template": forms.Textarea(attrs={"rows": 3})}

    def clean_fiscal_cnpj(self):
        from apps.payments.stone.services.normalizers import is_valid_cnpj, only_digits

        value = only_digits(self.cleaned_data.get("fiscal_cnpj"))
        if value and not is_valid_cnpj(value):
            raise forms.ValidationError("CNPJ inválido.")
        return value

    def _digits(self, name: str, size: int, label: str) -> str:
        value = (self.cleaned_data.get(name) or "").strip()
        if value and (not value.isdigit() or len(value) != size):
            raise forms.ValidationError(f"{label} tem {size} dígitos.")
        return value

    def clean_fiscal_municipality_ibge(self):
        return self._digits("fiscal_municipality_ibge", 7, "O código IBGE")

    def clean_fiscal_service_code(self):
        return self._digits("fiscal_service_code", 6, "O código de tributação nacional")

    def clean_fiscal_municipal_tax_code(self):
        return self._digits("fiscal_municipal_tax_code", 3, "O código de tributação municipal")

    def clean_fiscal_nbs_code(self):
        return self._digits("fiscal_nbs_code", 9, "O código NBS")

    def clean_fiscal_special_regime(self):
        value = (self.cleaned_data.get("fiscal_special_regime") or "0").strip()
        if value not in {"0", "1", "2", "3", "4", "5", "6", "9"}:
            raise forms.ValidationError("Use o código do regime especial informado pelo contador (0 = nenhum).")
        return value

    def clean(self):
        cleaned = super().clean()
        rate = cleaned.get("fiscal_iss_rate")
        if rate is not None and not Decimal("0") < rate < Decimal("10"):
            self.add_error("fiscal_iss_rate", "Use uma alíquota entre 0,01% e 9,99% (ou deixe vazio).")
        series = cleaned.get("fiscal_dps_series")
        if series is not None and not 1 <= series <= 49999:
            self.add_error("fiscal_dps_series", "A série vai de 1 a 49999.")
        if cleaned.get("fiscal_next_dps_number") is not None and cleaned["fiscal_next_dps_number"] < 1:
            self.add_error("fiscal_next_dps_number", "O número começa em 1.")
        template = cleaned.get("fiscal_service_description_template") or ""
        try:
            template.format(pedido="", cliente="")
        except (KeyError, IndexError, ValueError):
            self.add_error("fiscal_service_description_template", "Use apenas as variáveis {pedido} e {cliente}.")
        if cleaned.get("fiscal_enabled"):
            from .models import BusinessSettings as BS

            probe = BS(**{k: v for k, v in cleaned.items() if k.startswith("fiscal_")})
            missing = probe.fiscal_missing_fields()
            if missing:
                self.add_error("fiscal_enabled", "Para ligar a NFS-e, preencha: " + ", ".join(missing) + ".")
        return cleaned
