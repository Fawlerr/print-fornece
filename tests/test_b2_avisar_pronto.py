"""B2 — botão "Avisar pedido pronto": move para Pronto pra Retirada e avisa o cliente."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.orders.models import Order, OrderHistory, OrderStageHistory
from apps.production.services import READY_ONLY_FROM_PRODUCTION, notify_order_ready

SEND = "apps.whatsapp.services.enviar_mensagem_do_pedido"


def _ok_message():
    return SimpleNamespace(status="enviada", erro="")


def _failed_message():
    return SimpleNamespace(status="falhou", erro="Número sem WhatsApp")


class NotifyReadyTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", name="Gerente", password="strong-password", role=User.Role.ADMINISTRATOR)
        self.attendant = User.objects.create_user(
            email="rats@example.com", name="Atendente", password="strong-password",
            role=User.Role.EMPLOYEE, sector=User.Sector.ATENDIMENTO,
        )
        self.order = Order.objects.create(
            number="0500", client_name="Fulano", client_whatsapp="84999999999", total_amount=Decimal("100"),
            paid_amount=Decimal("100"), payment_status=Order.PaymentStatus.PAID, created_by=self.admin, stage=Order.Stage.PRODUCTION,
        )
        self.client.force_login(self.attendant)

    def _post(self, **extra):
        return self.client.post(reverse("production:notify_ready", args=[self.order.pk]), extra, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_one_click_moves_sends_and_marks_notified(self):
        with mock.patch(SEND, return_value=_ok_message()) as send:
            response = self._post()
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["moved"])
        self.assertTrue(data["sent"])
        self.assertEqual(data["stage"], Order.Stage.READY)
        send.assert_called_once()
        self.assertIn("disponível para retirada", send.call_args.args[1])
        self.order.refresh_from_db()
        self.assertEqual(self.order.stage, Order.Stage.READY)
        self.assertEqual(self.order.ready_notified_by, self.attendant)
        self.assertEqual(self.order.ready_notified_channel, Order.ReadyChannel.SYSTEM)
        self.assertTrue(self.order.notified_whatsapp)
        self.assertTrue(OrderStageHistory.objects.filter(order=self.order, new_stage=Order.Stage.READY, user=self.attendant).exists())
        self.assertTrue(OrderHistory.objects.filter(order=self.order, action="aviso_pronto").exists())

    def test_whatsapp_failure_keeps_stage_and_returns_fallback(self):
        with mock.patch(SEND, return_value=_failed_message()):
            data = self._post().json()
        self.assertTrue(data["moved"])
        self.assertFalse(data["sent"])
        self.assertTrue(data["fallback_url"].startswith("https://wa.me/"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.stage, Order.Stage.READY)
        self.assertIsNone(self.order.ready_notified_at)

    def test_chat_not_configured_falls_back(self):
        from apps.whatsapp.services import ChatErro

        with mock.patch(SEND, side_effect=ChatErro("Nenhum número conectado")):
            data = self._post().json()
        self.assertFalse(data["sent"])
        self.assertTrue(data["fallback_url"])
        self.order.refresh_from_db()
        self.assertEqual(self.order.stage, Order.Stage.READY)

    def test_manual_confirmation_marks_manual_channel(self):
        with mock.patch(SEND, side_effect=RuntimeError("fora do ar")):
            data = self._post().json()
        response = self.client.post(data["manual_url"], HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(response.json()["ok"])
        self.order.refresh_from_db()
        self.assertEqual(self.order.ready_notified_channel, Order.ReadyChannel.MANUAL)

    def test_already_ready_only_resends(self):
        self.order.stage = Order.Stage.READY
        self.order.save()
        with mock.patch(SEND, return_value=_ok_message()) as send:
            data = self._post(force="1").json()
        self.assertFalse(data["moved"])
        self.assertTrue(data["sent"])
        send.assert_called_once()
        self.assertFalse(OrderStageHistory.objects.filter(order=self.order).exists())

    def test_double_click_sends_only_once(self):
        with mock.patch(SEND, return_value=_ok_message()) as send:
            self._post()
            second = self._post().json()
        self.assertTrue(second["skipped"])
        send.assert_called_once()

    def test_resend_after_window_with_force(self):
        self.order.stage = Order.Stage.READY
        self.order.ready_notified_at = timezone.now() - timedelta(minutes=1)
        self.order.save()
        with mock.patch(SEND, return_value=_ok_message()) as send:
            self.assertTrue(self._post().json()["skipped"])
            self.assertTrue(self._post(force="1").json()["sent"])
        send.assert_called_once()

    def test_only_from_production(self):
        self.order.stage = Order.Stage.PRE_PRESS
        self.order.save()
        with self.assertRaisesMessage(ValidationError, READY_ONLY_FROM_PRODUCTION):
            notify_order_ready(order_id=self.order.pk, actor=self.admin)
        self.assertEqual(self._post().status_code, 422)

    def test_order_without_valid_whatsapp(self):
        self.order.client_whatsapp = ""
        self.order.save()
        with mock.patch(SEND) as send:
            data = self._post().json()
        send.assert_not_called()
        self.assertTrue(data["moved"])
        self.assertFalse(data["sent"])
        self.assertIn("sem WhatsApp válido", data["message"])

    def test_pending_balance_message_mentions_pending_value(self):
        self.order.paid_amount = Decimal("40")
        self.order.payment_status = Order.PaymentStatus.PARTIAL
        self.order.save()
        with mock.patch(SEND, return_value=_ok_message()) as send:
            self._post()
        self.assertIn("valor pendente", send.call_args.args[1])

    def test_card_shows_button_in_production_and_badge_in_ready(self):
        html = self.client.get(reverse("production:kanban")).content.decode()
        self.assertIn("data-kanban-notify-ready=", html)
        self.assertIn("Avisar pronto", html)
        self.order.stage = Order.Stage.READY
        self.order.notified_whatsapp = True  # aviso do orçamento não conta como aviso de pronto
        self.order.save()
        html = self.client.get(reverse("production:kanban")).content.decode()
        self.assertIn("Não avisado", html)
        self.order.ready_notified_at = timezone.now()
        self.order.ready_notified_by = self.attendant
        self.order.ready_notified_channel = Order.ReadyChannel.SYSTEM
        self.order.save()
        html = self.client.get(reverse("production:kanban")).content.decode()
        self.assertIn("Cliente avisado", html)
        self.assertIn("Avisar de novo", html)

    def test_detail_form_post_redirects_with_message(self):
        with mock.patch(SEND, return_value=_ok_message()):
            response = self.client.post(reverse("production:notify_ready", args=[self.order.pk]))
        self.assertRedirects(response, reverse("production:detail", args=[self.order.pk]), fetch_redirect_response=False)
        self.assertContains(self.client.get(response["Location"]), "cliente avisado")
