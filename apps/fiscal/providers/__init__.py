"""Escolha do emissor de NFS-e (B1). ``settings.FISCAL_PROVIDER``: "nfse_nacional" (padrão) ou "fake"."""
from __future__ import annotations

from django.conf import settings

from .base import FiscalProvider


def get_provider(environment: str) -> FiscalProvider:
    name = (getattr(settings, "FISCAL_PROVIDER", "nfse_nacional") or "nfse_nacional").lower()
    if name == "fake":
        from .fake import FakeFiscalProvider

        return FakeFiscalProvider(environment)
    from .nfse_nacional import NfseNacionalProvider

    return NfseNacionalProvider(environment)
