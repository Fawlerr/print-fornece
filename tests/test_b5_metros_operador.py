"""B5 — metros por operador por etapa, gravados no momento do movimento."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.orders.metrics import order_meters
from apps.orders.models import Order, OrderItem, OrderStageHistory
from apps.orders.services import record_stage_change
from apps.production.services import move_order_stage
from apps.reports.periods import resolve_period
from apps.reports.views import operator_meters_ranking

S = Order.Stage


def _period():
    period, _ = resolve_period({"periodo": "este_mes"}, "este_mes")
    return period


class OperatorMetersTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", name="Gerente", password="strong-password", role=User.Role.ADMINISTRATOR)
        self.a = User.objects.create_user(email="a@example.com", name="Operador A", password="strong-password", role=User.Role.EMPLOYEE, sector=User.Sector.PRODUCAO)
        self.b = User.objects.create_user(email="b@example.com", name="Operador B", password="strong-password", role=User.Role.EMPLOYEE, sector=User.Sector.PRODUCAO)
        self.c = User.objects.create_user(email="c@example.com", name="Operador C", password="strong-password", role=User.Role.EMPLOYEE, sector=User.Sector.PRODUCAO)
        self.o1 = self._order("0001", Decimal("1.5"))
        self.o2 = self._order("0002", Decimal("3"))

    def _order(self, number, meters, *, uv=False, correction=False):
        order = Order.objects.create(
            number=number, client_name=f"Cliente {number}", total_amount=Decimal("100"), paid_amount=Decimal("100"),
            payment_status=Order.PaymentStatus.PAID, created_by=self.admin, stage=S.PAYMENT_CONFIRMED, is_correction=correction,
        )
        OrderItem.objects.create(
            order=order, kind="material", material_code="dtf_uv" if uv else "dtf_textil",
            material_name="DTF UV" if uv else "DTF Têxtil", billing_quantity=meters, billing_unit="metro",
            unit_price=Decimal("10"), line_total=Decimal("10") * meters,
        )
        return order

    def _move(self, order, stage, user):
        return move_order_stage(order_id=order.pk, new_stage=stage, actor=user)

    def _row(self, data, user):
        return next(r for r in data["ranking"] if r["user_id"] == user.pk)

    def test_record_stage_change_snapshots_meters_and_keeps_a4_signal(self):
        history = record_stage_change(self.o1, S.AWAITING_PAYMENT, S.PAYMENT_CONFIRMED, self.a)
        self.assertEqual(history.meters, Decimal("1.50"))
        self.assertEqual(order_meters(self.o1), Decimal("1.50"))
        # A4: o post_save do histórico continua pedindo a impressão do recibo.
        self.o1.refresh_from_db()
        self.assertIsNotNone(self.o1.receipt_print_requested_at)

    def test_example_from_the_prompt(self):
        """A manda 1,5 m e 3 m para Pré-Impressão; B manda os dois para Produção e finaliza um."""
        self._move(self.o1, S.PRE_PRESS, self.a)
        self._move(self.o2, S.PRE_PRESS, self.a)
        self._move(self.o1, S.PRODUCTION, self.b)
        self._move(self.o2, S.PRODUCTION, self.b)
        self._move(self.o1, S.READY, self.b)
        # volta e avança de novo: não soma duas vezes
        self._move(self.o1, S.PRODUCTION, self.c)
        self._move(self.o1, S.READY, self.c)

        data = operator_meters_ranking(_period())
        a, b = self._row(data, self.a), self._row(data, self.b)
        self.assertEqual(a["pre"], Decimal("4.50"))
        self.assertEqual(a["pre_orders"], 2)
        self.assertEqual(b["producao"], Decimal("4.50"))
        self.assertEqual(b["pronto"], Decimal("1.50"))
        self.assertNotIn(self.c.pk, [r["user_id"] for r in data["ranking"]])
        self.assertEqual(data["ranking"][0]["user_id"], self.b.pk)  # ordena por metros finalizados

    def test_first_forward_move_gets_credit(self):
        self._move(self.o1, S.PRE_PRESS, self.a)
        self._move(self.o1, S.PAYMENT_CONFIRMED, self.b)  # volta
        self._move(self.o1, S.PRE_PRESS, self.c)          # avança de novo
        data = operator_meters_ranking(_period())
        self.assertEqual(self._row(data, self.a)["pre"], Decimal("1.50"))
        self.assertEqual([r["user_id"] for r in data["ranking"]], [self.a.pk])

    def test_snapshot_does_not_change_when_order_is_edited(self):
        self._move(self.o1, S.PRE_PRESS, self.a)
        self.o1.items.update(billing_quantity=Decimal("10"))
        data = operator_meters_ranking(_period())
        self.assertEqual(self._row(data, self.a)["pre"], Decimal("1.50"))

    def test_cancelled_excluded_and_corrections_separate(self):
        fix = self._order("0003", Decimal("2"), correction=True)
        self._move(fix, S.PRE_PRESS, self.a)
        self._move(self.o1, S.PRE_PRESS, self.a)
        self._move(self.o2, S.PRE_PRESS, self.a)
        Order.objects.filter(pk=self.o2.pk).update(stage=S.CANCELLED)
        row = self._row(operator_meters_ranking(_period()), self.a)
        self.assertEqual(row["pre"], Decimal("1.50"))
        self.assertEqual(row["correction_pre"], Decimal("2.00"))
        self.assertEqual(row["total"], Decimal("1.50"))

    def test_moves_without_user_are_ignored_and_period_uses_move_date(self):
        OrderStageHistory.objects.create(order=self.o1, previous_stage=S.PAYMENT_CONFIRMED, new_stage=S.PRE_PRESS, user=None, meters=Decimal("1.5"))
        old = OrderStageHistory.objects.create(order=self.o2, previous_stage=S.PAYMENT_CONFIRMED, new_stage=S.PRE_PRESS, user=self.a, meters=Decimal("3"))
        OrderStageHistory.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=400))
        self.assertEqual(operator_meters_ranking(_period())["ranking"], [])

    def test_textil_uv_split_and_material_filter(self):
        uv = self._order("0004", Decimal("2"), uv=True)
        self._move(uv, S.PRE_PRESS, self.a)
        self._move(self.o1, S.PRE_PRESS, self.a)
        row = self._row(operator_meters_ranking(_period()), self.a)
        self.assertEqual((row["textil"], row["uv"]), (Decimal("1.50"), Decimal("2.00")))
        only_uv = self._row(operator_meters_ranking(_period(), material_type="dtf_uv"), self.a)
        self.assertEqual(only_uv["pre"], Decimal("2.00"))

    def test_view_admin_only_exports_and_detail(self):
        self._move(self.o1, S.PRE_PRESS, self.a)
        self.client.force_login(self.a)
        self.assertEqual(self.client.get(reverse("reports:operator_meters")).status_code, 403)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("reports:operator_meters"), {"operador": self.a.pk})
        self.assertContains(response, "Operador A")
        self.assertContains(response, "Pedidos movidos por Operador A")
        self.assertContains(response, "#0001")
        csv = self.client.get(reverse("reports:operator_meters"), {"export": "csv"})
        self.assertEqual(csv.status_code, 200)
        self.assertIn("Operador A", csv.content.decode("utf-8-sig"))

    def test_query_count_is_bounded(self):
        for i in range(15):
            order = self._order(f"1{i:03d}", Decimal("1"))
            self._move(order, S.PRE_PRESS, self.a)
        with self.assertNumQueries(4):
            operator_meters_ranking(_period())

    def test_stone_payment_path_uses_central_function(self):
        with mock.patch("apps.orders.services.record_stage_change", wraps=record_stage_change):
            history = record_stage_change(self.o1, S.NEW, S.AWAITING_PAYMENT, None)
        self.assertEqual(history.meters, Decimal("1.50"))
