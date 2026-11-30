"""Monta os dados da NFS-e a partir do pedido (B1). Função pura: sem rede, sem banco além do que o pedido já traz.

Decisões do dono (respostas P1.x):
- valor da nota = ``order.total_amount`` cheio, qualquer que seja a forma de pagamento (P1.5);
- camisas (``kind="produto"``) entram na descrição e no valor do serviço (P1.2) — o contador precisa
  confirmar. Para tirá-las basta ``INCLUDE_PRODUCT_ITEMS = False`` (sai da descrição e do valor);
- tomador obrigatório: cliente cadastrado com CPF/CNPJ válido (P1.7); endereço só se completo.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.core.exceptions import ValidationError

from . import nfse_xml

INCLUDE_PRODUCT_ITEMS = True
ITEM_KINDS = ("material", "servico", "produto")
CENT = Decimal("0.01")
DESCRIPTION_MAX = 2000

NEEDS_CLIENT = "Para emitir a NFS-e, vincule o pedido a um cliente cadastrado com CPF/CNPJ."
NEEDS_DOCUMENT = "Para emitir a NFS-e, cadastre o CPF/CNPJ do cliente."


class TakerError(ValidationError):
    """Falta dado do tomador (cliente). ``link_kind`` diz qual tela abrir: "vincular" ou "cliente"."""

    def __init__(self, message: str, link_kind: str):
        super().__init__(message)
        self.link_kind = link_kind


@dataclass
class DpsNumber:
    series: int
    number: int


def _money(value) -> Decimal:
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def _fmt(value: Decimal) -> str:
    value = _money(value)
    return "0" if value == 0 else f"{value:.2f}"


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def fiscal_items(order) -> list:
    kinds = ITEM_KINDS if INCLUDE_PRODUCT_ITEMS else ("material", "servico")
    return [item for item in order.items.all() if item.kind in kinds]


def service_amount(order) -> Decimal:
    total = _money(order.total_amount)
    if not INCLUDE_PRODUCT_ITEMS:
        total -= sum((_money(i.line_total) for i in order.items.all() if i.kind == "produto"), Decimal("0"))
    return max(total, Decimal("0"))


def items_fingerprint(order) -> str:
    """Impressão digital dos itens e do total: muda quando o pedido é editado depois da NFS-e (P1.11)."""
    rows = sorted(
        (i.kind, i.material_code or "", i.material_name or "", str(i.billing_quantity), str(_money(i.line_total)))
        for i in order.items.all()
    )
    raw = json.dumps([rows, str(_money(order.total_amount))], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _clean_text(text: str, limit: int) -> str:
    text = re.sub(r"[ \t]+", " ", (text or "").replace("\r", "")).strip()
    return text[:limit].strip()


def describe(order, config) -> str:
    try:
        head = (config.fiscal_service_description_template or "").format(pedido=order.number, cliente=order.client_name)
    except (KeyError, IndexError, ValueError):
        head = f"Pedido #{order.number}"
    lines = [head]
    for item in fiscal_items(order):
        qty = Decimal(item.billing_quantity or 0).normalize()
        unit = (item.billing_unit or "").strip()
        lines.append(f"- {qty:f} {unit} {item.material_name}".replace("  ", " ").strip())
    return _clean_text("\n".join(lines), DESCRIPTION_MAX)


def taker(order) -> dict[str, Any]:
    from apps.payments.stone.services.normalizers import validate_document

    cliente = order.cliente
    if cliente is None:
        raise TakerError(NEEDS_CLIENT, "vincular")
    try:
        document = validate_document(cliente.cpf_cnpj)
    except ValidationError as exc:
        raise TakerError(NEEDS_DOCUMENT, "cliente") from exc
    data: dict[str, Any] = {
        "tipo": "CNPJ" if len(document) == 14 else "CPF",
        "documento": document,
        "xNome": _clean_text(cliente.razao_social or cliente.nome or order.client_name, 300),
    }
    if cliente.inscricao_municipal:
        data["IM"] = cliente.inscricao_municipal.strip()[:15]
    if cliente.endereco_completo_nfse:
        data["end"] = {
            "cMun": cliente.codigo_ibge.strip(), "CEP": _digits(cliente.cep),
            "xLgr": _clean_text(cliente.logradouro, 255), "nro": _clean_text(cliente.numero, 60),
            "xCpl": _clean_text(cliente.complemento, 156), "xBairro": _clean_text(cliente.bairro, 60),
        }
    phone = _digits(cliente.telefone or order.client_whatsapp)
    if 6 <= len(phone) <= 20:
        data["fone"] = phone
    if cliente.email:
        data["email"] = cliente.email.strip()[:80]
    return data


def build_payload(order, config, *, dps: DpsNumber, environment: str, now: datetime) -> dict[str, Any]:
    """Dados da DPS (sem segredos). É o que fica em ``FiscalDocument.payload_snapshot``."""
    from django.utils import timezone

    cnpj = config.fiscal_cnpj_digits
    municipality = config.fiscal_municipality_ibge.strip()
    local = timezone.localtime(now).replace(microsecond=0)
    prestador: dict[str, Any] = {
        "CNPJ": cnpj, "opSimpNac": config.fiscal_simples_nacional, "regEspTrib": config.fiscal_special_regime or "0",
    }
    if config.fiscal_municipal_registration.strip():
        prestador["IM"] = config.fiscal_municipal_registration.strip()
    if config.fiscal_simples_nacional == "3":
        prestador["regApTribSN"] = config.fiscal_simples_regime
    tomador = taker(order)
    servico = {
        "cLocPrestacao": municipality, "cTribNac": config.fiscal_service_code.strip(),
        "xDescServ": describe(order, config),
    }
    if config.fiscal_municipal_tax_code.strip():
        servico["cTribMun"] = config.fiscal_municipal_tax_code.strip()
    if config.fiscal_nbs_code.strip():
        servico["cNBS"] = config.fiscal_nbs_code.strip()
    amount = service_amount(order)
    valores: dict[str, Any] = {
        "vServ": _fmt(amount), "tribISSQN": "1", "tpRetISSQN": "2" if config.fiscal_iss_withheld else "1",
    }
    if config.fiscal_iss_rate:
        valores["pAliq"] = f"{_money(config.fiscal_iss_rate):.2f}"
    if config.fiscal_total_tax_sn_percent:
        valores["pTotTribSN"] = f"{_money(config.fiscal_total_tax_sn_percent):.2f}"
    ibscbs = None
    if config.fiscal_ibscbs_enabled:
        ibscbs = {
            "finNFSe": "0", "indFinal": "1" if tomador["tipo"] == "CPF" else "0",
            "cIndOp": config.fiscal_ibscbs_operation_code.strip(), "indDest": "0",
            "CST": config.fiscal_ibscbs_cst.strip(), "cClassTrib": config.fiscal_ibscbs_class_code.strip(),
        }
    return {
        "ambiente": environment,
        "tpAmb": "1" if environment == "producao" else "2",
        "dps": {
            "id": nfse_xml.dps_id(municipality, cnpj, dps.series, dps.number),
            "serie": dps.series, "numero": dps.number,
            "dhEmi": local.isoformat(), "dCompet": local.date().isoformat(), "cLocEmi": municipality,
        },
        "prestador": prestador,
        "tomador": tomador,
        "servico": servico,
        "valores": valores,
        "ibscbs": ibscbs,
        "pedido": {
            "id": order.pk, "numero": order.number, "valor": _fmt(amount), "itens_hash": items_fingerprint(order),
            "inclui_camisas": INCLUDE_PRODUCT_ITEMS,
        },
    }
