from __future__ import annotations

import json
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import CreateView, UpdateView

from apps.notifications.whatsapp import get_whatsapp_share_links
from apps.audit.services import record_audit
from apps.business.hours import get_business_hours
from apps.business.services import shirt_discount_rule

from .art_preview import generate_art_preview_image
from .calculator import (
    CalculatorValidationError,
    calculate_quote,
    calculate_shirt_quote,
    calculate_service_quote,
    material_catalogue,
    full_catalogue,
)
from .forms import OrderForm
from .models import Order, OrderAttachment, OrderHistory, OrderItem
from .pdf import generate_order_receipt_pdf
from .services import create_order, price_cart, record_stage_change, require_order_access, update_order


class OrderCreateView(LoginRequiredMixin, CreateView):
    template_name = "orders/form.html"
    form_class = OrderForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["calculator_materials"] = material_catalogue()
        context["catalogue"] = full_catalogue()
        context["calculator_endpoint"] = reverse("orders:calculate_quote")
        context["calculator_cart_endpoint"] = reverse("orders:calculate_cart")
        context["shirt_discount_rule"] = shirt_discount_rule()
        existing_items = []
        if self.request.POST.get("calculation_payload"):
            try:
                posted_data = json.loads(self.request.POST.get("calculation_payload"))
                if isinstance(posted_data, dict) and "items" in posted_data:
                    existing_items = posted_data["items"]
                elif isinstance(posted_data, list):
                    existing_items = posted_data
            except Exception:
                pass
        context["existing_items"] = existing_items
        return context

    def form_valid(self, form):
        is_ajax = self.request.headers.get("X-Requested-With") == "XMLHttpRequest" or self.request.headers.get("Accept") == "application/json"
        try:
            self.object = create_order(form=form, actor=self.request.user, files=self.request.FILES.getlist("attachments"), request=self.request)
        except ValidationError as exc:
            if is_ajax:
                return JsonResponse({"success": False, "errors": [exc.messages[0]]}, status=400)
            form.add_error(None, exc.messages[0])
            return self.form_invalid(form)

        messages.success(self.request, f"Pedido {self.object.number} criado com sucesso.")
        if self.object.payment_status == Order.PaymentStatus.PAID:
            messages.info(self.request, "Pagamento confirmado. Gere o comprovante no detalhe do pedido.")
            redirect_url = reverse("production:detail", kwargs={"pk": self.object.pk})
        else:
            redirect_url = reverse("production:kanban")

        # Geração automática do link do WhatsApp para envio do orçamento
        host = self.request.build_absolute_uri('/')[:-1]
        share_links = get_whatsapp_share_links(self.object, host=host)
        whatsapp_quote_url = share_links.get("quote_url") if share_links.get("phone") else ""

        if is_ajax:
            return JsonResponse({
                "success": True,
                "redirect_url": redirect_url,
                "order_number": self.object.number,
                "whatsapp_quote_url": whatsapp_quote_url,
            })
        if whatsapp_quote_url:
            self.request.session["auto_open_whatsapp_url"] = whatsapp_quote_url
        return redirect(redirect_url)

    def form_invalid(self, form):
        is_ajax = self.request.headers.get("X-Requested-With") == "XMLHttpRequest" or self.request.headers.get("Accept") == "application/json"
        if is_ajax:
            errors = []
            for field, err_list in form.errors.items():
                for err in err_list:
                    prefix = f"{form.fields[field].label}: " if field in form.fields and form.fields[field].label else ""
                    errors.append(f"{prefix}{err}")
            return JsonResponse({"success": False, "errors": errors}, status=400)
        return super().form_invalid(form)


class OrderUpdateView(LoginRequiredMixin, UpdateView):
    template_name = "orders/form.html"
    form_class = OrderForm
    model = Order

    def get_queryset(self):
        return Order.objects.select_related("responsible", "created_by").prefetch_related("items")

    def get_object(self, queryset=None):
        order = super().get_object(queryset)
        require_order_access(self.request.user, order)
        self._previous_order_state = {
            "payment_status": order.payment_status,
            "paid_amount": str(order.paid_amount),
            "responsible_id": order.responsible_id,
        }
        return order

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def _is_post_payment_locked(self, order: Order) -> bool:
        """Verifica se o pedido está bloqueado para edição pós-pagamento.
        Pedidos em aberto (novo, aguardando pagamento, pagamento confirmado, pré-impressão, em produção)
        ficam liberados para acréscimo de metragem e edição operacional.
        Apenas pedidos finalizados/entregues ou cancelados exigem liberação restrita de admin."""
        is_terminal_stage = (
            order.stage in [
                Order.Stage.DELIVERED,
                Order.Stage.CANCELLED,
            ]
        )
        if not is_terminal_stage:
            return False

        user = self.request.user
        is_admin = (
            getattr(user, "is_admin", False)
            or getattr(user, "is_dev", False)
            or getattr(user, "is_superuser", False)
            or getattr(user, "role", "") == "administrador"
        )
        if is_admin:
            return False

        admin_pass = self.request.POST.get("admin_unlock_password", "").strip()
        admin_email = self.request.POST.get("admin_unlock_email", "").strip()
        if admin_pass:
            from django.contrib.auth import authenticate
            target_email = admin_email or user.email
            auth_user = authenticate(request=self.request, email=target_email, password=admin_pass)
            if auth_user and (
                getattr(auth_user, "is_admin", False)
                or getattr(auth_user, "is_dev", False)
                or getattr(auth_user, "is_superuser", False)
                or getattr(auth_user, "role", "") == "administrador"
            ):
                return False

        return True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["calculator_materials"] = material_catalogue()
        context["catalogue"] = full_catalogue()
        context["calculator_endpoint"] = reverse("orders:calculate_quote")
        context["calculator_cart_endpoint"] = reverse("orders:calculate_cart")
        context["shirt_discount_rule"] = shirt_discount_rule()
        is_locked = self._is_post_payment_locked(self.object)
        is_post_payment = self.object.stage in [Order.Stage.DELIVERED, Order.Stage.CANCELLED]
        context["is_post_payment_locked"] = is_locked
        context["is_post_payment"] = is_post_payment

        existing_items = []
        if self.request.POST.get("calculation_payload"):
            try:
                posted_data = json.loads(self.request.POST.get("calculation_payload"))
                if isinstance(posted_data, dict) and "items" in posted_data:
                    existing_items = posted_data["items"]
                elif isinstance(posted_data, list):
                    existing_items = posted_data
            except Exception:
                pass
        if not existing_items and self.object and self.object.pk:
            existing_items = [
                item.calculation_snapshot or {
                    "kind": item.kind,
                    "material_code": item.material_code,
                    "material_name": item.material_name,
                    "product_color": item.product_color,
                    "product_size": item.product_size,
                    "art_width_cm": str(item.art_width_cm or ""),
                    "art_height_cm": str(item.art_height_cm or ""),
                    "quantity": item.art_quantity or int(item.billing_quantity),
                    "unit_price": str(item.unit_price),
                    "total": str(item.line_total),
                }
                for item in self.object.items.filter(kind__in=[OrderItem.Kind.MATERIAL, OrderItem.Kind.PRODUCT, OrderItem.Kind.SERVICE])
            ]
        context["existing_items"] = existing_items
        return context

    def form_valid(self, form):
        is_ajax = self.request.headers.get("X-Requested-With") == "XMLHttpRequest" or self.request.headers.get("Accept") == "application/json"
        if self._is_post_payment_locked(self.object):
            msg = "Edição bloqueada: este pedido já possui Pagamento Confirmado. Apenas administradores ou gerentes com autorização de senha podem alterar os dados."
            if is_ajax:
                return JsonResponse({"success": False, "errors": [msg]}, status=403)
            messages.error(self.request, msg)
            form.add_error(None, msg)
            return self.form_invalid(form)

        try:
            self.object = update_order(
                order=self.object,
                form=form,
                actor=self.request.user,
                files=self.request.FILES.getlist("attachments"),
                request=self.request,
                previous_state=getattr(self, "_previous_order_state", None),
            )
        except ValidationError as exc:
            if is_ajax:
                return JsonResponse({"success": False, "errors": [exc.messages[0]]}, status=400)
            form.add_error(None, exc.messages[0])
            return self.form_invalid(form)

        messages.success(self.request, "Pedido atualizado.")
        redirect_url = reverse("production:detail", kwargs={"pk": self.object.pk})
        
        host = self.request.build_absolute_uri('/')[:-1]
        share_links = get_whatsapp_share_links(self.object, host=host)
        whatsapp_quote_url = share_links.get("quote_url") if share_links.get("phone") else ""

        if is_ajax:
            return JsonResponse({
                "success": True,
                "order_id": self.object.pk,
                "redirect_url": redirect_url,
                "whatsapp_share_url": whatsapp_quote_url,
            })

        return redirect(redirect_url)

    def form_invalid(self, form):
        is_ajax = self.request.headers.get("X-Requested-With") == "XMLHttpRequest" or self.request.headers.get("Accept") == "application/json"
        if is_ajax:
            errors = []
            for field, err_list in form.errors.items():
                for err in err_list:
                    prefix = f"{form.fields[field].label}: " if field in form.fields and form.fields[field].label else ""
                    errors.append(f"{prefix}{err}")
            return JsonResponse({"success": False, "errors": errors}, status=400)
        return super().form_invalid(form)


@login_required
@require_POST
def register_payment(request, pk: int):
    """Quick partial, multiple, or full payment registration for an order."""
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    from .forms import QuickPaymentForm
    from .models import OrderPayment
    from .services import _snapshot_receipt_on_payment
    form = QuickPaymentForm(request.POST)
    if form.is_valid():
        payments_payload = form.cleaned_data.get("payments_payload")
        payments_to_add = []

        if payments_payload:
            try:
                parsed = json.loads(payments_payload)
                if isinstance(parsed, list):
                    for p in parsed:
                        m = p.get("method")
                        raw_a = str(p.get("amount", "0")).strip().replace("R$", "").replace(" ", "")
                        if "," in raw_a:
                            raw_a = raw_a.replace(".", "").replace(",", ".")
                        amt = Decimal(raw_a)
                        if amt > Decimal("0.00") and m:
                            payments_to_add.append((m, amt, p.get("notes", "")))
            except Exception:
                pass

        if not payments_to_add and form.cleaned_data.get("paid_amount"):
            amt = form.cleaned_data["paid_amount"]
            m = form.cleaned_data.get("payment_method") or Order.PaymentMethod.PIX
            n = form.cleaned_data.get("notes") or ""
            payments_to_add.append((m, amt, n))

        cash_received_raw = request.POST.get("cash_received", "").strip().replace("R$", "").replace(" ", "")
        if "," in cash_received_raw:
            cash_received_raw = cash_received_raw.replace(".", "").replace(",", ".")
        troco_info = ""
        if cash_received_raw:
            try:
                cash_val = Decimal(cash_received_raw)
                for idx, (m, amt, n) in enumerate(payments_to_add):
                    if m == Order.PaymentMethod.CASH and cash_val > amt:
                        troco = cash_val - amt
                        troco_note = f"Recebido em dinheiro: R$ {cash_val:.2f} | Troco: R$ {troco:.2f}"
                        new_n = f"{n} · {troco_note}" if n else troco_note
                        payments_to_add[idx] = (m, amt, new_n)
                        troco_info = f" (Troco a devolver: R$ {troco:.2f})".replace(".", ",")
                        break
            except Exception:
                pass

        if not payments_to_add:
            messages.error(request, "Informe ao menos uma forma de pagamento com valor maior que zero.")
            return redirect("production:detail", pk=pk)

        created_payments = []
        for m, amt, n in payments_to_add:
            op = OrderPayment.objects.create(
                order=order,
                payment_method=m,
                amount=amt,
                notes=n,
                recorded_by=request.user,
            )
            created_payments.append(op)

        total_added = sum((p[1] for p in payments_to_add), Decimal("0.00"))
        new_paid = (order.paid_amount or Decimal("0.00")) + total_added
        if new_paid > order.total_amount:
            new_paid = order.total_amount

        order.paid_amount = new_paid

        all_splits = list(order.payments.all())
        distinct_methods = set(sp.payment_method for sp in all_splits)
        if len(distinct_methods) > 1:
            order.payment_method = Order.PaymentMethod.MULTIPLE
        elif distinct_methods:
            order.payment_method = list(distinct_methods)[0]

        if order.paid_amount >= order.total_amount and order.total_amount > Decimal("0.00"):
            order.payment_status = Order.PaymentStatus.PAID
            order.payment_confirmed_at = timezone.now()
            order.payment_confirmed_by = request.user
            _snapshot_receipt_on_payment(order, request.user)
            if order.stage in {Order.Stage.NEW, Order.Stage.AWAITING_PAYMENT}:
                order.stage = Order.Stage.PAYMENT_CONFIRMED
                order.stage_updated_at = timezone.now()
                record_stage_change(order, Order.Stage.AWAITING_PAYMENT, Order.Stage.PAYMENT_CONFIRMED, request.user)
        else:
            order.payment_status = Order.PaymentStatus.PARTIAL

        order.save()

        summary_parts = [f"R$ {amt:.2f} via {dict(Order.PaymentMethod.choices).get(m, m)}" for m, amt, _ in payments_to_add]
        desc = f"Pagamento(s) registrado(s): {', '.join(summary_parts)} (Total pago: R$ {order.paid_amount:.2f} de R$ {order.total_amount:.2f}).".strip()
        OrderHistory.objects.create(order=order, user=request.user, action="pagamento_registrado", description=desc)
        record_audit(request.user, "registro_pagamento", "pedido", order.pk, after={"adicionado": str(total_added), "total_pago": str(order.paid_amount), "status": order.payment_status}, request=request)
        messages.success(request, f"Pagamento de R$ {total_added:.2f} registrado com sucesso!{troco_info}")
    else:
        messages.error(request, "Erro ao registrar pagamento. Verifique o formulário.")

    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def update_order_payment_method(request, pk: int, payment_id: int):
    """Permite ao administrador ou desenvolvedor corrigir a forma de pagamento de uma parcela lançada."""
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    if not (request.user.is_administrator or getattr(request.user, "is_dev", False)):
        raise PermissionDenied("Somente administradores ou desenvolvedores podem alterar parcelas já lançadas.")

    from .models import OrderPayment
    payment = get_object_or_404(OrderPayment, pk=payment_id, order=order)
    new_method = request.POST.get("payment_method")

    if new_method in Order.PaymentMethod.values:
        old_method_label = payment.get_payment_method_display()
        payment.payment_method = new_method
        payment.save(update_fields=["payment_method"])

        # Recalcula a forma predominante no cabeçalho do pedido
        all_splits = list(order.payments.all())
        distinct_methods = set(sp.payment_method for sp in all_splits)
        if len(distinct_methods) > 1:
            order.payment_method = Order.PaymentMethod.MULTIPLE
        elif distinct_methods:
            order.payment_method = list(distinct_methods)[0]
        else:
            order.payment_method = new_method
        order.save(update_fields=["payment_method", "updated_at"])

        desc = f"Forma de pagamento da parcela de R$ {payment.amount:.2f} alterada de '{old_method_label}' para '{payment.get_payment_method_display()}' por {request.user.name or request.user.email}."
        OrderHistory.objects.create(order=order, user=request.user, action="edicao_pagamento", description=desc)
        record_audit(request.user, "edicao_pagamento", "pedido", order.pk, after={"payment_id": payment.pk, "metodo": new_method}, request=request)
        messages.success(request, f"Forma de pagamento atualizada para {payment.get_payment_method_display()} com sucesso!")
    else:
        messages.error(request, "Forma de pagamento inválida.")

    return redirect("production:detail", pk=pk)


@login_required
@require_POST
def mark_order_as_paid(request, pk: int):
    """Ação rápida manual para alterar o status do pedido para Pedido Pago."""
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    from .services import _snapshot_receipt_on_payment

    payment_method = request.POST.get("payment_method") or order.payment_method or Order.PaymentMethod.PIX
    order.payment_method = payment_method
    order.paid_amount = order.total_amount
    order.payment_status = Order.PaymentStatus.PAID
    order.payment_confirmed_at = timezone.now()
    order.payment_confirmed_by = request.user
    _snapshot_receipt_on_payment(order, request.user)

    if order.stage in {Order.Stage.NEW, Order.Stage.AWAITING_PAYMENT}:
        previous_stage = order.stage
        order.stage = Order.Stage.PAYMENT_CONFIRMED
        order.stage_updated_at = timezone.now()
        record_stage_change(order, previous_stage, Order.Stage.PAYMENT_CONFIRMED, request.user)

    order.save()
    desc = f"Status alterado manualmente para Pedido Pago (R$ {order.paid_amount:.2f} via {order.get_payment_method_display()})."
    OrderHistory.objects.create(order=order, user=request.user, action="pagamento_confirmado", description=desc)
    record_audit(
        request.user,
        "alterar_para_pago",
        "pedido",
        order.pk,
        after={"status": order.payment_status, "total_pago": str(order.paid_amount)},
        request=request,
    )
    messages.success(request, f"Pedido #{order.number} alterado para 'Pedido Pago' com sucesso!")
    next_url = request.POST.get("next") or request.GET.get("next")
    if next_url:
        return redirect(next_url)
    return redirect("production:detail", pk=pk)


def download_attachment(request, order_pk: int, pk: int):
    if not request.user.is_authenticated:
        return redirect(f"{reverse('accounts:login')}?next={request.get_full_path()}")
    attachment = get_object_or_404(OrderAttachment.objects.select_related("order"), pk=pk, order_id=order_pk, removed_at__isnull=True)
    require_order_access(request.user, attachment.order)
    if not attachment.file:
        raise Http404("Arquivo indisponível.")
    response = FileResponse(attachment.file.open("rb"), as_attachment=True, filename=attachment.original_name)
    response["X-Content-Type-Options"] = "nosniff"
    return response


def download_primary_attachment(request, pk: int):
    """Direct fast download of an order's artwork attachment for Kanban and tables."""
    if not request.user.is_authenticated:
        return redirect(f"{reverse('accounts:login')}?next={request.get_full_path()}")
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    attachment = order.attachments.filter(removed_at__isnull=True).order_by("pk").first()
    if not attachment or not attachment.file:
        messages.error(request, f"O pedido #{order.number} não possui arquivo de arte anexado.")
        return redirect("production:detail", pk=pk)
    response = FileResponse(attachment.file.open("rb"), as_attachment=True, filename=attachment.original_name)
    response["X-Content-Type-Options"] = "nosniff"
    return response


def download_receipt_pdf(request, pk: int):
    """Generate an order receipt/voucher PDF."""
    order = get_object_or_404(
        Order.objects.select_related("responsible", "created_by", "payment_confirmed_by").prefetch_related("items"),
        pk=pk,
    )
    token = request.GET.get("token")
    if not request.user.is_authenticated and token != str(order.quote_token):
        return redirect(f"{reverse('accounts:login')}?next={request.get_full_path()}")
    if request.user.is_authenticated:
        require_order_access(request.user, order)

    pdf_bytes = generate_order_receipt_pdf(order)
    if order.payment_status == Order.PaymentStatus.PAID and order.receipt_generated_at is None:
        order.receipt_generated_at = timezone.now()
        order.save(update_fields=["receipt_generated_at", "updated_at"])
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="comprovante_pedido_{order.number}.pdf"'
    return response


def calculate_order_quote(request):
    """Return an authenticated, server-authoritative calculator result for DTF, shirts, or services."""
    if not request.user.is_authenticated:
        return JsonResponse({"message": "Autenticação necessária."}, status=403)
    if request.method != "POST":
        return JsonResponse({"message": "Método não permitido."}, status=405)
    try:
        payload = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"message": "Dados do orçamento inválidos."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"message": "Dados do orçamento inválidos."}, status=400)

    kind = payload.get("kind") or payload.get("type")
    mat_code = str(payload.get("material_code") or payload.get("code") or "")

    cliente_id = payload.get("cliente_id") or payload.get("client_id")
    custom_price = payload.get("custom_price_per_meter")
    if not custom_price:
        if "uv" in mat_code.lower():
            custom_price = payload.get("preco_especial_dtf_uv") or payload.get("preco_especial_metro")
        else:
            custom_price = payload.get("preco_especial_metro")
    if not custom_price and cliente_id:
        try:
            from apps.payments.models import Cliente
            cli = Cliente.objects.filter(pk=cliente_id).first()
            if cli:
                if "uv" in mat_code.lower():
                    custom_price = cli.preco_especial_dtf_uv or cli.preco_especial_metro
                else:
                    custom_price = cli.preco_especial_metro
        except Exception:
            pass

    try:
        if kind == "produto" or mat_code.startswith("camisa_"):
            shirt_code = str(payload.get("shirt_code") or mat_code)
            quote = calculate_shirt_quote(
                shirt_code=shirt_code,
                color=str(payload.get("color") or payload.get("product_color", "Preta")),
                size=str(payload.get("size") or payload.get("product_size", "M")),
                quantity=payload.get("quantity", 1),
            )
        elif kind == "servico" or mat_code in ("ajuste_preparacao_arquivo", "formato_halftone", "servico_avulso", "item_avulso", "avulso"):
            service_code = str(payload.get("service_code") or mat_code)
            custom_name = str(payload.get("name") or payload.get("material_name") or payload.get("custom_name") or "")
            custom_price = payload.get("unit_price") or payload.get("custom_price") or payload.get("price")
            quote = calculate_service_quote(
                service_code=service_code,
                quantity=payload.get("quantity", 1),
                custom_name=custom_name,
                custom_price=custom_price,
            )
        else:
            quote = calculate_quote(
                material_code=mat_code or "dtf_textil",
                width_cm=payload.get("width_cm"),
                height_cm=payload.get("height_cm"),
                quantity=payload.get("quantity"),
                custom_price_per_meter=custom_price,
            )
    except CalculatorValidationError as exc:
        return JsonResponse({"message": str(exc)}, status=422)

    return JsonResponse({"ok": True, "quote": quote.payload()})


@login_required
def receipt_print_view(request, pk: int):
    """A4: nota em HTML pronta para impressão térmica (window.print / Chrome kiosk)."""
    from apps.business.models import BusinessSettings

    from .receipt import build_receipt_context

    order = get_object_or_404(Order.objects.select_related("responsible", "created_by", "payment_confirmed_by").prefetch_related("items"), pk=pk)
    require_order_access(request.user, order)
    context = build_receipt_context(order, paper_width_mm=BusinessSettings.load().receipt_paper_width)
    context["autoprint"] = request.GET.get("autoprint") == "1"
    return render(request, "orders/receipt_print.html", context)


def _json_body(request) -> dict:
    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _print_info(order: Order) -> dict:
    from .printing import last_print

    log = last_print(order)
    return {
        "id": order.pk,
        "number": order.number,
        "already_printed": log is not None,
        "printed_at_display": timezone.localtime(log.created_at).strftime("%d/%m às %H:%M") if log else "",
        "printed_by": (log.user.name or log.user.email) if log and log.user else "",
    }


@login_required
@require_POST
def receipt_claim(request, pk: int):
    """A4: reserva atômica da impressão automática (evita nota impressa duas vezes)."""
    from .printing import claim_auto_print

    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    device = str(_json_body(request).get("device") or "")
    claimed = claim_auto_print(order=order, actor=request.user, device=device, request=request)
    return JsonResponse({"claimed": claimed, **_print_info(order)})


@login_required
@require_POST
def receipt_log(request, pk: int):
    """A4: registra uma reimpressão (botão "Reimprimir nota")."""
    from .models import OrderPrintLog
    from .printing import record_print

    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)
    body = _json_body(request)
    record_print(order=order, actor=request.user, source=OrderPrintLog.Source.REPRINT, device=str(body.get("device") or ""), request=request)
    return JsonResponse({"ok": True, **_print_info(order)})


@login_required
def receipt_print_queue(request):
    """A4: notas aguardando impressão automática (consultado pela estação de impressão)."""
    from .printing import pending_auto_print_orders

    orders = [{"id": o.pk, "number": o.number} for o in pending_auto_print_orders()[:20]]
    return JsonResponse({"orders": orders})


def calculate_cart_quote(request):
    """Recalcula o carrinho inteiro no servidor (inclui o desconto por camisa).

    O navegador chama este endpoint sempre que itens, quantidades ou tamanhos
    mudam. O resultado é apenas exibido; ao salvar, o backend recalcula de novo.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"message": "Autenticação necessária."}, status=403)
    if request.method != "POST":
        return JsonResponse({"message": "Método não permitido."}, status=405)
    try:
        payload = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"message": "Dados do orçamento inválidos."}, status=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return JsonResponse({"message": "Dados do orçamento inválidos."}, status=400)

    cliente = None
    cliente_id = payload.get("cliente_id")
    if cliente_id:
        from apps.payments.models import Cliente
        cliente = Cliente.objects.filter(pk=cliente_id).first()

    try:
        quotes, hints = price_cart({"items": payload["items"]}, cliente=cliente)
    except ValidationError as exc:
        return JsonResponse({"message": exc.messages[0]}, status=422)

    items = [quote.payload() for quote in quotes]
    discount_total = sum((Decimal(item.get("discount_total") or "0") for item in items), Decimal("0.00"))
    total = sum((Decimal(item["total"]) for item in items), Decimal("0.00"))
    return JsonResponse({
        "ok": True,
        "items": items,
        "hints": hints,
        "discount_total": format(discount_total, "f"),
        "total": format(total, "f"),
    })


def art_preview_view(request, pk: int):
    """Serve composite artwork preview image on gray background with watermark."""
    order = get_object_or_404(Order, pk=pk)
    token = request.GET.get("token")
    if not request.user.is_authenticated and token != str(order.quote_token):
        return redirect(f"{reverse('accounts:login')}?next={request.get_full_path()}")

    attachment_id = request.GET.get("attachment_id")
    png_bytes = generate_art_preview_image(order, attachment_id=attachment_id)
    return HttpResponse(png_bytes, content_type="image/png")


def _public_quote_url(token: str, sent_fingerprint: str = "", anchor: str = "") -> str:
    url = reverse("orders:public_quote", kwargs={"token": token})
    if sent_fingerprint:
        url += f"?v={sent_fingerprint}"
    if anchor:
        url += f"#{anchor}"
    return url


def _public_payment_rate_limited(request, token: str) -> bool:
    """Proteção contra cliques repetidos/abuso nos endpoints públicos de cobrança."""
    from django.core.cache import cache

    ip = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get("REMOTE_ADDR") or "unknown"
    key = f"public-pay-rate:{token}:{ip}"
    attempts = cache.get(key, 0)
    if attempts >= 12:
        return True
    cache.set(key, attempts + 1, 300)
    return False


def public_quote_view(request, token: str):
    """Página pública do orçamento (A6). GET apenas mostra — nunca aprova.

    O WhatsApp abre o link sozinho para gerar a pré-visualização; por isso a
    aprovação só acontece no clique do botão (POST em ``approve_quote_action``).
    """
    order = get_object_or_404(Order.objects.prefetch_related("items", "attachments"), quote_token=token)
    from apps.notifications.whatsapp import get_print_whatsapp_phone, build_payment_confirmation_for_store
    from apps.payments import links
    from apps.payments.stone.services.payments import active_order_pix_payment
    from apps.payments.stone.services.stone import StoneService
    import urllib.parse

    from .services import quote_fingerprint, quote_state

    print_phone = get_print_whatsapp_phone()
    confirm_msg = build_payment_confirmation_for_store(order, payment_method=order.get_payment_method_display() if order.payment_method else "Stone / PIX")
    print_whatsapp_url = f"https://wa.me/{print_phone}?text={urllib.parse.quote(confirm_msg)}" if print_phone else ""
    sent_fingerprint = (request.GET.get("v") or "").strip()[:16]
    state = quote_state(order, sent_fingerprint)

    has_balance = order.payment_status != Order.PaymentStatus.PAID and order.remaining_amount > Decimal("0.00")
    show_payment_section = state in ("pendente", "aprovado") and has_balance
    can_pay_online_now = state == "aprovado" and has_balance
    stone_online_enabled = bool(StoneService().is_configured and order.remaining_amount >= Decimal("1.00"))

    card_calculo = None
    if show_payment_section:
        try:
            card_calculo = links.calcular(order)
        except links.LinkErro:
            card_calculo = None

    active_card_link = None
    active_pix = None
    if can_pay_online_now:
        candidate_link = links.link_ativo(order)
        if (
            candidate_link
            and not candidate_link.expirado
            and candidate_link.url
            and (card_calculo is None or candidate_link.valor_centavos == card_calculo.valor_centavos)
        ):
            active_card_link = candidate_link
        active_pix = active_order_pix_payment(order)

    context = {
        "order": order,
        "token": token,
        "quote_state": state,
        "fingerprint": sent_fingerprint or quote_fingerprint(order),
        "print_whatsapp_url": print_whatsapp_url,
        "business_hours_text": get_business_hours().describe(),
        "show_payment_section": show_payment_section,
        "can_pay_online_now": can_pay_online_now,
        "stone_online_enabled": stone_online_enabled,
        "card_calculo": card_calculo,
        "card_installments_summary": card_calculo.resumo_parcelas() if card_calculo else "",
        "active_card_link": active_card_link,
        "active_pix": active_pix,
        "pickup_selected": order.payment_method == Order.PaymentMethod.ON_DELIVERY,
    }
    response = render(request, "orders/public_quote.html", context)
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_POST
def approve_quote_action(request, token: str):
    """Aprovação do orçamento pelo cliente: só por POST (clique), idempotente."""
    from .services import approve_quote

    sent_fingerprint = (request.POST.get("v") or "").strip()[:16]
    ip = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get("REMOTE_ADDR")
    try:
        state, order = approve_quote(token=token, sent_fingerprint=sent_fingerprint, ip=ip, request=request)
    except Order.DoesNotExist:
        raise Http404("Orçamento não encontrado.") from None

    if state == "aprovado_agora":
        messages.success(request, "Orçamento aprovado! Agora você pode escolher abaixo como prefere pagar.")
    elif state == "aprovado":
        local = timezone.localtime(order.client_approved_at)
        messages.info(request, f"Este orçamento já foi aprovado em {local:%d/%m/%Y às %H:%M}.")
    elif state == "cancelado":
        messages.error(request, "Este pedido foi cancelado e não pode ser aprovado.")
    elif state == "entregue":
        messages.info(request, "Este pedido já foi entregue.")
    elif state == "alterado":
        messages.error(request, "Este orçamento foi atualizado depois do envio do link. Peça o link novo à loja.")

    anchor = "formas-pagamento" if state in ("aprovado_agora", "aprovado") and order.payment_status != Order.PaymentStatus.PAID else ""
    return redirect(_public_quote_url(token, sent_fingerprint, anchor=anchor))


@require_POST
def public_quote_pay_pix(request, token: str):
    """Gera (ou reaproveita) cobrança PIX Stone diretamente na página pública do orçamento aprovado."""
    from apps.payments.stone.services.payments import get_or_create_public_pix
    from apps.payments.stone.services.stone import StoneAPIError, StoneConfigurationError
    from .services import quote_state

    order = get_object_or_404(Order, quote_token=token)
    sent_fingerprint = (request.POST.get("v") or "").strip()[:16]
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", "")

    if quote_state(order, sent_fingerprint) != "aprovado":
        msg = "Aprove o orçamento antes de gerar o PIX."
        if is_ajax:
            return JsonResponse({"ok": False, "error": msg}, status=400)
        messages.error(request, msg)
        return redirect(_public_quote_url(token, sent_fingerprint))

    if _public_payment_rate_limited(request, token):
        msg = "Muitas tentativas em sequência. Aguarde alguns instantes e tente novamente."
        if is_ajax:
            return JsonResponse({"ok": False, "error": msg}, status=429)
        messages.error(request, msg)
        return redirect(_public_quote_url(token, sent_fingerprint, anchor="formas-pagamento"))

    try:
        payment, reused = get_or_create_public_pix(order)
    except (StoneAPIError, StoneConfigurationError) as exc:
        msg = exc.user_message or "Não foi possível gerar o PIX agora. Tente novamente ou fale conosco no WhatsApp."
        if is_ajax:
            return JsonResponse({"ok": False, "error": msg}, status=400)
        messages.error(request, msg)
        return redirect(_public_quote_url(token, sent_fingerprint, anchor="formas-pagamento"))

    if is_ajax:
        return JsonResponse({
            "ok": True,
            "reused": reused,
            "payment_id": payment.pk,
            "amount": f"{payment.valor:.2f}",
            "pix_qr_code": payment.pix_qr_code,
            "pix_qr_image_url": reverse("orders:public_quote_pix_qr", kwargs={"token": token, "payment_id": payment.pk}),
        })
    if not reused:
        messages.success(request, "QR Code PIX gerado! Escaneie ou copie o código abaixo para pagar.")
    return redirect(_public_quote_url(token, sent_fingerprint, anchor="formas-pagamento"))


@require_POST
def public_quote_pay_card(request, token: str):
    """Gera (ou reaproveita) o Link de Pagamento no Cartão (Stone/Pagar.me) e redireciona para o checkout."""
    from apps.payments import links
    from apps.payments.stone.services.stone import StoneAPIError, StoneConfigurationError
    from .services import quote_state

    order = get_object_or_404(Order, quote_token=token)
    sent_fingerprint = (request.POST.get("v") or "").strip()[:16]

    if quote_state(order, sent_fingerprint) != "aprovado":
        messages.error(request, "Aprove o orçamento antes de prosseguir para o pagamento no cartão.")
        return redirect(_public_quote_url(token, sent_fingerprint))

    if _public_payment_rate_limited(request, token):
        messages.error(request, "Muitas tentativas em sequência. Aguarde alguns instantes e tente novamente.")
        return redirect(_public_quote_url(token, sent_fingerprint, anchor="formas-pagamento"))

    try:
        link, _reused = links.gerar_publico(order)
    except (links.LinkErro, StoneConfigurationError, StoneAPIError) as exc:
        msg = getattr(exc, "user_message", None) or str(exc) or "Não foi possível abrir o pagamento no cartão agora."
        messages.error(request, msg)
        return redirect(_public_quote_url(token, sent_fingerprint, anchor="formas-pagamento"))

    return redirect(link.url)


@require_POST
def public_quote_pay_retirada(request, token: str):
    """Registra a opção do cliente de pagar na retirada na loja."""
    from apps.notifications.services import notify_user
    from .services import quote_state

    order = get_object_or_404(Order.objects.select_related("responsible"), quote_token=token)
    sent_fingerprint = (request.POST.get("v") or "").strip()[:16]

    if quote_state(order, sent_fingerprint) != "aprovado":
        messages.error(request, "Aprove o orçamento antes de informar a forma de pagamento.")
        return redirect(_public_quote_url(token, sent_fingerprint))

    if order.payment_status == Order.PaymentStatus.PAID or order.remaining_amount <= Decimal("0.00"):
        messages.info(request, "Este pedido já está pago.")
        return redirect(_public_quote_url(token, sent_fingerprint))

    if order.payment_method != Order.PaymentMethod.ON_DELIVERY:
        order.payment_method = Order.PaymentMethod.ON_DELIVERY
        order.save(update_fields=["payment_method", "updated_at"])
        OrderHistory.objects.create(
            order=order,
            user=None,
            action="forma_pagamento_cliente",
            description="Cliente informou na página do orçamento que pagará na retirada.",
        )
        if order.responsible:
            notify_user(
                order.responsible,
                f"Pagamento na retirada — Pedido #{order.number}",
                f"{order.client_name} informou na página do orçamento que vai pagar na retirada.",
                f"/production/{order.pk}/",
            )

    messages.success(request, "Combinado! Seu pagamento ficou marcado para a retirada na loja (Dinheiro, Débito, Crédito ou PIX).")
    return redirect(_public_quote_url(token, sent_fingerprint, anchor="formas-pagamento"))


@require_GET
def public_quote_pix_qr(request, token: str, payment_id: int):
    """Serve a imagem PNG do QR Code PIX vinculada estritamente ao orçamento do token."""
    from io import BytesIO
    from apps.payments.models import StonePagamento

    order = get_object_or_404(Order, quote_token=token)
    payment = get_object_or_404(
        StonePagamento,
        pk=payment_id,
        order=order,
        metodo=StonePagamento.Metodo.PIX,
    )
    if not payment.pix_qr_code:
        raise Http404("QR Code não disponível para esta cobrança.")
    try:
        import qrcode

        image = qrcode.make(payment.pix_qr_code)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
    except Exception as exc:
        raise Http404("Não foi possível renderizar o QR Code.") from exc
    response = HttpResponse(buffer.getvalue(), content_type="image/png")
    response["Cache-Control"] = "private, max-age=300"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_GET
def public_quote_payment_status(request, token: str) -> JsonResponse:
    """Consulta leve do status de pagamento do orçamento para atualização em tempo real do cliente."""
    from django.core.cache import cache
    from apps.payments import links
    from apps.payments.stone.services.payments import active_order_pix_payment, refresh_payment

    order = get_object_or_404(Order, quote_token=token)
    if request.GET.get("sync") == "1" and order.payment_status != Order.PaymentStatus.PAID:
        if cache.add(f"quote-pay-sync:{order.pk}", 1, 10):
            active_pix = active_order_pix_payment(order)
            if active_pix and active_pix.stone_payment_id:
                try:
                    refresh_payment(active_pix)
                except Exception:
                    pass
            active_link = links.link_ativo(order)
            if active_link:
                try:
                    links.conciliar_link(active_link)
                except Exception:
                    pass
            order.refresh_from_db()

    response = JsonResponse({
        "paid": order.payment_status == Order.PaymentStatus.PAID,
        "payment_status": order.payment_status,
        "remaining_amount": f"{order.remaining_amount:.2f}",
    })
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@login_required
def grouped_invoice_view(request):
    """Visualização consolidada de 2 ou mais pedidos vinculados do mesmo cliente em fatura única."""
    order_ids_raw = request.GET.get("ids", "") or request.POST.get("ids", "")
    cliente_id = request.GET.get("cliente_id")
    
    order_ids = []
    if order_ids_raw:
        for val in order_ids_raw.split(","):
            val = val.strip()
            if val.isdigit():
                order_ids.append(int(val))

    if not order_ids and request.GET.getlist("order_id"):
        order_ids = [int(i) for i in request.GET.getlist("order_id") if i.isdigit()]

    if not order_ids and request.POST.getlist("order_id"):
        order_ids = [int(i) for i in request.POST.getlist("order_id") if i.isdigit()]

    if not order_ids:
        messages.error(request, "Selecione ao menos 2 pedidos para gerar a fatura agrupada.")
        if cliente_id:
            return redirect("payments:customer_detail", pk=cliente_id)
        return redirect("dashboard:index")

    orders = Order.objects.filter(id__in=order_ids).select_related("cliente", "responsible", "created_by").prefetch_related("items", "payments").order_by("created_at")
    if not orders.exists():
        messages.error(request, "Nenhum pedido encontrado com os IDs fornecidos.")
        return redirect("dashboard:index")

    first_order = orders.first()
    cliente = first_order.cliente
    client_name = cliente.nome if cliente else first_order.client_name
    client_phone = cliente.telefone if cliente else first_order.client_whatsapp

    total_amount = sum((o.total_amount for o in orders), Decimal("0.00"))
    total_paid = sum((o.paid_amount for o in orders), Decimal("0.00"))
    remaining_amount = max(Decimal("0.00"), total_amount - total_paid)
    total_meters = sum((o.total_meters for o in orders), Decimal("0.00"))

    all_items = []
    for o in orders:
        for it in o.items.all():
            all_items.append({
                "order_number": o.number,
                "order_pk": o.pk,
                "kind": it.kind,
                "material_name": it.material_name,
                "product_color": it.product_color,
                "product_size": it.product_size,
                "quantity": it.art_quantity or it.billing_quantity,
                "unit": it.billing_unit,
                "unit_price": it.unit_price,
                "total": it.line_total,
                "detail": it.calculation_detail or it.pricing_rule,
                "item": it,
            })

    shirt_discount_total = sum((o.shirt_discount_total for o in orders), Decimal("0.00"))

    all_payments = []
    for o in orders:
        for p in o.payments.all():
            all_payments.append(p)

    invoice_number = f"FAT-{timezone.localdate().strftime('%Y%m%d')}-{cliente.id if cliente else first_order.id}"

    context = {
        "invoice_number": invoice_number,
        "date_issued": timezone.now(),
        "cliente": cliente,
        "client_name": client_name,
        "client_phone": client_phone,
        "orders": orders,
        "orders_count": len(orders),
        "order_ids_str": ",".join(str(o.id) for o in orders),
        "all_items": all_items,
        "shirt_discount_total": shirt_discount_total,
        "all_payments": all_payments,
        "total_amount": total_amount,
        "total_paid": total_paid,
        "remaining_amount": remaining_amount,
        "total_meters": total_meters,
    }
    return render(request, "orders/grouped_invoice.html", context)


# ==============================================================================
# Integração Stone / Pagar.me V5 nos Pedidos (Ordens)
# ==============================================================================

@login_required
@require_POST
def order_stone_create_charge(request, pk: int) -> JsonResponse:
    """Cria uma cobrança Stone V5 (PIX ou Cartão) diretamente vinculada ao pedido."""
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)

    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = request.POST

    method = body.get("method") or "pix"
    raw_amount = body.get("amount")
    installments = int(body.get("installments", 1) or 1)
    card_token = body.get("card_token")

    if raw_amount:
        try:
            cleaned = str(raw_amount).replace("R$", "").replace(" ", "").strip()
            if "," in cleaned and "." in cleaned:
                cleaned = cleaned.replace(".", "").replace(",", ".")
            elif "," in cleaned:
                cleaned = cleaned.replace(",", ".")
            amount = Decimal(cleaned)
        except Exception:
            amount = order.remaining_amount
    else:
        amount = order.remaining_amount

    if amount <= Decimal("0.00"):
        return JsonResponse({"success": False, "error": "O pedido já está totalmente quitado."}, status=400)

    from apps.payments.stone.services.payments import create_order_stone_payment
    from apps.payments.stone.services.stone import StoneAPIError

    try:
        payment = create_order_stone_payment(
            order=order,
            amount=amount,
            method=method,
            installments=installments,
            card_token=card_token,
            user=request.user,
        )
        return JsonResponse({
            "success": True,
            "payment_id": payment.pk,
            "method": payment.metodo,
            "status": payment.status,
            "amount": str(payment.valor),
            "pix_qr_code": payment.pix_qr_code,
            "pix_qr_code_url": payment.pix_qr_code_url,
            "order_status": order.payment_status,
            "order_paid_amount": str(order.paid_amount),
            "order_remaining_amount": str(order.remaining_amount),
        })
    except StoneAPIError as exc:
        return JsonResponse({
            "success": False,
            "error": exc.user_message,
            "trace_id": getattr(exc, "trace_id", ""),
            "error_parameter": getattr(exc, "error_parameter", ""),
        }, status=422 if getattr(exc, "http_status", None) == 422 else 400)
    except Exception:
        return JsonResponse({
            "success": False,
            "error": "Não foi possível gerar a cobrança na Stone. Tente novamente ou use outra forma de pagamento.",
        }, status=500)


@login_required
def order_stone_check_status(request, pk: int) -> JsonResponse:
    """Verifica reativamente o status do pagamento Stone e do pedido."""
    order = get_object_or_404(Order, pk=pk)
    require_order_access(request.user, order)

    latest_payment = order.stone_pagamentos.order_by("-created_at").first()
    return JsonResponse({
        "success": True,
        "order_id": order.pk,
        "order_number": order.number,
        "order_payment_status": order.payment_status,
        "order_paid_amount": str(order.paid_amount),
        "order_remaining_amount": str(order.remaining_amount),
        "is_paid": order.payment_status == Order.PaymentStatus.PAID,
        "payment": {
            "id": latest_payment.pk if latest_payment else None,
            "status": latest_payment.status if latest_payment else None,
            "method": latest_payment.metodo if latest_payment else None,
            "amount": str(latest_payment.valor) if latest_payment else None,
            "pix_qr_code": latest_payment.pix_qr_code if latest_payment else "",
            "last_error": latest_payment.last_error_message if latest_payment else "",
        } if latest_payment else None,
    })


def dev_only_check(user) -> None:
    """Garante que APENAS desenvolvedores e superusers tenham acesso ao debug."""
    is_dev = getattr(user, "is_dev", False)
    is_su = getattr(user, "is_superuser", False)
    if not (is_dev or is_su):
        raise PermissionDenied("Acesso restrito exclusivamente ao perfil Desenvolvedor.")


@login_required
def order_stone_dev_logs(request, pk: int) -> JsonResponse:
    """Retorna o histórico técnico completo de logs, payloads e webhooks daquele pedido."""
    dev_only_check(request.user)
    order = get_object_or_404(Order, pk=pk)

    from apps.payments.models import StoneLogIntegracao
    from django.db.models import Q

    logs = StoneLogIntegracao.objects.filter(
        Q(order_id=order.number) |
        Q(order_id__icontains=order.number) |
        Q(mensagem__icontains=order.number) |
        Q(request_body__icontains=order.number) |
        Q(response_body__icontains=order.number)
    ).order_by("-timestamp")[:30]

    payments = order.stone_pagamentos.all()
    payments_data = []
    for p in payments:
        payments_data.append({
            "id": p.pk,
            "stone_payment_id": p.stone_payment_id,
            "stone_order_id": p.stone_order_id,
            "stone_transaction_id": p.stone_transaction_id,
            "metodo": p.metodo,
            "valor": str(p.valor),
            "status": p.status,
            "idempotency_key": str(p.idempotency_key),
            "created_at": p.created_at.strftime("%d/%m/%Y %H:%M:%S") if p.created_at else "",
            "paid_at": p.paid_at.strftime("%d/%m/%Y %H:%M:%S") if p.paid_at else "",
            "response_data": p.response_data,
            "last_error": p.last_error_message,
        })

    logs_data = []
    for log_entry in logs:
        logs_data.append({
            "id": log_entry.pk,
            "trace_id": log_entry.trace_id,
            "timestamp": log_entry.timestamp.strftime("%d/%m/%Y %H:%M:%S") if log_entry.timestamp else "",
            "nivel": log_entry.nivel,
            "tipo_evento": log_entry.tipo_evento,
            "mensagem": log_entry.mensagem,
            "endpoint": log_entry.endpoint,
            "metodo_http": log_entry.metodo_http,
            "http_status": log_entry.http_status,
            "duracao_ms": log_entry.duracao_ms,
            "order_id": log_entry.order_id,
            "charge_id": log_entry.charge_id,
            "webhook_event_id": log_entry.webhook_event_id,
            "request_headers": log_entry.request_headers,
            "request_body": log_entry.request_body,
            "response_headers": log_entry.response_headers,
            "response_body": log_entry.response_body,
        })

    from django.conf import settings
    return JsonResponse({
        "success": True,
        "environment": settings.STONE_ENVIRONMENT,
        "order_number": order.number,
        "payments": payments_data,
        "logs": logs_data,
    })


@login_required
@require_POST
def order_stone_dev_force_approve(request, pk: int) -> JsonResponse:
    """Ação rápida de Dev: simula a aprovação imediata do pagamento Stone e liquida o pedido."""
    dev_only_check(request.user)
    order = get_object_or_404(Order, pk=pk)

    from apps.payments.models import StonePagamento
    from apps.payments.stone.services.payments import reconcile_order_payment, record_event

    latest = order.stone_pagamentos.filter(status=StonePagamento.Status.PENDING).first()
    if not latest:
        import uuid
        latest = StonePagamento.objects.create(
            order=order,
            cliente=order.cliente,
            cliente_nome=order.client_name,
            valor=order.remaining_amount or order.total_amount,
            metodo=StonePagamento.Metodo.PIX,
            status=StonePagamento.Status.PENDING,
            referencia=f"Pedido #{order.number} (Simulação Dev)",
            stone_payment_id=f"ch_dev_sim_{uuid.uuid4().hex[:12]}",
            stone_order_id=f"or_dev_sim_{uuid.uuid4().hex[:12]}",
        )

    latest.status = StonePagamento.Status.PAID
    latest.paid_at = timezone.now()
    latest.save(update_fields=["status", "paid_at", "updated_at"])

    record_event(
        tipo="simulacao_dev_aprovado",
        descricao=f"Aprovação forçada pelo Desenvolvedor {request.user.name or request.user.email}.",
        pagamento=latest,
        dados={"user": request.user.email, "ip": request.META.get("REMOTE_ADDR")},
    )

    reconcile_order_payment(latest, user=request.user, source="simulacao_dev")
    order.refresh_from_db()

    return JsonResponse({
        "success": True,
        "message": f"Pagamento #{latest.pk} aprovado e pedido #{order.number} liquidado com sucesso!",
        "order_status": order.payment_status,
        "paid_amount": str(order.paid_amount),
        "remaining_amount": str(order.remaining_amount),
    })


@login_required
@require_POST
def order_stone_dev_force_fail(request, pk: int) -> JsonResponse:
    """Ação rápida de Dev: simula recusa/falha do pagamento Stone."""
    dev_only_check(request.user)
    order = get_object_or_404(Order, pk=pk)

    from apps.payments.models import StonePagamento
    from apps.payments.stone.services.payments import record_event

    latest = order.stone_pagamentos.filter(status=StonePagamento.Status.PENDING).first()
    if not latest:
        return JsonResponse({"success": False, "error": "Nenhum pagamento pendente para reprovar."}, status=400)

    latest.status = StonePagamento.Status.FAILED
    latest.last_error_message = "Transação recusada por simulação do desenvolvedor."
    latest.save(update_fields=["status", "last_error_message", "updated_at"])

    record_event(
        tipo="simulacao_dev_recusado",
        descricao=f"Recusa forçada pelo Desenvolvedor {request.user.name or request.user.email}.",
        pagamento=latest,
        dados={"user": request.user.email},
    )
    return JsonResponse({"success": True, "message": "Falha simulada com sucesso."})


@login_required
@require_POST
def order_stone_dev_reprocess_webhook(request, pk: int) -> JsonResponse:
    """Ação rápida de Dev: reprocessa o último webhook recebido para o pedido."""
    dev_only_check(request.user)
    order = get_object_or_404(Order, pk=pk)

    from apps.payments.models import StoneLogIntegracao
    from apps.payments.stone.services.payments import process_stone_webhook
    from django.db.models import Q

    last_webhook_log = StoneLogIntegracao.objects.filter(
        tipo_evento="webhook_recebido"
    ).filter(
        Q(order_id__icontains=order.number) |
        Q(request_body__icontains=order.number)
    ).order_by("-timestamp").first()

    if not last_webhook_log or not last_webhook_log.request_body:
        return JsonResponse({"success": False, "error": "Nenhum webhook prévio encontrado para reprocessar."}, status=404)

    if last_webhook_log.webhook_event_id:
        StoneLogIntegracao.objects.filter(
            webhook_event_id=last_webhook_log.webhook_event_id,
            tipo_evento="webhook_processado_sucesso"
        ).delete()

    res = process_stone_webhook(last_webhook_log.request_body, headers=last_webhook_log.request_headers)
    return JsonResponse({"success": True, "result": res})


@login_required
def order_stone_dev_ping(request, pk: int) -> JsonResponse:
    """Testa conectividade real com a API da Stone V5 e calcula a latência."""
    dev_only_check(request.user)
    from apps.payments.stone.services.stone import StoneService
    from django.conf import settings
    from time import perf_counter

    service = StoneService()
    start = perf_counter()
    try:
        res = service.test_connectivity()
        latency = int((perf_counter() - start) * 1000)
        return JsonResponse({
            "success": True,
            "latency_ms": latency,
            "environment": settings.STONE_ENVIRONMENT,
            "http_status": 200,
            "response_summary": res,
        })
    except Exception as exc:
        latency = int((perf_counter() - start) * 1000)
        return JsonResponse({
            "success": False,
            "latency_ms": latency,
            "environment": settings.STONE_ENVIRONMENT,
            "error": str(exc),
        }, status=502)
