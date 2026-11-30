"""Telas e ações da NFS-e (B1). Views só chamam o serviço e traduzem exceções (padrão de production/views.py)."""
from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.permissions import require_dev
from apps.audit.services import record_audit
from apps.orders.models import Order
from apps.orders.services import require_order_access

from . import certificado, services
from .models import FiscalDocument
from .providers.base import FiscalConfigError


def _wants_json(request) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", "")


def _detail(pk: int):
    return redirect("production:detail", pk=pk)


def _doc_json(doc: FiscalDocument) -> dict:
    return {
        "id": doc.pk, "status": doc.status, "status_label": doc.get_status_display(), "badge": doc.badge_label,
        "number": doc.number, "message": doc.error_message,
    }


def _respond(request, order_id: int, *, ok: bool, message: str, status: int = 200, doc=None, link: str = "", link_label: str = "", extra=None):
    if _wants_json(request):
        data = {"ok": ok, "message": message, "link": link, "link_label": link_label, **(extra or {})}
        if doc is not None:
            data["document"] = _doc_json(doc)
        return JsonResponse(data, status=status)
    if ok:
        messages.success(request, message)
    elif link:
        messages.error(request, format_html('{} <a href="{}">{}</a>', message, link, link_label or "Abrir"))
    else:
        messages.error(request, message)
    return _detail(order_id)


def _run(request, order_id: int, action, success):
    try:
        doc = action()
    except (Order.DoesNotExist, FiscalDocument.DoesNotExist):
        return _respond(request, order_id, ok=False, message="Não encontrado.", status=404)
    except PermissionDenied as exc:
        return _respond(request, order_id, ok=False, message=str(exc) or "Acesso negado.", status=403)
    except services.FiscalError as exc:
        return _respond(request, order_id, ok=False, message=exc.messages[0], status=422, link=exc.link, link_label=exc.link_label)
    except ValidationError as exc:
        return _respond(request, order_id, ok=False, message=exc.messages[0], status=422)
    message = success(doc)
    ok = doc.status not in (FiscalDocument.Status.REJECTED, FiscalDocument.Status.ERROR)
    return _respond(request, order_id, ok=ok, message=message, status=200, doc=doc)


def _result_message(doc: FiscalDocument) -> str:
    if doc.status == FiscalDocument.Status.AUTHORIZED:
        return f"{doc.badge_label} autorizada."
    if doc.status in (FiscalDocument.Status.REJECTED, FiscalDocument.Status.ERROR):
        return doc.error_message or "A NFS-e não foi autorizada."
    if doc.status == FiscalDocument.Status.CANCELLED:
        return "NFS-e cancelada."
    return "NFS-e enviada; aguardando a Sefin Nacional."


@login_required
@require_GET
def preview_view(request, order_pk: int):
    """Texto da confirmação do botão: valor, cliente, CPF/CNPJ mascarado e o que falta pagar."""
    order = get_object_or_404(Order.objects.select_related("cliente"), pk=order_pk)
    require_order_access(request.user, order)
    if not services.can_operate(request.user):
        return JsonResponse({"ok": False, "message": "Acesso negado."}, status=403)
    from apps.business.models import BusinessSettings

    try:
        services.check_ready(order, BusinessSettings.load())
        data = services.preview(order)
    except services.FiscalError as exc:
        return JsonResponse({"ok": False, "message": exc.messages[0], "link": exc.link, "link_label": exc.link_label}, status=422)
    return JsonResponse({
        "ok": True, "amount": services.brl(data.amount), "client_name": data.client_name,
        "document": data.document_masked, "unpaid": services.brl(data.unpaid) if data.unpaid > 0 else "",
    })


@login_required
@require_POST
def emit_view(request, order_pk: int):
    return _run(request, order_pk, lambda: services.emit(order_id=order_pk, actor=request.user, request=request), _result_message)


def _doc_for(request, pk: int) -> FiscalDocument:
    doc = get_object_or_404(FiscalDocument.objects.select_related("order"), pk=pk)
    require_order_access(request.user, doc.order)
    return doc


@login_required
@require_POST
def retry_view(request, pk: int):
    doc = _doc_for(request, pk)
    return _run(request, doc.order_id, lambda: services.retry(document_id=pk, actor=request.user, request=request), _result_message)


@login_required
@require_POST
def refresh_view(request, pk: int):
    doc = _doc_for(request, pk)
    return _run(request, doc.order_id, lambda: services.refresh(document_id=pk, actor=request.user), _result_message)


@login_required
@require_POST
def cancel_view(request, pk: int):
    doc = _doc_for(request, pk)
    reason = request.POST.get("reason", "")
    code = request.POST.get("reason_code", "1")
    return _run(request, doc.order_id,
                lambda: services.cancel(document_id=pk, actor=request.user, reason=reason, reason_code=code, request=request),
                lambda d: "NFS-e cancelada." if d.status == FiscalDocument.Status.CANCELLED else "Cancelamento registrado: a NFS-e será cancelada assim que for autorizada.")


@login_required
@require_POST
def send_client_view(request, pk: int):
    doc = _doc_for(request, pk)
    host = request.build_absolute_uri("/")[:-1]
    try:
        result = services.send_to_client(document_id=pk, actor=request.user, host=host)
    except services.FiscalError as exc:
        return _respond(request, doc.order_id, ok=False, message=exc.messages[0], status=422)
    if result["sent"]:
        return _respond(request, doc.order_id, ok=True, message=result["message"])
    if _wants_json(request):
        return JsonResponse({"ok": False, "message": result["message"], "fallback_url": result["fallback_url"]}, status=200)
    if result["fallback_url"]:
        messages.warning(request, format_html('{} <a href="{}" target="_blank" rel="noopener">Enviar pelo seu WhatsApp</a>', result["message"], result["fallback_url"]))
    else:
        messages.warning(request, result["message"])
    return _detail(doc.order_id)


def _file_response(doc: FiscalDocument, kind: str):
    if kind == "pdf":
        content = services.ensure_pdf(doc)
        if not content:
            raise Http404
        doc.refresh_from_db(fields=["pdf_file"])
        return FileResponse(doc.pdf_file.open("rb"), content_type="application/pdf", filename=f"NFS-e-{doc.number or doc.pk}.pdf")
    if not doc.xml_file:
        raise Http404
    return FileResponse(doc.xml_file.open("rb"), content_type="application/xml", as_attachment=True, filename=f"NFS-e-{doc.number or doc.pk}.xml")


@login_required
@require_GET
def download_view(request, pk: int, kind: str):
    doc = _doc_for(request, pk)
    if doc.status not in (FiscalDocument.Status.AUTHORIZED, FiscalDocument.Status.CANCELLED):
        raise Http404
    return _file_response(doc, kind)


@require_GET
def public_pdf_view(request, token):
    """Link enviado ao cliente: token aleatório (UUID4) de UMA nota, só enquanto ela estiver autorizada."""
    doc = get_object_or_404(FiscalDocument.objects.select_related("order"), public_token=token, status=FiscalDocument.Status.AUTHORIZED)
    return _file_response(doc, "pdf")


@login_required
@require_POST
def certificate_view(request):
    """Upload/remoção do certificado A1 (só desenvolvedores, como as demais chaves)."""
    require_dev(request.user)
    if request.POST.get("remover"):
        if certificado.remove_certificate():
            record_audit(request.user, "nfse_certificado_removido", "ChaveIntegracao", request=request)
            messages.success(request, "Certificado da NFS-e removido.")
        return redirect("integracoes:chaves")
    upload = request.FILES.get("certificado")
    password = request.POST.get("senha", "")
    try:
        info = certificado.save_certificate(upload.read() if upload else b"", password, request.user)
    except FiscalConfigError as exc:
        messages.error(request, str(exc))
        return redirect("integracoes:chaves")
    record_audit(request.user, "nfse_certificado_salvo", "ChaveIntegracao",
                 after={"titular": info.subject, "validade": info.not_after.date().isoformat()}, request=request)
    messages.success(request, f"Certificado salvo: {info.subject}, válido até {info.not_after:%d/%m/%Y}.")
    return redirect("integracoes:chaves")
