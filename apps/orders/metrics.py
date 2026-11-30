"""Metros de filme por item e por pedido — fonte única usada nos relatórios e no histórico de etapas (B5).

A regra é a mesma que os relatórios já usavam (antes em ``apps/reports/views.py``):
1. ``calculation_snapshot["film_used_m"]`` quando existe;
2. senão ``billing_quantity`` quando a unidade de cobrança é metro;
3. senão ``used_length_cm / 100``.
Camisas (``kind="produto"``) não têm metros.
"""
from __future__ import annotations

from decimal import Decimal

ZERO = Decimal("0.00")


def item_meters(item) -> Decimal:
    """Metros de filme usados por um item (mesma regra usada em todo o sistema)."""
    if item.calculation_snapshot and "film_used_m" in item.calculation_snapshot:
        return Decimal(str(item.calculation_snapshot["film_used_m"]))
    if "metro" in (item.billing_unit or "").lower():
        return Decimal(str(item.billing_quantity))
    if item.used_length_cm:
        return Decimal(str(item.used_length_cm)) / Decimal("100")
    return ZERO


def is_uv_item(item) -> bool:
    """DTF UV pela mesma classificação do relatório de produção (``"uv"`` no código ou no nome)."""
    return "uv" in (item.material_code or "").lower() or "uv" in (item.material_name or "").lower()


def order_meters_split(order) -> tuple[Decimal, Decimal]:
    """(metros DTF Têxtil, metros DTF UV) do pedido, com os itens atuais."""
    textil = uv = ZERO
    for item in order.items.all():
        if getattr(item, "kind", "") == "produto":
            continue
        meters = item_meters(item)
        if meters <= 0:
            continue
        if is_uv_item(item):
            uv += meters
        else:
            textil += meters
    return textil, uv


def order_meters(order) -> Decimal:
    """Total de metros de filme do pedido (Têxtil + UV)."""
    textil, uv = order_meters_split(order)
    return (textil + uv).quantize(Decimal("0.01"))
