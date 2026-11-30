"""B1 (opcional, cron a cada 5 min): reenvia/consulta NFS-e que ficaram pendentes, com erro ou em timeout.

Antes de reenviar uma DPS, consulta se ela já virou nota — nunca gera duas NFS-e para o mesmo pedido.
Seguro para rodar em paralelo (cada documento é "alugado" antes do envio).
"""
from django.core.management.base import BaseCommand

from apps.fiscal.services import process_pending


class Command(BaseCommand):
    help = "Reenvia/consulta as NFS-e pendentes, com erro temporário ou aguardando cancelamento."

    def add_arguments(self, parser):
        parser.add_argument("--limite", type=int, default=50)

    def handle(self, *args, **options):
        counts = process_pending(limit=options["limite"])
        self.stdout.write(f"NFS-e verificadas: {counts['verificadas']}; autorizadas: {counts['autorizadas']}.")
