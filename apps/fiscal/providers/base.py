"""Interface única dos emissores de NFS-e e resultado normalizado (B1)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

PROCESSING = "processando"
AUTHORIZED = "autorizada"
REJECTED = "rejeitada"
CANCELLED = "cancelada"
ERROR = "erro"          # falha temporária (rede, timeout, 5xx): pode tentar de novo
NOT_FOUND = "nao_encontrada"


class FiscalConfigError(Exception):
    """Configuração/certificado ausente ou inválido: mensagem pronta para a equipe."""


@dataclass
class ProviderResult:
    status: str
    access_key: str = ""
    number: str = ""
    verification_code: str = ""
    xml: bytes = b""
    message: str = ""
    errors: list[dict[str, str]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)  # resumo da resposta, nunca com segredos
    http_status: int | None = None

    @property
    def ok(self) -> bool:
        return self.status in (AUTHORIZED, CANCELLED)


class FiscalProvider(Protocol):
    name: str

    def emit(self, payload: dict[str, Any], *, reference: str) -> ProviderResult: ...

    def status(self, reference: str, *, access_key: str = "") -> ProviderResult: ...

    def cancel(self, access_key: str, *, reason_code: str, reason: str, payload: dict[str, Any]) -> ProviderResult: ...

    def download(self, access_key: str, kind: str) -> bytes: ...
