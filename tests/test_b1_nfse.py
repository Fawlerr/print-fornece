"""B1 — NFS-e pelo Emissor Nacional, emitida só pelo botão (provedor falso nos testes; HTTP mockado)."""
from __future__ import annotations

import datetime
import shutil
import tempfile
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.business.models import BusinessSettings
from apps.fiscal import builder, certificado, nfse_xml, services
from apps.fiscal.models import FiscalDocument
from apps.fiscal.providers.base import AUTHORIZED, ERROR, REJECTED, ProviderResult
from apps.fiscal.providers.fake import FakeFiscalProvider
from apps.orders.models import Order, OrderHistory, OrderItem
from apps.payments.models import Cliente

CNPJ = "11222333000181"
CPF = "52998224725"
ST = FiscalDocument.Status
TMP = tempfile.mkdtemp(prefix="pf-fiscal-tests-")


def make_pfx(password: str = "senha-teste", days: int = 365) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"PRINT FORNECE LTDA:{CNPJ}")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=days))
            .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(b"pf", key, cert, None, serialization.BestAvailableEncryption(password.encode()))


@override_settings(FISCAL_PROVIDER="fake", FISCAL_MEDIA_ROOT=TMP)
class NfseBase(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        FakeFiscalProvider.reset()
        self.admin = User.objects.create_user(email="admin@example.com", name="Gerente", password="strong-password", role=User.Role.ADMINISTRATOR)
        self.attendant = User.objects.create_user(email="rats@example.com", name="Rats", password="strong-password",
                                                  role=User.Role.EMPLOYEE, sector=User.Sector.ATENDIMENTO)
        self.operator = User.objects.create_user(email="paula@example.com", name="Paula", password="strong-password",
                                                 role=User.Role.EMPLOYEE, sector=User.Sector.PRODUCAO)
        config = BusinessSettings.load()
        config.fiscal_enabled = True
        config.fiscal_cnpj = CNPJ
        config.fiscal_service_code = "130501"
        config.fiscal_iss_rate = Decimal("2.00")
        config.fiscal_send_to_client = False
        config.save()
        self.cliente = Cliente.objects.create(nome="Fulano de Tal", cpf_cnpj=CPF, telefone="84999999999")
        self.order = self._order()
        self.client.force_login(self.attendant)

    def _order(self, **extra):
        data = {
            "number": "0456", "client_name": "Fulano de Tal", "client_whatsapp": "84999999999", "cliente": self.cliente,
            "total_amount": Decimal("150.00"), "paid_amount": Decimal("150.00"), "payment_status": Order.PaymentStatus.PAID,
            "created_by": self.admin, "stage": Order.Stage.PRE_PRESS,
        }
        data.update(extra)
        order = Order.objects.create(**data)
        OrderItem.objects.create(order=order, kind="material", material_code="dtf_textil", material_name="DTF Têxtil",
                                 billing_quantity=Decimal("2"), billing_unit="metro", unit_price=Decimal("60"), line_total=Decimal("120"))
        OrderItem.objects.create(order=order, kind="produto", material_code="camisa", material_name="Camisa Algodão",
                                 billing_quantity=Decimal("1"), billing_unit="un", unit_price=Decimal("30"), line_total=Decimal("30"))
        return order

    def _emit(self, actor=None):
        return services.emit(order_id=self.order.pk, actor=actor or self.attendant)


class BuilderTests(NfseBase):
    def _payload(self, order=None):
        return builder.build_payload(order or self.order, BusinessSettings.load(), dps=builder.DpsNumber(1, 7), environment="homologacao", now=timezone.now())

    def test_payload_uses_full_total_and_lists_items_including_shirts(self):
        payload = self._payload()
        self.assertEqual(payload["valores"]["vServ"], "150.00")
        self.assertEqual(payload["tpAmb"], "2")
        self.assertEqual(payload["dps"]["id"], f"DPS24081022{CNPJ}00001000000000000007")
        self.assertEqual(len(payload["dps"]["id"]), 45)
        self.assertIn("Pedido #0456", payload["servico"]["xDescServ"])
        self.assertIn("DTF Têxtil", payload["servico"]["xDescServ"])
        self.assertIn("Camisa", payload["servico"]["xDescServ"])
        self.assertEqual(payload["tomador"], {"tipo": "CPF", "documento": CPF, "xNome": "Fulano de Tal", "fone": "84999999999"})
        self.assertEqual(payload["prestador"]["regApTribSN"], "1")
        self.assertEqual(payload["valores"]["pAliq"], "2.00")

    def test_credit_balance_still_emits_full_total(self):
        self.order.payment_method = Order.PaymentMethod.CREDIT_BALANCE
        self.order.discount_advance = Decimal("50")
        self.order.save()
        self.assertEqual(self._payload()["valores"]["vServ"], "150.00")

    def test_products_switch_is_only_in_the_builder(self):
        with mock.patch.object(builder, "INCLUDE_PRODUCT_ITEMS", False):
            payload = self._payload()
        self.assertEqual(payload["valores"]["vServ"], "120.00")
        self.assertNotIn("Camisa", payload["servico"]["xDescServ"])

    def test_address_only_when_complete(self):
        self.cliente.cep, self.cliente.logradouro, self.cliente.numero, self.cliente.bairro = "59000-000", "Rua A", "10", "Centro"
        self.cliente.save()
        self.assertNotIn("end", self._payload()["tomador"])
        self.cliente.codigo_ibge = "2408102"
        self.cliente.save()
        self.assertEqual(self._payload()["tomador"]["end"]["CEP"], "59000000")

    def test_signed_dps_matches_official_xsd_and_signature_checks(self):
        from cryptography.hazmat.primitives.serialization import pkcs12

        cfg = BusinessSettings.load()
        cfg.fiscal_ibscbs_enabled, cfg.fiscal_ibscbs_cst, cfg.fiscal_ibscbs_class_code, cfg.fiscal_ibscbs_operation_code = True, "000", "000001", "100301"
        cfg.save()
        key, cert, _ = pkcs12.load_key_and_certificates(make_pfx(), b"senha-teste")
        root = nfse_xml.build_dps(self._payload())
        signed = nfse_xml.sign(root, key, cert)
        nfse_xml.validate(signed, "DPS_v1.01.xsd")
        xml = nfse_xml.to_bytes(signed)
        self.assertNotIn(b"ds:", xml)
        self.assertTrue(nfse_xml.verify_signature(xml))
        self.assertFalse(nfse_xml.verify_signature(xml.replace(b"150.00", b"151.00")))
        event = nfse_xml.sign(nfse_xml.build_cancel_request(environment_code="2", author_cnpj=CNPJ, access_key="1" * 50,
                                                            reason_code="1", reason="Erro na emissao da nota", when="2026-11-30T10:00:00-03:00"), key, cert)
        nfse_xml.validate(event, "pedRegEvento_v1.01.xsd")

    def test_gzip_base64_roundtrip(self):
        self.assertEqual(nfse_xml.ungzip_b64(nfse_xml.gzip_b64(b"<DPS/>")), b"<DPS/>")


class EmitTests(NfseBase):
    def test_emit_authorizes_and_records_history(self):
        doc = self._emit()
        self.assertEqual(doc.status, ST.AUTHORIZED)
        self.assertEqual(doc.amount, Decimal("150.00"))
        self.assertEqual(len(doc.access_key), 50)
        self.assertTrue(doc.number)
        self.assertTrue(doc.xml_file)
        self.assertEqual(BusinessSettings.load().fiscal_next_dps_number, 2)
        self.assertTrue(OrderHistory.objects.filter(order=self.order, action="nfse_autorizada").exists())
        self.assertTrue(AuditEvent.objects.filter(action="nfse_solicitada", entity_id=self.order.pk).exists())

    def test_never_two_live_documents(self):
        self._emit()
        with self.assertRaisesMessage(services.FiscalError, "já tem"):
            self._emit()
        self.assertEqual(FiscalDocument.objects.filter(order=self.order).count(), 1)

    def test_back_and_forth_on_kanban_does_not_emit(self):
        from apps.production.services import move_order_stage

        move_order_stage(order_id=self.order.pk, new_stage=Order.Stage.PRODUCTION, actor=self.admin)
        move_order_stage(order_id=self.order.pk, new_stage=Order.Stage.PRE_PRESS, actor=self.admin)
        self.assertFalse(FiscalDocument.objects.exists())  # nada automático por etapa

    def test_without_client_or_document_does_not_call_the_api(self):
        self.order.cliente = None
        self.order.save()
        with self.assertRaisesMessage(services.FiscalError, "vincule o pedido a um cliente"):
            self._emit()
        self.order.cliente = self.cliente
        self.order.save()
        Cliente.objects.filter(pk=self.cliente.pk).update(cpf_cnpj="111")
        with self.assertRaisesMessage(services.FiscalError, "cadastre o CPF/CNPJ do cliente"):
            self._emit()
        self.assertFalse(FiscalDocument.objects.exists())
        self.assertEqual(FakeFiscalProvider.calls, [])

    def test_missing_fiscal_config(self):
        BusinessSettings.objects.update(fiscal_service_code="")
        with self.assertRaisesMessage(services.FiscalError, services.CONFIG_MISSING):
            self._emit()

    def test_disabled_new_stage_cancelled_correction(self):
        BusinessSettings.objects.update(fiscal_enabled=False)
        with self.assertRaisesMessage(services.FiscalError, "desligada"):
            self._emit()
        BusinessSettings.objects.update(fiscal_enabled=True)
        for stage, message in ((Order.Stage.NEW, "Novo Pedido"), (Order.Stage.CANCELLED, "cancelado")):
            Order.objects.filter(pk=self.order.pk).update(stage=stage)
            with self.assertRaisesMessage(services.FiscalError, message):
                self._emit()
        Order.objects.filter(pk=self.order.pk).update(stage=Order.Stage.READY, is_correction=True)
        with self.assertRaisesMessage(services.FiscalError, "correção"):
            self._emit()

    def test_unpaid_order_can_emit_and_history_says_so(self):
        Order.objects.filter(pk=self.order.pk).update(paid_amount=Decimal("50"), payment_status=Order.PaymentStatus.PARTIAL)
        doc = self._emit()
        self.assertEqual(doc.amount, Decimal("150.00"))
        self.assertIn("em aberto (falta R$ 100,00)", OrderHistory.objects.get(order=self.order, action="nfse_solicitada").description)

    def test_production_sector_cannot_emit(self):
        with self.assertRaises(PermissionDenied):
            self._emit(self.operator)

    def test_timeout_then_command_queries_before_resending(self):
        FakeFiscalProvider.next_results = [ProviderResult(status=ERROR, message="tempo esgotado")]
        doc = self._emit()
        self.assertEqual(doc.status, ST.ERROR)
        self.assertIsNotNone(doc.next_attempt_at)
        # Simula: a DPS na verdade tinha virado nota no governo.
        FakeFiscalProvider.issued[doc.reference] = ProviderResult(status=AUTHORIZED, access_key="9" * 50, number="77")
        FiscalDocument.objects.filter(pk=doc.pk).update(next_attempt_at=timezone.now())
        from django.core.management import call_command

        call_command("consultar_nfse_pendentes")
        doc.refresh_from_db()
        self.assertEqual(doc.status, ST.AUTHORIZED)
        self.assertEqual(doc.number, "77")
        self.assertEqual([c[0] for c in FakeFiscalProvider.calls], ["emit", "status"])  # não reenviou

    def test_retry_backoff_and_limit(self):
        FakeFiscalProvider.next_results = [ProviderResult(status=ERROR, message="fora do ar")] * 20
        doc = self._emit()
        for _ in range(services.MAX_ATTEMPTS):
            FiscalDocument.objects.filter(pk=doc.pk).update(next_attempt_at=timezone.now())
            services.process_pending()
        doc.refresh_from_db()
        self.assertEqual(doc.status, ST.ERROR)
        self.assertIsNone(doc.next_attempt_at)  # parou de tentar sozinho

    def test_rejection_and_retry_creates_new_dps(self):
        FakeFiscalProvider.next_results = [ProviderResult(status=REJECTED, message="A Sefin Nacional recusou a nota: E0001: teste")]
        doc = self._emit()
        self.assertEqual(doc.status, ST.REJECTED)
        self.assertIn("recusou", doc.error_message)
        new = services.retry(document_id=doc.pk, actor=self.attendant)
        self.assertNotEqual(new.pk, doc.pk)
        self.assertEqual(new.status, ST.AUTHORIZED)
        self.assertEqual(new.dps_number, doc.dps_number + 1)

    def test_missing_certificate_is_an_error_without_auto_retry(self):
        with override_settings(FISCAL_PROVIDER="nfse_nacional"):
            doc = self._emit()
        self.assertEqual(doc.status, ST.ERROR)
        self.assertIn("Certificado digital A1 não cadastrado", doc.error_message)
        self.assertIsNone(doc.next_attempt_at)

    def test_edited_after_issue_warning(self):
        self._emit()
        self.assertIsNone(services.edited_after_issue(Order.objects.get(pk=self.order.pk)))
        Order.objects.filter(pk=self.order.pk).update(total_amount=Decimal("180"))
        edited = services.edited_after_issue(Order.objects.get(pk=self.order.pk))
        self.assertEqual((edited["nota"], edited["pedido"]), (Decimal("150.00"), Decimal("180.00")))
        html = self.client.get(reverse("production:detail", args=[self.order.pk])).content.decode()
        self.assertIn("O pedido foi alterado depois da NFS-e", html)


class CancelTests(NfseBase):
    def test_only_admin_cancels_with_reason(self):
        doc = self._emit()
        with self.assertRaises(PermissionDenied):
            services.cancel(document_id=doc.pk, actor=self.attendant, reason="Valor lançado errado no pedido")
        with self.assertRaisesMessage(services.FiscalError, "15 a 255"):
            services.cancel(document_id=doc.pk, actor=self.admin, reason="curto")
        doc = services.cancel(document_id=doc.pk, actor=self.admin, reason="Valor lançado errado no pedido", reason_code="1")
        self.assertEqual(doc.status, ST.CANCELLED)
        self.assertTrue(OrderHistory.objects.filter(order=self.order, action="nfse_cancelada").exists())
        self.assertTrue(AuditEvent.objects.filter(action="nfse_cancelada").exists())

    def test_authorized_nfse_makes_order_cancel_require_pin_and_can_cancel_together(self):
        from apps.production.services import cancellation_requires_pin

        Order.objects.filter(pk=self.order.pk).update(stage=Order.Stage.AWAITING_PAYMENT, paid_amount=0, payment_status=Order.PaymentStatus.UNPAID)
        self._emit()
        order = Order.objects.get(pk=self.order.pk)
        self.assertTrue(cancellation_requires_pin(order))
        config = BusinessSettings.load()
        config.set_cancellation_pin("4821", actor=self.admin)
        config.save()
        self.client.force_login(self.admin)
        detail = self.client.get(reverse("production:detail", args=[order.pk])).content.decode()
        self.assertIn('name="cancel_nfse"', detail)
        self.client.post(reverse("production:cancel", args=[order.pk]), {
            "cancellation_reason": "Cliente desistiu do pedido", "cancellation_pin": "4821", "cancel_nfse": "1",
        })
        self.assertEqual(FiscalDocument.objects.get(order=order).status, ST.CANCELLED)


class ViewsTests(NfseBase):
    def test_card_shows_button_except_new_and_badge_after_emit(self):
        html = self.client.get(reverse("production:kanban")).content.decode()
        self.assertIn("data-kanban-nfse-emit", html)
        self.assertIn("Reimprimir nota", html)  # o recibo térmico continua com o mesmo nome (P1.10)
        Order.objects.filter(pk=self.order.pk).update(stage=Order.Stage.NEW)
        self.assertNotIn("data-kanban-nfse-emit", self.client.get(reverse("production:kanban")).content.decode())
        Order.objects.filter(pk=self.order.pk).update(stage=Order.Stage.PRE_PRESS)
        BusinessSettings.objects.update(fiscal_enabled=False)
        self.assertNotIn("data-kanban-nfse-emit", self.client.get(reverse("production:kanban")).content.decode())

    def test_preview_and_emit_via_xhr(self):
        BusinessSettings.objects.update(fiscal_enabled=True)
        Order.objects.filter(pk=self.order.pk).update(paid_amount=Decimal("100"))
        info = self.client.get(reverse("fiscal:preview", args=[self.order.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        self.assertEqual(info["amount"], "R$ 150,00")
        self.assertIn("***", info["document"])
        self.assertNotIn(CPF, info["document"])
        self.assertEqual(info["unpaid"], "R$ 50,00")
        data = self.client.post(reverse("fiscal:emit", args=[self.order.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["document"]["status"], ST.AUTHORIZED)
        html = self.client.get(reverse("production:kanban")).content.decode()
        self.assertIn("NFS-e nº", html)
        self.assertNotIn("data-kanban-nfse-emit", html)

    def test_preview_error_has_link_to_customer(self):
        Cliente.objects.filter(pk=self.cliente.pk).update(cpf_cnpj="")
        data = self.client.get(reverse("fiscal:preview", args=[self.order.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        self.assertFalse(data["ok"])
        self.assertIn(reverse("payments:customer_edit", args=[self.cliente.pk]), data["link"])

    def test_downloads_require_login_and_public_token_only_authorized(self):
        doc = self._emit()
        self.assertEqual(self.client.get(reverse("fiscal:pdf", args=[doc.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("fiscal:xml", args=[doc.pk])).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("fiscal:pdf", args=[doc.pk])).status_code, 302)
        public = self.client.get(reverse("fiscal:public_pdf", args=[doc.public_token]))
        self.assertEqual(public.status_code, 200)
        self.assertTrue(b"".join(public.streaming_content).startswith(b"%PDF"))
        FiscalDocument.objects.filter(pk=doc.pk).update(status=ST.CANCELLED)
        self.assertEqual(self.client.get(reverse("fiscal:public_pdf", args=[doc.public_token])).status_code, 404)

    def test_send_to_client_falls_back_to_wa_me(self):
        doc = self._emit()
        response = self.client.post(reverse("fiscal:send_client", args=[doc.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        self.assertFalse(response["ok"])
        self.assertTrue(response["fallback_url"].startswith("https://wa.me/"))

    def test_send_to_client_through_system_whatsapp(self):
        doc = self._emit()
        with mock.patch("apps.whatsapp.services.conversa_do_pedido", return_value=object()), \
             mock.patch("apps.whatsapp.services.enviar_midia", return_value=SimpleNamespace(status="enviada", erro="")) as send:
            response = self.client.post(reverse("fiscal:send_client", args=[doc.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        self.assertTrue(response["ok"])
        self.assertEqual(send.call_args.args[1].mimetype, "application/pdf")
        self.assertNotIn("\U0001F4C4", send.call_args.kwargs["legenda"])
        self.assertTrue(OrderHistory.objects.filter(order=self.order, action="nfse_enviada_cliente").exists())

    def test_detail_section_and_homologation_banner(self):
        self._emit()
        html = self.client.get(reverse("production:detail", args=[self.order.pk])).content.decode()
        self.assertIn("Nota fiscal (NFS-e)", html)
        self.assertIn("HOMOLOGAÇÃO", html)
        self.assertIn("Baixar NFS-e (PDF)", html)
        self.assertNotIn("Cancelar NFS-e", html)  # atendimento não cancela


class SettingsAndCertificateTests(NfseBase):
    def test_settings_form_blocks_enabling_without_data(self):
        BusinessSettings.objects.update(fiscal_enabled=False, fiscal_service_code="")
        self.client.force_login(self.admin)
        response = self.client.post(reverse("business:settings"), {
            "section": "nota_fiscal", "nota_fiscal-fiscal_enabled": "on", "nota_fiscal-fiscal_environment": "homologacao",
            "nota_fiscal-fiscal_cnpj": "11.222.333/0001-81", "nota_fiscal-fiscal_municipality_ibge": "2408102",
            "nota_fiscal-fiscal_simples_nacional": "3", "nota_fiscal-fiscal_simples_regime": "1", "nota_fiscal-fiscal_special_regime": "0",
            "nota_fiscal-fiscal_dps_series": "1", "nota_fiscal-fiscal_next_dps_number": "1",
            "nota_fiscal-fiscal_service_description_template": "Pedido #{pedido}",
        })
        self.assertContains(response, "Para ligar a NFS-e, preencha")
        self.assertFalse(BusinessSettings.load().fiscal_enabled)

    def test_certificate_is_encrypted_and_never_leaks(self):
        from apps.integracoes.models import ChaveIntegracao

        pfx = make_pfx("segredo-123")
        info = certificado.save_certificate(pfx, "segredo-123", self.admin)
        self.assertIn(CNPJ, info.subject)
        stored = ChaveIntegracao.objects.get(nome=certificado.PASSWORD_KEY)
        self.assertNotIn("segredo-123", stored.valor_cifrado)
        key, cert, _ = certificado.load_certificate()
        self.assertIsNotNone(key)
        with certificado.temporary_pem() as (cert_path, key_path):
            import os

            self.assertTrue(os.path.exists(key_path))
        self.assertFalse(os.path.exists(key_path))
        with self.assertRaisesMessage(Exception, "confira o arquivo .pfx e a senha"):
            certificado.save_certificate(pfx, "errada", self.admin)
        self.assertFalse(AuditEvent.objects.filter(after__icontains="segredo-123").exists())

    def test_expiring_certificate_warning(self):
        certificado.save_certificate(make_pfx(days=10), "senha-teste", self.admin)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("business:settings")), "providencie a renovação")

    def test_certificate_upload_is_dev_only(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.force_login(self.admin)
        upload = SimpleUploadedFile("a1.pfx", make_pfx(), content_type="application/x-pkcs12")
        self.assertEqual(self.client.post(reverse("fiscal:certificate"), {"certificado": upload, "senha": "senha-teste"}).status_code, 403)


class NacionalProviderTests(NfseBase):
    """Adaptador real com o HTTP mockado (o contrato vem do OpenAPI oficial da Sefin Nacional)."""

    def setUp(self):
        super().setUp()
        certificado.save_certificate(make_pfx(), "senha-teste", self.admin)
        from apps.fiscal.providers.nfse_nacional import NfseNacionalProvider

        self.provider = NfseNacionalProvider("homologacao")
        self.payload = builder.build_payload(self.order, BusinessSettings.load(), dps=builder.DpsNumber(1, 1), environment="homologacao", now=timezone.now())

    def _reply(self, status, body):
        import json

        return mock.patch.object(type(self.provider), "_request", return_value=(status, json.dumps(body).encode()))

    def test_emit_success_parses_key_and_number(self):
        nfse = b'<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse"><infNFSe Id="NFS' + b"2" * 50 + b'"><nNFSe>123</nNFSe></infNFSe></NFSe>'
        with self._reply(201, {"chaveAcesso": "2" * 50, "idDps": self.payload["dps"]["id"], "nfseXmlGZipB64": nfse_xml.gzip_b64(nfse)}) as req:
            result = self.provider.emit(self.payload, reference=self.payload["dps"]["id"])
        self.assertEqual((result.status, result.number, result.access_key), (AUTHORIZED, "123", "2" * 50))
        method, url, body = req.call_args.args
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/SefinNacional/nfse"))
        self.assertTrue(nfse_xml.verify_signature(nfse_xml.ungzip_b64(body["dpsXmlGZipB64"])))

    def test_emit_rejection_message_in_portuguese(self):
        with self._reply(400, {"erros": [{"codigo": "E0312", "descricao": "Código de tributação inválido", "complemento": "cTribNac"}]}):
            result = self.provider.emit(self.payload, reference="x")
        self.assertEqual(result.status, REJECTED)
        self.assertIn("E0312: Código de tributação inválido (cTribNac)", result.message)

    def test_network_failure_is_temporary(self):
        with mock.patch.object(type(self.provider), "_request", side_effect=TimeoutError()):
            self.assertEqual(self.provider.emit(self.payload, reference="x").status, ERROR)

    def test_status_by_dps_not_found(self):
        with self._reply(404, {"erro": {"codigo": "E404", "descricao": "não encontrada"}}):
            self.assertEqual(self.provider.status("DPS123").status, "nao_encontrada")

    def test_cancel_already_cancelled_counts_as_cancelled(self):
        with self._reply(400, {"erro": [{"codigo": "E1102", "descricao": "NFS-e já cancelada"}]}):
            result = self.provider.cancel("2" * 50, reason_code="1", reason="Erro na emissao da nota", payload=self.payload)
        self.assertEqual(result.status, "cancelada")
