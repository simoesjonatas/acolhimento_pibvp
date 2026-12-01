"""Verifica a saude do envio e avisa os administradores no WhatsApp (cron a cada 10 min).

- fila parada: mensagens pendentes ha mais de 30 min com o processamento automatico ligado;
- falhas em sequencia: as ultimas 5 saidas falharam (a mais recente nas ultimas 2h).

Cada alerta se repete no maximo a cada 6h (ver apps/acolhimento/alertas.py).
"""
from django.core.management.base import BaseCommand

from apps.acolhimento import alertas


class Command(BaseCommand):
    help = 'Verifica fila e falhas de envio e manda alerta aos administradores.'

    def handle(self, *args, **options):
        for verificar in (alertas.verificar_fila, alertas.verificar_falhas):
            alerta = verificar()
            if alerta is not None:
                self.stdout.write(f'Alerta {alerta.chave}: {alerta.mensagem} [{alerta.resultado}]')
