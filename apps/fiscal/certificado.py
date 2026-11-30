"""Certificado digital A1 (.pfx) da empresa para a NFS-e (B1).

O Emissor Nacional não tem "painel do provedor" que assine por nós: a DPS é assinada e a conexão
(TLS mútuo) é aberta com o certificado A1 da empresa. Por isso ele fica no cofre de chaves
(``apps/integracoes``), criptografado com Fernet, junto da senha. Nunca vai para log, histórico,
auditoria ou disco de forma permanente: para o TLS mútuo é gravado um PEM temporário (permissão 600)
que é apagado logo depois da chamada.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone

from apps.integracoes import cofre

from .providers.base import FiscalConfigError

PFX_KEY = "NFSE_CERTIFICADO_PFX"
PASSWORD_KEY = "NFSE_CERTIFICADO_SENHA"
INFO_KEY = "NFSE_CERTIFICADO_INFO"
MAX_PFX_BYTES = 64 * 1024
EXPIRY_WARNING_DAYS = 30


@dataclass
class CertificateInfo:
    subject: str
    issuer: str
    not_after: datetime
    document: str = ""

    @property
    def days_left(self) -> int:
        return (self.not_after - datetime.now(dt_timezone.utc)).days

    @property
    def expired(self) -> bool:
        return self.days_left < 0

    @property
    def expiring_soon(self) -> bool:
        return self.days_left <= EXPIRY_WARNING_DAYS


def _load_pkcs12(pfx: bytes, password: str):
    from cryptography.hazmat.primitives.serialization import pkcs12

    try:
        key, cert, chain = pkcs12.load_key_and_certificates(pfx, (password or "").encode() or None)
    except ValueError as exc:
        raise FiscalConfigError("Não foi possível abrir o certificado: confira o arquivo .pfx e a senha.") from exc
    if key is None or cert is None:
        raise FiscalConfigError("O arquivo .pfx não tem a chave privada e o certificado.")
    return key, cert, list(chain or [])


def _info_from_cert(cert) -> CertificateInfo:
    import re

    from cryptography.x509.oid import NameOID

    def common_name(name) -> str:
        values = name.get_attributes_for_oid(NameOID.COMMON_NAME)
        return values[0].value if values else name.rfc4514_string()

    subject = common_name(cert.subject)
    match = re.search(r"(\d{14}|\d{11})", subject)
    return CertificateInfo(
        subject=subject, issuer=common_name(cert.issuer),
        not_after=cert.not_valid_after_utc, document=match.group(1) if match else "",
    )


def save_certificate(pfx: bytes, password: str, user) -> CertificateInfo:
    """Valida e guarda o .pfx e a senha no cofre. Devolve só titular/validade para exibição."""
    from apps.integracoes.models import ChaveIntegracao

    if not pfx:
        raise FiscalConfigError("Envie o arquivo do certificado (.pfx ou .p12).")
    if len(pfx) > MAX_PFX_BYTES:
        raise FiscalConfigError("Arquivo grande demais para um certificado A1.")
    _key, cert, _chain = _load_pkcs12(pfx, password)
    info = _info_from_cert(cert)
    if info.expired:
        raise FiscalConfigError(f"Este certificado venceu em {info.not_after:%d/%m/%Y}.")
    meta = json.dumps({"subject": info.subject, "issuer": info.issuer, "not_after": info.not_after.isoformat(), "document": info.document})
    for name, value, final in (
        (PFX_KEY, base64.b64encode(pfx).decode(), "A1"),
        (PASSWORD_KEY, password or "", "****"),
        (INFO_KEY, meta, info.not_after.strftime("%y%m")),
    ):
        ChaveIntegracao.objects.update_or_create(
            nome=name, defaults={"valor_cifrado": cofre.cifrar(value), "final": final, "atualizado_por": user},
        )
    return info


def remove_certificate() -> bool:
    from apps.integracoes.models import ChaveIntegracao

    deleted, _ = ChaveIntegracao.objects.filter(nome__in=[PFX_KEY, PASSWORD_KEY, INFO_KEY]).delete()
    return bool(deleted)


def _read(name: str) -> str | None:
    from apps.integracoes.models import ChaveIntegracao

    record = ChaveIntegracao.objects.filter(nome=name).first()
    if record is None:
        return None
    return cofre.decifrar(record.valor_cifrado)


def certificate_info() -> CertificateInfo | None:
    raw = _read(INFO_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return CertificateInfo(data["subject"], data["issuer"], datetime.fromisoformat(data["not_after"]), data.get("document", ""))
    except (ValueError, KeyError):
        return None


def load_certificate():
    """(chave privada, certificado, cadeia) do cofre, ou erro claro para a equipe."""
    pfx_b64 = _read(PFX_KEY)
    if not pfx_b64:
        raise FiscalConfigError("Certificado digital A1 não cadastrado. Um desenvolvedor precisa enviá-lo em Chaves de integração.")
    password = _read(PASSWORD_KEY) or ""
    key, cert, chain = _load_pkcs12(base64.b64decode(pfx_b64), password)
    if _info_from_cert(cert).expired:
        raise FiscalConfigError("O certificado digital A1 está vencido. Envie um novo em Chaves de integração.")
    return key, cert, chain


@contextlib.contextmanager
def temporary_pem():
    """Arquivos PEM (certificado+cadeia e chave) para o TLS mútuo, apagados ao sair."""
    from cryptography.hazmat.primitives import serialization

    key, cert, chain = load_certificate()
    cert_pem = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in [cert, *chain])
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    paths = []
    try:
        for content in (cert_pem, key_pem):
            fd, path = tempfile.mkstemp(prefix="pf-nfse-", suffix=".pem")
            paths.append(path)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.chmod(path, 0o600)
        yield paths[0], paths[1]
    finally:
        for path in paths:
            with contextlib.suppress(OSError):
                os.remove(path)
