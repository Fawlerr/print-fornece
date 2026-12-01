"""B5: preenche ``OrderStageHistory.meters`` dos registros antigos com os metros ATUAIS do pedido.

Os valores antigos são aproximados (se o pedido foi editado depois do movimento, o número
pode não ser o do momento). Daqui em diante, ``record_stage_change`` grava o valor exato.
A regra repete a de ``apps/orders/metrics.py`` porque migrações não podem importar código do app.
"""
from decimal import Decimal

from django.db import migrations


def _item_meters(item) -> Decimal:
    snapshot = item.calculation_snapshot or {}
    if isinstance(snapshot, dict) and "film_used_m" in snapshot:
        try:
            return Decimal(str(snapshot["film_used_m"]))
        except Exception:  # noqa: BLE001
            return Decimal("0")
    if "metro" in (item.billing_unit or "").lower():
        return Decimal(str(item.billing_quantity or 0))
    if item.used_length_cm:
        return Decimal(str(item.used_length_cm)) / Decimal("100")
    return Decimal("0")


def forwards(apps, schema_editor):
    OrderStageHistory = apps.get_model("orders", "OrderStageHistory")
    OrderItem = apps.get_model("orders", "OrderItem")
    order_ids = OrderStageHistory.objects.filter(meters__isnull=True).values_list("order_id", flat=True).distinct()
    cache: dict[int, Decimal] = {}
    for item in OrderItem.objects.filter(order_id__in=list(order_ids)).exclude(kind="produto").iterator(chunk_size=500):
        meters = _item_meters(item)
        if meters > 0:
            cache[item.order_id] = cache.get(item.order_id, Decimal("0")) + meters
    for order_id in set(order_ids):
        OrderStageHistory.objects.filter(order_id=order_id, meters__isnull=True).update(
            meters=cache.get(order_id, Decimal("0")).quantize(Decimal("0.01"))
        )


class Migration(migrations.Migration):
    dependencies = [("orders", "0021_stage_history_meters")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
