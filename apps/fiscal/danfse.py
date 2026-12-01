"""DANFSe simplificado gerado pelo sistema a partir do XML autorizado (B1).

O PDF oficial do ADN foi suspenso pela NT 008/2026. Quando ele não vem, geramos este documento
auxiliar com os dados da nota autorizada e a chave de acesso para consulta pública.
"""
from __future__ import annotations

import io
from decimal import Decimal

from django.utils import timezone


def render(document) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    payload = document.payload_snapshot or {}
    toma = payload.get("tomador", {})
    prest = payload.get("prestador", {})
    serv = payload.get("servico", {})
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    y = height - 20 * mm

    def line(text: str, size: int = 10, bold: bool = False, gap: float = 6):
        nonlocal y
        pdf.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        pdf.drawString(18 * mm, y, text[:110])
        y -= gap * mm

    line("DANFSe - Documento Auxiliar da NFS-e", 15, True, 8)
    if document.is_homologation:
        line("AMBIENTE DE TESTES (PRODUÇÃO RESTRITA) - SEM VALOR FISCAL", 11, True, 8)
    line(f"NFS-e nº {document.number or '-'}    Emitida em {timezone.localtime(document.issued_at or document.created_at):%d/%m/%Y %H:%M}", 11, True)
    line(f"Chave de acesso: {document.access_key}", 9)
    line("Consulte a autenticidade no portal nacional da NFS-e (www.nfse.gov.br) com a chave de acesso.", 9, gap=9)
    line("PRESTADOR", 10, True)
    line(f"CNPJ {prest.get('CNPJ', '')}    IM {prest.get('IM', '-')}", 10, gap=9)
    line("TOMADOR", 10, True)
    line(f"{toma.get('xNome', '')}", 10)
    line(f"{toma.get('tipo', '')} {toma.get('documento', '')}", 10, gap=9)
    line("SERVIÇO", 10, True)
    line(f"Código de tributação nacional: {serv.get('cTribNac', '')}", 10)
    for text in (serv.get("xDescServ") or "").splitlines()[:25]:
        line(text, 9, gap=5)
    y -= 4 * mm
    line(f"VALOR DO SERVIÇO: R$ {Decimal(document.amount):.2f}".replace(".", ","), 12, True, 9)
    line(f"Pedido Print Fornece #{document.order.number}", 9)
    line("Documento auxiliar gerado pelo sistema a partir do XML autorizado pela Sefin Nacional.", 8)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()
