"""Lembrete do gabinete na vespera (cron de hora em hora).

Para cada gabinete agendado que comeca nas proximas 24h e ainda nao teve lembrete,
enfileira a mensagem para a pessoa (texto livre na janela de 24h; fora dela, o
template "Lembrete do gabinete"). O resultado fica no registro do gabinete, na ficha.
"""
from django.core.management.base import BaseCommand

from apps.acolhimento import gabinete_avisos


class Command(BaseCommand):
    help = 'Enfileira o lembrete dos gabinetes das proximas 24h.'

    def handle(self, *args, **options):
        for registro, resultado in gabinete_avisos.lembrar_gabinetes():
            self.stdout.write(f'Gabinete {registro.pk} ({registro.data:%d/%m} {registro.hora:%H:%M}): {resultado}')
