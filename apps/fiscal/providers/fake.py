"""Emissor falso para desenvolvimento e testes: nunca fala com o governo.

Autoriza na hora e gera uma chave de acesso de 50 dígitos derivada da referência da DPS.
Os testes trocam o comportamento com ``FakeFiscalProvider.next_results`` (fila de resultados).
"""
from __future__ import annotations

import hashlib
from typing import Any

from .base import AUTHORIZED, CANCELLED, NOT_FOUND, ProviderResult


class FakeFiscalProvider:
    name = "fake"
    next_results: list[ProviderResult] = []
    issued: dict[str, ProviderResult] = {}
    calls: list[tuple[str, str]] = []

    def __init__(self, environment: str):
        self.environment = environment

    @classmethod
    def reset(cls) -> None:
        cls.next_results = []
        cls.issued = {}
        cls.calls = []

    @staticmethod
    def _key(reference: str) -> str:
        digits = str(int(hashlib.sha256(reference.encode()).hexdigest(), 16))
        return (digits * 2)[:50]

    def emit(self, payload: dict[str, Any], *, reference: str) -> ProviderResult:
        self.calls.append(("emit", reference))
        if self.next_results:
            result = self.next_results.pop(0)
        else:
            key = self._key(reference)
            number = str(len(self.issued) + 1)
            xml = (f'<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse"><infNFSe Id="NFS{key}"><nNFSe>{number}</nNFSe>'
                   f'</infNFSe></NFSe>').encode()
            result = ProviderResult(status=AUTHORIZED, access_key=key, number=number, xml=xml, message="Autorizada (simulação).")
        if result.status == AUTHORIZED:
            self.issued[reference] = result
        return result

    def status(self, reference: str, *, access_key: str = "") -> ProviderResult:
        self.calls.append(("status", reference))
        if reference in self.issued:
            return self.issued[reference]
        return ProviderResult(status=NOT_FOUND, message="Nenhuma NFS-e para esta DPS.")

    def cancel(self, access_key: str, *, reason_code: str, reason: str, payload: dict[str, Any]) -> ProviderResult:
        self.calls.append(("cancel", access_key))
        if self.next_results:
            return self.next_results.pop(0)
        return ProviderResult(status=CANCELLED, access_key=access_key, message="Cancelada (simulação).")

    def download(self, access_key: str, kind: str) -> bytes:
        self.calls.append(("download", access_key))
        return b""  # força o DANFSe gerado pelo sistema
