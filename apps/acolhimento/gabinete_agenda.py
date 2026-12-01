"""Agenda da semana do gabinete pastoral (tela para pastores e administradores).

Mostra os gabinetes AGENDADOS de segunda a domingo, por dia e horario, com a
situacao de cada um:
- realizado: a pessoa tem um gabinete realizado registrado depois deste agendamento;
- remarcado: existe um agendamento mais novo para a mesma pessoa;
- agendado: continua valendo.
"""
from __future__ import annotations

from datetime import date, timedelta

from django.utils import timezone

from apps.acolhimento.models import RegistroGabinete
from apps.acolhimento.visibilidade import filtrar_por_pessoa

DIAS = ['Segunda', 'Terça', 'Quarta', 'Quinta', 'Sexta', 'Sábado', 'Domingo']


def inicio_da_semana(referencia: date) -> date:
    return referencia - timedelta(days=referencia.weekday())


def _situacao(registro: RegistroGabinete, depois: list[RegistroGabinete]) -> str:
    if any(outro.tipo == RegistroGabinete.Tipo.REALIZADO for outro in depois):
        return 'realizado'
    if any(outro.tipo == RegistroGabinete.Tipo.AGENDADO for outro in depois):
        return 'remarcado'
    return 'agendado'


def semana(usuario, referencia: date | None = None, *, so_do_pastor=None) -> dict:
    """Agenda da semana de `referencia`. `so_do_pastor`: usuario para filtrar, ou None (todos)."""
    inicio = inicio_da_semana(referencia or timezone.localdate())
    fim = inicio + timedelta(days=6)
    agendados = filtrar_por_pessoa(
        RegistroGabinete.objects.filter(tipo=RegistroGabinete.Tipo.AGENDADO, data__range=(inicio, fim)),
        usuario,
    ).select_related('pessoa', 'pastor').order_by('data', 'hora', 'pk')
    if so_do_pastor is not None:
        agendados = agendados.filter(pastor=so_do_pastor)
    agendados = list(agendados)

    # Registros feitos depois de cada agendamento, para saber se foi realizado ou remarcado.
    pessoas = {registro.pessoa_id for registro in agendados}
    posteriores: dict[int, list[RegistroGabinete]] = {}
    for outro in RegistroGabinete.objects.filter(pessoa_id__in=pessoas).only('pk', 'pessoa_id', 'tipo', 'criado_em'):
        posteriores.setdefault(outro.pessoa_id, []).append(outro)

    dias = [{'data': inicio + timedelta(days=i), 'nome': DIAS[i], 'itens': []} for i in range(7)]
    totais = {'agendado': 0, 'realizado': 0, 'remarcado': 0}
    hoje = timezone.localdate()
    for registro in agendados:
        depois = [o for o in posteriores.get(registro.pessoa_id, []) if o.criado_em > registro.criado_em]
        situacao = _situacao(registro, depois)
        totais[situacao] += 1
        dias[(registro.data - inicio).days]['itens'].append({'registro': registro, 'situacao': situacao})
    for dia in dias:
        dia['hoje'] = dia['data'] == hoje
    return {
        'inicio': inicio,
        'fim': fim,
        'anterior': inicio - timedelta(days=7),
        'proxima': inicio + timedelta(days=7),
        'e_esta_semana': inicio == inicio_da_semana(hoje),
        'dias': dias,
        'totais': totais,
        'total': len(agendados),
    }
