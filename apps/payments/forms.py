from __future__ import annotations

from decimal import Decimal
from django import forms
from .models import Cliente, ClienteArquivo


class BrazilianMoneyField(forms.DecimalField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("max_digits", 12)
        kwargs.setdefault("decimal_places", 2)
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        if value is None:
            return None
        if isinstance(value, (int, float, Decimal)):
            return Decimal(str(value))
        val_str = str(value).strip().replace("R$", "").replace(" ", "")
        if not val_str:
            return None
        if "," in val_str:
            val_str = val_str.replace(".", "").replace(",", ".")
        return super().to_python(val_str)


class BrazilianDecimalField(forms.DecimalField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("max_digits", 12)
        kwargs.setdefault("decimal_places", 2)
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        if value is None:
            return None
        if isinstance(value, (int, float, Decimal)):
            return Decimal(str(value))
        val_str = str(value).strip().replace(" ", "")
        if not val_str:
            return None
        if "," in val_str:
            val_str = val_str.replace(".", "").replace(",", ".")
        return super().to_python(val_str)


class ClienteForm(forms.ModelForm):
    preco_especial_metro = BrazilianMoneyField(label="Preço especial DTF Têxtil/metro (R$)", required=False, help_text="Deixe em branco para usar o preço padrão da tabela.")
    preco_especial_dtf_uv = BrazilianMoneyField(label="Preço especial DTF UV/metro (R$)", required=False, help_text="Deixe em branco para usar o preço padrão da tabela.")
    saldo_credito = BrazilianMoneyField(label="Saldo em conta / créditos (R$)", required=False, initial=Decimal("0.00"))
    metros_saldo = BrazilianDecimalField(label="Saldo em metros (Plano de Volume)", max_digits=10, decimal_places=2, required=False, initial=Decimal("0.00"), help_text="Metros disponíveis no pacote contratado.")

    class Meta:
        model = Cliente
        fields = [
            "nome", "telefone", "cpf_cnpj", "email", "preco_especial_metro", "preco_especial_dtf_uv", "saldo_credito", "metros_saldo", "observacoes",
            "razao_social", "inscricao_estadual", "inscricao_municipal", "cep", "logradouro", "numero", "complemento", "bairro", "cidade", "uf", "codigo_ibge",
        ]
        labels = {
            "nome": "Nome do Cliente / Empresa",
            "telefone": "WhatsApp / Telefone",
            "cpf_cnpj": "CPF ou CNPJ",
            "email": "E-mail",
            "observacoes": "Observações / Instruções",
        }
        widgets = {
            "telefone": forms.TextInput(attrs={"data-whatsapp": "", "type": "tel", "inputmode": "tel", "autocomplete": "tel"}),
            "observacoes": forms.Textarea(attrs={"rows": 3}),
            "cep": forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "postal-code"}),
            "codigo_ibge": forms.TextInput(attrs={"inputmode": "numeric"}),
        }

    # B1: CPF/CNPJ continua opcional, mas quando informado precisa ser válido (é o que vai na NFS-e).
    def clean_cpf_cnpj(self):
        from apps.payments.stone.services.normalizers import validate_document

        value = (self.cleaned_data.get("cpf_cnpj") or "").strip()
        if not value:
            return None
        validate_document(value)
        return value

    def clean_uf(self):
        return (self.cleaned_data.get("uf") or "").strip().upper()

    def clean_codigo_ibge(self):
        value = (self.cleaned_data.get("codigo_ibge") or "").strip()
        if value and (not value.isdigit() or len(value) != 7):
            raise forms.ValidationError("O código IBGE tem 7 dígitos (Natal/RN = 2408102).")
        return value


class ClienteArquivoForm(forms.ModelForm):
    class Meta:
        model = ClienteArquivo
        fields = ["nome", "arquivo"]
        labels = {
            "nome": "Nome / Identificação da Arte",
            "arquivo": "Arquivo (PDF, PNG, TIFF, CDR, AI, PSD, ZIP)",
        }


class AdicionarCreditoForm(forms.Form):
    tipo_pacote = forms.ChoiceField(
        label="Opção de Recarga / Pacote",
        choices=[
            ("pacote_50m", "Plano de Volume 50m (R$ 1.750,00 · R$ 35,00/m)"),
            ("pacote_100m", "Plano de Volume 100m (R$ 3.300,00 · R$ 33,00/m)"),
            ("personalizado", "Valor / Metragem Personalizada"),
        ],
        initial="pacote_50m",
    )
    valor_credito = BrazilianMoneyField(label="Valor em R$ a adicionar ao saldo", initial=Decimal("1750.00"))
    metros_adicionar = forms.DecimalField(label="Metros a adicionar ao pacote", max_digits=10, decimal_places=2, initial=Decimal("50.00"))
