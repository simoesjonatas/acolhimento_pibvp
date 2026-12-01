"""Manda um alerta aos administradores (usado pelo deploy/backup_banco.sh).

    python manage.py alertar_admin backup "O backup diario do banco falhou."
"""
from django.core.management.base import BaseCommand

from apps.acolhimento import alertas


class Command(BaseCommand):
    help = 'Manda um alerta do sistema no WhatsApp de quem marcou "Recebe alertas do sistema".'

    def add_arguments(self, parser):
        parser.add_argument('chave', help='Identifica o alerta (o mesmo nao se repete antes de 6h).')
        parser.add_argument('mensagem')
        parser.add_argument('--forcar', action='store_true', help='Manda mesmo se o alerta foi enviado ha pouco.')

    def handle(self, *args, **options):
        alerta = alertas.alertar(options['chave'], options['mensagem'], forcar=options['forcar'])
        if alerta is None:
            self.stdout.write('Alerta repetido (ja enviado nas ultimas horas) ou nao registrado.')
        else:
            self.stdout.write(f'Alerta registrado: {alerta.resultado}')
