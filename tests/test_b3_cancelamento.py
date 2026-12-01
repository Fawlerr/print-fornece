"""B3 — cancelamento livre antes do pagamento confirmado; senha de gerente a partir dele."""
from __future__ import annotations

from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.business.models import BusinessSettings
from apps.orders.models import Order, OrderHistory
from apps.production.models import CancellationAttempt
from apps.production.services import (
    LINK_STILL_ACTIVE,
    PAYMENT_JUST_CONFIRMED,
    PIN_NOT_CONFIGURED,
    _cancel_pending_payment_links,
    cancel_order,
    cancellation_requires_pin,
)

PIN = "4821"
REASON = "Cliente desistiu do pedido"


class FreeCancellationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", name="Gerente", password="strong-password", role=User.Role.ADMINISTRATOR)
        self.employee = User.objects.create_user(email="func@example.com", name="Ana", password="strong-password", role=User.Role.EMPLOYEE)
        self.client.force_login(self.employee)

    def _order(self, stage=Order.Stage.NEW, paid=Decimal("0"), number="0800"):
        return Order.objects.create(
            number=number, client_name="Cliente", client_whatsapp="84999999999", total_amount=Decimal("50"),
            paid_amount=paid, created_by=self.admin, stage=stage,
        )

    def _set_pin(self):
        config = BusinessSettings.load()
        config.set_cancellation_pin(PIN, actor=self.admin)
        config.save()

    # ----- regra -----
    def test_rule_by_stage_and_paid_amount(self):
        self.assertFalse(cancellation_requires_pin(self._order(Order.Stage.NEW, number="1")))
        self.assertFalse(cancellation_requires_pin(self._order(Order.Stage.AWAITING_PAYMENT, number="2")))
        for i, stage in enumerate([Order.Stage.PAYMENT_CONFIRMED, Order.Stage.PRE_PRESS, Order.Stage.PRODUCTION, Order.Stage.READY]):
            self.assertTrue(cancellation_requires_pin(self._order(stage, number=f"3{i}")), stage)
        # P3.1: já entrou dinheiro em Novo/Aguardando → senha.
        self.assertTrue(cancellation_requires_pin(self._order(Order.Stage.AWAITING_PAYMENT, paid=Decimal("10"), number="4")))

    # ----- cancelamento livre -----
    def test_new_order_cancels_without_pin_even_when_pin_not_configured(self):
        order = self._order(Order.Stage.NEW)
        response = self.client.post(reverse("production:cancel", args=[order.pk]), {"cancellation_reason": REASON})
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.stage, Order.Stage.CANCELLED)
        history = OrderHistory.objects.get(order=order, action="cancelamento")
        self.assertIn("cancelamento livre", history.description)
        self.assertIn(REASON, history.description)
        audit = AuditEvent.objects.filter(action="cancelamento", entity_id=order.pk).latest("pk")
        self.assertEqual(audit.after["autorizacao"], "livre")
        self.assertFalse(CancellationAttempt.objects.exists())

    def test_awaiting_payment_cancels_without_pin_via_json(self):
        self._set_pin()
        order = self._order(Order.Stage.AWAITING_PAYMENT)
        response = self.client.post(
            reverse("production:cancel", args=[order.pk]), {"cancellation_reason": REASON},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        order.refresh_from_db()
        self.assertEqual(order.stage, Order.Stage.CANCELLED)

    def test_free_cancel_still_requires_reason(self):
        order = self._order()
        with self.assertRaisesMessage(ValidationError, "motivo"):
            cancel_order(order_id=order.pk, actor=self.employee, reason="  ")
        order.refresh_from_db()
        self.assertEqual(order.stage, Order.Stage.NEW)

    # ----- senha -----
    def test_paid_amount_in_awaiting_requires_pin(self):
        self._set_pin()
        order = self._order(Order.Stage.AWAITING_PAYMENT, paid=Decimal("20"))
        with self.assertRaisesMessage(ValidationError, "Senha de cancelamento incorreta"):
            cancel_order(order_id=order.pk, actor=self.employee, reason=REASON, pin="")
        cancel_order(order_id=order.pk, actor=self.employee, reason=REASON, pin=PIN)
        order.refresh_from_db()
        self.assertEqual(order.stage, Order.Stage.CANCELLED)
        self.assertIn("autorizado com a senha de gerente", OrderHistory.objects.get(order=order, action="cancelamento").description)

    def test_direct_post_without_pin_for_production_order_is_refused(self):
        self._set_pin()
        order = self._order(Order.Stage.PRODUCTION)
        response = self.client.post(
            reverse("production:cancel", args=[order.pk]), {"cancellation_reason": REASON},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        order.refresh_from_db()
        self.assertEqual(order.stage, Order.Stage.PRODUCTION)

    def test_pin_stage_without_configured_pin_is_blocked(self):
        order = self._order(Order.Stage.PRE_PRESS)
        with self.assertRaisesMessage(ValidationError, PIN_NOT_CONFIGURED):
            cancel_order(order_id=order.pk, actor=self.employee, reason=REASON)

    def test_delivered_cannot_be_cancelled(self):
        self._set_pin()
        order = self._order(Order.Stage.DELIVERED)
        with self.assertRaisesMessage(ValidationError, "finalizados"):
            cancel_order(order_id=order.pk, actor=self.employee, reason=REASON, pin=PIN)

    def test_lockout_does_not_block_free_cancellation(self):
        self._set_pin()
        paid = self._order(Order.Stage.PRODUCTION, number="0900")
        for _ in range(5):
            with self.assertRaises(ValidationError):
                cancel_order(order_id=paid.pk, actor=self.employee, reason=REASON, pin="0000")
        free = self._order(Order.Stage.NEW, number="0901")
        cancel_order(order_id=free.pk, actor=self.employee, reason=REASON)
        free.refresh_from_db()
        self.assertEqual(free.stage, Order.Stage.CANCELLED)

    def test_race_payment_confirmed_during_dialog_requires_pin(self):
        """Pagamento confirmado entre a checagem e a transação: não cancela sem senha."""
        order = self._order(Order.Stage.AWAITING_PAYMENT)
        real = cancellation_requires_pin
        calls = {"n": 0}

        def flaky(o):
            calls["n"] += 1
            if calls["n"] == 1:
                return real(o)
            Order.objects.filter(pk=o.pk).update(stage=Order.Stage.PAYMENT_CONFIRMED)
            o.stage = Order.Stage.PAYMENT_CONFIRMED
            return real(o)

        with mock.patch("apps.production.services.cancellation_requires_pin", side_effect=flaky):
            with self.assertRaisesMessage(ValidationError, PAYMENT_JUST_CONFIRMED):
                cancel_order(order_id=order.pk, actor=self.employee, reason=REASON)
        order.refresh_from_db()
        # A transação do cancelamento foi desfeita: o pedido não foi cancelado.
        self.assertNotEqual(order.stage, Order.Stage.CANCELLED)
        self.assertFalse(OrderHistory.objects.filter(order=order, action="cancelamento").exists())

    # ----- telas -----
    def test_card_shows_free_cancel_shortcut_only_in_new_and_awaiting(self):
        self._order(Order.Stage.NEW, number="1001")
        self._order(Order.Stage.AWAITING_PAYMENT, paid=Decimal("5"), number="1002")
        self._order(Order.Stage.PRODUCTION, number="1003")
        html = self.client.get(reverse("production:kanban")).content.decode()
        self.assertEqual(html.count("data-kanban-cancel="), 1)
        self.assertIn("#cancelar", html)  # pago em parte → leva ao detalhe
        self.assertIn('id="kanban-cancel-dialog"', html)

    def test_detail_shows_dialog_without_pin_field_for_free_stage(self):
        order = self._order(Order.Stage.NEW)
        html = self.client.get(reverse("production:detail", args=[order.pk])).content.decode()
        self.assertIn("data-open-cancel-dialog", html)
        self.assertIn("Informe só o motivo", html)
        self.assertNotIn('name="cancellation_pin"', html)
        self.assertNotIn(PIN_NOT_CONFIGURED, html)

    def test_detail_keeps_pin_field_for_pin_stage(self):
        self._set_pin()
        order = self._order(Order.Stage.PRE_PRESS)
        html = self.client.get(reverse("production:detail", args=[order.pk])).content.decode()
        self.assertIn('name="cancellation_pin"', html)


class CancelPaymentLinkTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin2@example.com", name="Gerente", password="x-strong-password", role=User.Role.ADMINISTRATOR)
        self.order = Order.objects.create(number="0950", client_name="Cliente", total_amount=Decimal("80"), created_by=self.admin)

    def _link(self):
        from datetime import timedelta

        from django.utils import timezone

        from apps.payments.models import LinkPagamento

        data = {
            "order": self.order, "status": LinkPagamento.Status.ATIVO, "order_code": "PFL-0950-1",
            "valor_centavos": 8000, "saldo_centavos": 8000, "total_pedido": Decimal("80"), "pago_antes": Decimal("0"),
            "expira_em": timezone.now() + timedelta(hours=24), "criado_por": self.admin,
        }
        return LinkPagamento.objects.create(**data)

    def test_active_link_is_cancelled_with_order(self):
        link = self._link()
        with mock.patch("apps.payments.links.cancelar") as cancelar:
            warnings = _cancel_pending_payment_links(self.order, self.admin)
        cancelar.assert_called_once()
        self.assertEqual(cancelar.call_args.args[0].pk, link.pk)
        self.assertEqual(warnings, [])

    def test_link_failure_becomes_warning_and_history(self):
        self._link()
        with mock.patch("apps.payments.links.cancelar", side_effect=RuntimeError("fora do ar")):
            warnings = _cancel_pending_payment_links(self.order, self.admin)
        self.assertEqual(warnings, [LINK_STILL_ACTIVE])
        self.assertTrue(OrderHistory.objects.filter(order=self.order, description=LINK_STILL_ACTIVE).exists())

    def test_cancel_runs_link_cancellation_on_commit(self):
        with mock.patch("apps.production.services._cancel_pending_payment_links") as cancel_links:
            with self.captureOnCommitCallbacks(execute=True):
                cancel_order(order_id=self.order.pk, actor=self.admin, reason=REASON)
        cancel_links.assert_called_once()
