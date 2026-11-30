"""Emissor Nacional da NFS-e (Sefin Nacional + ADN), chamado direto, sem provedor terceirizado (B1/P1.1).

Conferido em 30/11/2026 — ver ``docs/fiscal/nfse-nacional.md``:
- Manual dos Contribuintes, "Guia para utilização das API's do Emissor Público Nacional" (gov.br/nfse);
- contrato OpenAPI da Sefin Nacional (Produção Restrita), cópia conferida com certificado ICP-Brasil.

Endpoints usados (JSON; documentos XML em GZip + Base64; TLS mútuo com o certificado A1; HTTP/1.1):
- ``POST /nfse``                       {"dpsXmlGZipB64"} → 201 {chaveAcesso, idDps, nfseXmlGZipB64, alertas[]}
                                                         400/403/500 {idDPS, erros[{codigo, descricao, complemento}]}
- ``GET  /dps/{id}``                   → 200 {chaveAcesso} | 404 (nenhuma NFS-e para a DPS)
- ``GET  /nfse/{chaveAcesso}``         → 200 {nfseXmlGZipB64}
- ``POST /nfse/{chaveAcesso}/eventos`` {"pedidoRegistroEventoXmlGZipB64"} → 201 {eventoXmlGZipB64} | 400 {erro}
- ADN ``GET /danfse/{chaveAcesso}``    → PDF (serviço suspenso pela NT 008/2026; sem ele o sistema gera o DANFSe).
Não há webhook: a situação vem na resposta ou numa consulta.
"""
from __future__ import annotations

import json
import logging
import socket
import ssl
import urllib.error
import urllib.request
from typing import Any

from django.conf import settings
from django.utils import timezone

from .. import certificado, nfse_xml
from .base import AUTHORIZED, CANCELLED, ERROR, NOT_FOUND, REJECTED, FiscalConfigError, ProviderResult

logger = logging.getLogger("fiscal")

URLS = {
    "homologacao": {
        "sefin": "https://sefin.producaorestrita.nfse.gov.br/SefinNacional",
        "danfse": "https://adn.producaorestrita.nfse.gov.br/danfse",
    },
    "producao": {
        "sefin": "https://sefin.nfse.gov.br/SefinNacional",
        "danfse": "https://adn.nfse.gov.br/danfse",
    },
}
MAX_RESPONSE_BYTES = 10 * 1024 * 1024


def _errors(data: dict[str, Any]) -> list[dict[str, str]]:
    """Normaliza ``erros[]`` (POST /nfse) e ``erro`` (demais rotas), aceitando maiúsculas/minúsculas."""
    raw = data.get("erros") or data.get("Erros") or data.get("erro") or data.get("Erro") or []
    if isinstance(raw, dict):
        raw = [raw]
    result = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        lower = {str(k).lower(): v for k, v in item.items()}
        result.append({
            "codigo": str(lower.get("codigo") or ""),
            "descricao": str(lower.get("descricao") or ""),
            "complemento": str(lower.get("complemento") or ""),
        })
    return result


def friendly_message(errors: list[dict[str, str]], fallback: str) -> str:
    if not errors:
        return fallback
    parts = []
    for e in errors[:3]:
        text = e["descricao"] or "Rejeição sem descrição"
        if e["complemento"]:
            text += f" ({e['complemento']})"
        parts.append(f"{e['codigo']}: {text}" if e["codigo"] else text)
    return "A Sefin Nacional recusou a nota: " + " | ".join(parts)


def _summary(data: dict[str, Any]) -> dict[str, Any]:
    """Resumo seguro da resposta para guardar (sem XML compactado nem nada sensível)."""
    keep = ("tipoAmbiente", "versaoAplicativo", "dataHoraProcessamento", "idDps", "idDPS", "chaveAcesso")
    summary = {k: data[k] for k in keep if k in data}
    if data.get("alertas"):
        summary["alertas"] = _errors({"erros": data["alertas"]})
    errors = _errors(data)
    if errors:
        summary["erros"] = errors
    return summary


class NfseNacionalProvider:
    name = "nfse_nacional"

    def __init__(self, environment: str):
        if environment not in URLS:
            raise FiscalConfigError("Ambiente da NFS-e inválido.")
        self.environment = environment
        self.urls = URLS[environment]
        self.timeout = int(getattr(settings, "FISCAL_HTTP_TIMEOUT", 20))

    @property
    def environment_code(self) -> str:
        return "1" if self.environment == "producao" else "2"

    # ----- HTTP com TLS mútuo -----
    def _request(self, method: str, url: str, body: dict[str, Any] | None = None, accept: str = "application/json"):
        """Devolve (status HTTP, bytes). Erros de rede viram ``OSError``/``TimeoutError``."""
        with certificado.temporary_pem() as (cert_path, key_path):
            context = ssl.create_default_context()
            context.load_cert_chain(certfile=cert_path, keyfile=key_path)
            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(url, data=data, method=method, headers={
                "Accept": accept, "Content-Type": "application/json", "User-Agent": "PrintFornece-NFSe/1.0",
            })
            try:
                with urllib.request.urlopen(request, timeout=self.timeout, context=context) as response:
                    return response.status, response.read(MAX_RESPONSE_BYTES)
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read(MAX_RESPONSE_BYTES)

    @staticmethod
    def _json(content: bytes) -> dict[str, Any]:
        try:
            data = json.loads(content.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _authorized(self, data: dict[str, Any], http_status: int) -> ProviderResult:
        xml = nfse_xml.ungzip_b64(data["nfseXmlGZipB64"]) if data.get("nfseXmlGZipB64") else b""
        parsed = nfse_xml.parse_nfse(xml) if xml else {}
        return ProviderResult(
            status=AUTHORIZED, access_key=data.get("chaveAcesso") or parsed.get("access_key", ""),
            number=parsed.get("number", ""), xml=xml, message="NFS-e autorizada.",
            errors=_errors({"erros": data.get("alertas") or []}), raw=_summary(data), http_status=http_status,
        )

    # ----- interface -----
    def emit(self, payload: dict[str, Any], *, reference: str) -> ProviderResult:
        key, cert, _chain = certificado.load_certificate()
        root = nfse_xml.build_dps(payload)
        nfse_xml.validate(root, "DPS_v1.01.xsd")
        signed = nfse_xml.sign(root, key, cert)
        nfse_xml.validate(signed, "DPS_v1.01.xsd")
        body = {"dpsXmlGZipB64": nfse_xml.gzip_b64(nfse_xml.to_bytes(signed))}
        try:
            status, content = self._request("POST", f"{self.urls['sefin']}/nfse", body)
        except (OSError, TimeoutError, socket.timeout) as exc:
            logger.warning("NFS-e: falha de comunicação ao enviar a DPS %s: %s", reference, type(exc).__name__)
            return ProviderResult(status=ERROR, message="Sem resposta da Sefin Nacional (rede ou tempo esgotado). Vamos tentar de novo.")
        data = self._json(content)
        if status in (200, 201):
            return self._authorized(data, status)
        errors = _errors(data)
        if status in (400, 403, 422):
            fallback = "Certificado digital recusado pela Sefin Nacional." if status == 403 else "A Sefin Nacional recusou a nota."
            return ProviderResult(status=REJECTED, errors=errors, message=friendly_message(errors, fallback), raw=_summary(data), http_status=status)
        return ProviderResult(status=ERROR, errors=errors, message=friendly_message(errors, f"A Sefin Nacional respondeu {status}. Vamos tentar de novo."),
                              raw=_summary(data), http_status=status)

    def status(self, reference: str, *, access_key: str = "") -> ProviderResult:
        try:
            if not access_key:
                status, content = self._request("GET", f"{self.urls['sefin']}/dps/{reference}")
                data = self._json(content)
                if status == 404:
                    return ProviderResult(status=NOT_FOUND, message="Nenhuma NFS-e gerada para esta DPS.", raw=_summary(data), http_status=status)
                if status != 200 or not data.get("chaveAcesso"):
                    return ProviderResult(status=ERROR, message=friendly_message(_errors(data), f"Consulta da DPS respondeu {status}."), raw=_summary(data), http_status=status)
                access_key = data["chaveAcesso"]
            status, content = self._request("GET", f"{self.urls['sefin']}/nfse/{access_key}")
        except (OSError, TimeoutError, socket.timeout) as exc:
            logger.warning("NFS-e: falha de comunicação na consulta %s: %s", reference, type(exc).__name__)
            return ProviderResult(status=ERROR, message="Sem resposta da Sefin Nacional na consulta.")
        data = self._json(content)
        if status == 200:
            data.setdefault("chaveAcesso", access_key)
            return self._authorized(data, status)
        if status == 404:
            return ProviderResult(status=NOT_FOUND, message="NFS-e não encontrada.", http_status=status)
        return ProviderResult(status=ERROR, message=friendly_message(_errors(data), f"Consulta da NFS-e respondeu {status}."), raw=_summary(data), http_status=status)

    def cancel(self, access_key: str, *, reason_code: str, reason: str, payload: dict[str, Any]) -> ProviderResult:
        key, cert, _chain = certificado.load_certificate()
        when = timezone.localtime().replace(microsecond=0).isoformat()
        root = nfse_xml.build_cancel_request(
            environment_code=self.environment_code, author_cnpj=payload["prestador"]["CNPJ"], access_key=access_key,
            reason_code=reason_code, reason=reason, when=when,
        )
        signed = nfse_xml.sign(root, key, cert)
        nfse_xml.validate(signed, "pedRegEvento_v1.01.xsd")
        body = {"pedidoRegistroEventoXmlGZipB64": nfse_xml.gzip_b64(nfse_xml.to_bytes(signed))}
        try:
            status, content = self._request("POST", f"{self.urls['sefin']}/nfse/{access_key}/eventos", body)
        except (OSError, TimeoutError, socket.timeout) as exc:
            logger.warning("NFS-e: falha de comunicação ao cancelar %s: %s", access_key[-6:], type(exc).__name__)
            return ProviderResult(status=ERROR, message="Sem resposta da Sefin Nacional no cancelamento. Tente de novo.")
        data = self._json(content)
        if status in (200, 201):
            return ProviderResult(status=CANCELLED, access_key=access_key, message="NFS-e cancelada.", raw=_summary(data), http_status=status)
        errors = _errors(data)
        if any(e["codigo"].upper() == "E1102" for e in errors):  # já cancelada
            return ProviderResult(status=CANCELLED, access_key=access_key, message="A NFS-e já estava cancelada.", raw=_summary(data), http_status=status)
        kind = REJECTED if status in (400, 401, 403, 422) else ERROR
        return ProviderResult(status=kind, errors=errors, message=friendly_message(errors, f"Cancelamento recusado ({status})."), raw=_summary(data), http_status=status)

    def download(self, access_key: str, kind: str) -> bytes:
        """PDF oficial (DANFSe) do ADN ou XML da Sefin. Vazio quando indisponível."""
        try:
            if kind == "pdf":
                status, content = self._request("GET", f"{self.urls['danfse']}/{access_key}", accept="application/pdf")
                return content if status == 200 and content.startswith(b"%PDF") else b""
            result = self.status("", access_key=access_key)
            return result.xml
        except (OSError, TimeoutError, socket.timeout, FiscalConfigError):
            return b""
