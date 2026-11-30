"""B4 — ranking de quantidade de pedidos por funcionário (admin completo; equipe sem R$)."""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.orders.models import Order


class TeamRankingTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", name="Gerente", password="strong-password", role=User.Role.ADMINISTRATOR)
        self.rats = User.objects.create_user(email="rats@example.com", name="Rats", password="strong-password", role=User.Role.EMPLOYEE, sector=User.Sector.ATENDIMENTO)
        self.meno = User.objects.create_user(email="meno@example.com", name="Meno", password="strong-password", role=User.Role.EMPLOYEE, sector=User.Sector.ATENDIMENTO)
        n = 0

        def order(responsible, total, **extra):
            nonlocal n
            n += 1
            return Order.objects.create(number=f"R{n:03d}", client_name="Cliente", total_amount=Decimal(total), created_by=self.admin, responsible=responsible, **extra)

        # Rats: 3 pedidos baratos; Meno: 1 pedido caro + 1 cancelado; Gerente cadastrou 1 sem responsável.
        for _ in range(3):
            order(self.rats, "50")
        order(self.meno, "900", stage=Order.Stage.DELIVERED, finished_at=timezone.now())
        order(self.meno, "70", stage=Order.Stage.CANCELLED)
        order(None, "10")

    def _rows(self, html_or_response):
        return html_or_response.context["team_rows"]

    def test_default_order_is_quantity(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("reports:team_ranking"))
        rows = self._rows(response)
        self.assertEqual(rows[0]["name"], "Rats")
        self.assertEqual(rows[0]["orders_count"], 3)
        self.assertContains(response, "Contando pedidos pelo responsável, criados no período")

    def test_volume_order_and_counts(self):
        self.client.force_login(self.admin)
        rows = self._rows(self.client.get(reverse("reports:team_ranking"), {"order_by": "volume"}))
        self.assertEqual(rows[0]["name"], "Meno")
        meno = rows[0]
        self.assertEqual(meno["orders_count"], 1)        # cancelado não conta como pedido
        self.assertEqual(meno["cancelled_count"], 1)
        self.assertEqual(meno["delivered_count"], 1)
        self.assertEqual(meno["total_sales"], Decimal("900"))
        gerente = next(r for r in rows if r["name"] == "Gerente")
        self.assertEqual(gerente["orders_count"], 1)     # sem responsável: conta para quem cadastrou

    def test_order_by_is_kept_in_period_filter(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("reports:team_ranking"), {"order_by": "volume", "periodo": "hoje"})
        self.assertContains(response, 'name="order_by" value="volume"')

    def test_export_has_new_columns(self):
        self.client.force_login(self.admin)
        csv = self.client.get(reverse("reports:team_ranking"), {"export": "csv"}).content.decode("utf-8-sig")
        self.assertIn("Pedidos criados", csv)
        self.assertIn("Entregues no período", csv)
        self.assertIn("Cancelados", csv)

    def test_employee_cannot_open_admin_ranking(self):
        self.client.force_login(self.rats)
        self.assertEqual(self.client.get(reverse("reports:team_ranking")).status_code, 403)

    def test_employee_sees_positions_and_quantities_without_money(self):
        self.client.force_login(self.rats)
        response = self.client.get(reverse("reports:staff_ranking"))
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        # Só o conteúdo da página (o menu/rodapé global tem textos próprios, como o changelog).
        html = page[page.index('<nav class="report-tabs'):page.index("</main>")]
        self.assertIn("Rats", html)
        self.assertIn("Meno", html)
        self.assertNotIn("R$", html)
        self.assertNotIn("900", html)
        self.assertNotIn("Ticket", html)
        self.assertNotIn('name="export"', html)
        self.assertEqual(self.client.get(reverse("reports:staff_ranking"), {"export": "csv"}).status_code, 403)
