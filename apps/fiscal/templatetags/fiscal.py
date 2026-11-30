"""Filtros da NFS-e para os cards e o detalhe (usam o prefetch de ``fiscal_documents``)."""
from django import template

from apps.fiscal import services

register = template.Library()


@register.filter
def nfse_latest(order):
    try:
        return services.latest_document(order)
    except Exception:  # noqa: BLE001 — card nunca quebra por causa da NFS-e
        return None


@register.filter
def nfse_stage_ok(order) -> bool:
    return order.stage in services.NFSE_BUTTON_STAGES


@register.filter
def nfse_edited(order):
    try:
        return services.edited_after_issue(order)
    except Exception:  # noqa: BLE001
        return None
