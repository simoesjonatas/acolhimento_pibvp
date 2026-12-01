"""Alertas do sistema no WhatsApp de quem cuida dele.

Vai para os usuarios com "Recebe alertas do sistema" marcado (so administradores) e
telefone no perfil. Sai direto pela API, sem passar pela fila: um dos alertas e
justamente a fila parada.

- Na Meta vai pelo template ALERTA_SISTEMA (chega a qualquer hora). Sem o template,
  o texto livre so chega se a pessoa escreveu para o numero da igreja nas ultimas 24h.
- O mesmo alerta (mesma `chave`) nao se repete antes de REPETIR_APOS.
- Se o problema for a propria Meta (token vencido, conta bloqueada), o alerta tambem
  nao sai: ele fica registrado em AlertaSistema com o erro.

Quem dispara:
- `deploy/backup_banco.sh`, quando o backup falha (comando `alertar_admin`);
- o cron `verificar_saude`, a cada 10 minutos: fila parada e falhas em sequencia.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.acolhimento import evolution_service, meta_service, template_config
from apps.acolhimento.models import AlertaSistema, TemplateWhatsapp

logger = logging.getLogger(__name__)

TIPO = TemplateWhatsapp.Tipo.ALERTA_SISTEMA
REPETIR_APOS = timedelta(hours=6)
# A Meta recusa template que comeca ou termina com variavel: o link fica no meio.
TEXTO_PADRAO = 'Alerta do acolhimento PIBVP: {mensagem} Confira em {link} assim que puder.'
VARIAVEIS_PADRAO = {'1': '{mensagem}', '2': '{link}'}
TAMANHO_MAXIMO = 300


def destinatarios():
    """Administradores ativos com o alerta ligado e telefone no perfil."""
    return list(
        get_user_model().objects.filter(
            Q(is_staff=True) | Q(is_superuser=True),
            is_active=True,
            perfil__recebe_alertas_sistema=True,
        )
        .exclude(perfil__telefone='')
        .select_related('perfil')
        .order_by('pk')
    )


def _limpar(mensagem: str) -> str:
    # Variavel de template da Meta nao aceita quebra de linha nem tab.
    texto = ' '.join((mensagem or '').split())
    return texto[:TAMANHO_MAXIMO]


def _aplicar(texto: str, valores: dict[str, str]) -> str:
    for chave, valor in valores.items():
        texto = texto.replace('{' + chave + '}', valor)
    return texto


def _link_padrao() -> str:
    return settings.PUBLIC_BASE_URL + reverse('dashboard')


def _enviar(usuario, mensagem: str, link: str) -> str:
    from apps.acolhimento.fila_processor import normalize_phone_br

    valores = {'mensagem': mensagem, 'link': link}
    try:
        destino = normalize_phone_br(usuario.perfil.telefone)
        if template_config.usando_evolution():
            evolution_service.send_whatsapp_text(to_phone=destino, text=_aplicar(TEXTO_PADRAO, valores))
        elif template_config.meta_nome_para(TIPO):
            variaveis = template_config.variaveis_dict_para(TIPO) or VARIAVEIS_PADRAO
            meta_service.send_template(
                to_phone=destino,
                nome=template_config.meta_nome_para(TIPO),
                idioma=template_config.meta_idioma_para(TIPO),
                parametros={str(k): _aplicar(str(v), valores) for k, v in variaveis.items()},
            )
        else:
            texto = template_config.texto_evolution_para(TIPO) or TEXTO_PADRAO
            meta_service.send_text(to_phone=destino, text=_aplicar(texto, valores))
        return f'{usuario.get_username()}: enviado'
    except Exception as exc:  # noqa: BLE001
        logger.warning('Alerta do sistema nao enviado para %s.', usuario.pk, exc_info=True)
        return f'{usuario.get_username()}: falhou ({exc})'[:200]


def recente(chave: str) -> bool:
    return AlertaSistema.objects.filter(chave=chave, criado_em__gte=timezone.now() - REPETIR_APOS).exists()


def alertar(chave: str, mensagem: str, *, link: str | None = None, forcar: bool = False):
    """Registra e manda o alerta. Devolve o AlertaSistema, ou None se foi repetido.

    Nunca levanta excecao: quem chama (cron, script de backup) segue o fluxo.
    """
    try:
        if not forcar and recente(chave):
            return None
        mensagem = _limpar(mensagem)
        alerta = AlertaSistema.objects.create(chave=chave, mensagem=mensagem)
        pessoas = destinatarios()
        if not pessoas:
            resultados = ['ninguem com "Recebe alertas do sistema" e telefone no perfil']
        else:
            resultados = [_enviar(usuario, mensagem, link or _link_padrao()) for usuario in pessoas]
        alerta.resultado = '; '.join(resultados)
        alerta.save(update_fields=['resultado'])
        logger.error('Alerta do sistema (%s): %s | %s', chave, mensagem, alerta.resultado)
        return alerta
    except Exception:  # noqa: BLE001
        logger.exception('Falha ao registrar o alerta do sistema %s.', chave)
        return None


# ---------------------------------------------------------------------------
# Verificacoes do cron `verificar_saude`
# ---------------------------------------------------------------------------
MINUTOS_FILA_PARADA = 30
FALHAS_EM_SEQUENCIA = 5
HORAS_FALHAS_RECENTES = 2


def _link_processamento() -> str:
    return settings.PUBLIC_BASE_URL + reverse('mensagens-processamento')


def _teto_diario_atingido() -> bool:
    from apps.acolhimento.models import ConfiguracaoProcessamentoFila, MensagemContato

    teto = int(ConfiguracaoProcessamentoFila.carregar().teto_diario or 0)
    if teto <= 0:
        return False
    inicio_dia = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    enviadas = MensagemContato.objects.filter(
        direcao=MensagemContato.DirecaoChoices.SAIDA,
        canal=MensagemContato.CanalChoices.WHATSAPP,
        status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
        enviada_em__gte=inicio_dia,
    ).count()
    return enviadas >= teto


def mensagens_paradas() -> int:
    """Saidas que ja deviam ter ido e estao pendentes ha mais de MINUTOS_FILA_PARADA."""
    from apps.acolhimento.models import MensagemContato

    limite = timezone.now() - timedelta(minutes=MINUTOS_FILA_PARADA)
    return (
        MensagemContato.objects.filter(
            direcao=MensagemContato.DirecaoChoices.SAIDA,
            canal=MensagemContato.CanalChoices.WHATSAPP,
            status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
            enfileirada_em__lte=limite,
        )
        .filter(Q(agendada_para__isnull=True) | Q(agendada_para__lte=limite))
        .count()
    )


def verificar_fila():
    """Fila parada com o processamento automatico ligado (desligado, a espera e normal)."""
    from apps.acolhimento.models import ConfiguracaoProcessamentoFila

    if not ConfiguracaoProcessamentoFila.auto_ligado() or _teto_diario_atingido():
        return None
    paradas = mensagens_paradas()
    if not paradas:
        return None
    return alertar(
        'fila_parada',
        f'{paradas} mensagem(ns) do WhatsApp estao paradas na fila ha mais de {MINUTOS_FILA_PARADA} minutos.',
        link=_link_processamento(),
    )


def verificar_falhas():
    """As ultimas FALHAS_EM_SEQUENCIA saidas falharam (e a mais recente e de agora)."""
    from apps.acolhimento.models import ConfiguracaoProcessamentoFila, MensagemContato
    from apps.acolhimento.numero_whatsapp import CODIGO_NAO_ENTREGUE

    ultimas = list(
        MensagemContato.objects.filter(
            canal=MensagemContato.CanalChoices.WHATSAPP,
            direcao=MensagemContato.DirecaoChoices.SAIDA,
            status_fila__in=(MensagemContato.StatusFilaChoices.ENVIADA, MensagemContato.StatusFilaChoices.FALHA),
        )
        .order_by('-atualizado_em', '-id')
        .values('status_fila', 'erro_ultimo_envio', 'atualizado_em')[:FALHAS_EM_SEQUENCIA]
    )
    if len(ultimas) < FALHAS_EM_SEQUENCIA:
        return None
    if any(item['status_fila'] != MensagemContato.StatusFilaChoices.FALHA for item in ultimas):
        return None
    if ultimas[0]['atualizado_em'] < timezone.now() - timedelta(hours=HORAS_FALHAS_RECENTES):
        return None
    erros = [(item['erro_ultimo_envio'] or '').strip() for item in ultimas]
    if all(CODIGO_NAO_ENTREGUE in erro for erro in erros):
        motivo = 'todas para numeros que o WhatsApp nao entrega (confira os telefones).'
    else:
        motivo = f'ultimo erro: {erros[0][:120] or "sem detalhe"}.'
    mensagem = f'As ultimas {FALHAS_EM_SEQUENCIA} mensagens do WhatsApp falharam em sequencia, {motivo}'
    if not ConfiguracaoProcessamentoFila.auto_ligado():
        mensagem += ' O envio automatico esta desligado.'
    return alertar('falhas_seguidas', mensagem, link=_link_processamento())
