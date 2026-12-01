"""Link de questionario pelo WhatsApp, dentro ou fora da janela de 24h.

- Janela aberta (a pessoa escreveu nas ultimas 24h): sai como texto livre.
- Janela fechada, na API da Meta: sai pelo template aprovado CONVITE_QUESTIONARIO,
  que pode ser enviado a qualquer hora (template e isento da janela).
- Pessoa que nunca respondeu no WhatsApp (sem opt-in): tambem vai pelo template,
  como as boas-vindas. Muita gente chega ao gabinete pelo cadastro presencial e
  nunca escreveu; a trava de opt-in vale so para o texto livre.
- Sem o template configurado nesses casos: nao enfileira (a Meta recusaria) e a
  tela explica o que falta.
"""
from __future__ import annotations

from apps.acolhimento import template_config
from apps.acolhimento.models import TemplateWhatsapp
from apps.acolhimento.whatsapp_rules import motivo_bloqueio_livre

Tipo = TemplateWhatsapp.Tipo
TIPO = Tipo.CONVITE_QUESTIONARIO

TEXTO_PADRAO = 'Olá, {nome}! Segue o link para responder o questionário "{questionario}": {link}'
# {{1}} nome, {{2}} questionario, {{3}} link. A Meta recusa template que termina com
# variavel: no texto aprovado o link fica no meio (ver a tela de templates).
VARIAVEIS_PADRAO = {'1': '{nome}', '2': '{questionario}', '3': '{link}'}

CODIGO_JANELA_FECHADA = 'whatsapp_janela_24h_fechada'
CODIGO_SEM_INTERACAO = 'whatsapp_sem_interacao_previa'
# Bloqueios do texto livre que o template aprovado resolve.
_RESOLVIDOS_PELO_TEMPLATE = (CODIGO_JANELA_FECHADA, CODIGO_SEM_INTERACAO)
ERRO_SEM_TEMPLATE = (
    'A janela de 24h está fechada (a pessoa não escreve há mais de 24h) e o template '
    '"Convite de questionário" não está configurado. Um administrador cadastra o nome '
    'do template aprovado em Configurações > Mensagens do WhatsApp > Questionários.'
)
ERRO_SEM_INTERACAO_SEM_TEMPLATE = (
    'A pessoa ainda não respondeu no WhatsApp e o template "Convite de questionário" '
    'não está configurado. Um administrador cadastra o nome do template aprovado em '
    'Configurações > Mensagens do WhatsApp > Questionários.'
)


def marcadores(pessoa, questionario, link: str) -> dict[str, str]:
    return {
        'nome': (getattr(pessoa, 'nome', '') or '').strip() or 'amigo(a)',
        'questionario': questionario.titulo,
        'link': link,
    }


def _aplicar(texto: str, valores: dict[str, str]) -> str:
    for chave, valor in valores.items():
        texto = texto.replace('{' + chave + '}', valor)
    return texto


def texto_livre() -> str:
    """Texto do convite com a janela aberta (editavel na tela de templates)."""
    return template_config.texto_evolution_para(TIPO) or TEXTO_PADRAO


def template_configurado() -> bool:
    return template_config.usando_meta() and bool(template_config.meta_nome_para(TIPO))


def parametros(valores: dict[str, str]) -> dict[str, str]:
    variaveis = template_config.variaveis_dict_para(TIPO) or VARIAVEIS_PADRAO
    return {str(chave): _aplicar(str(valor), valores) for chave, valor in variaveis.items()}


def vai_por_template(pessoa) -> bool:
    """Texto livre bloqueado (janela fechada ou sem opt-in), mas o template resolve."""
    bloqueio = motivo_bloqueio_livre(pessoa)
    return bool(bloqueio and bloqueio[0] in _RESOLVIDOS_PELO_TEMPLATE and template_configurado())


def motivo_bloqueio(pessoa) -> str | None:
    """Texto do motivo para nao enviar o convite agora, ou None se pode enviar."""
    bloqueio = motivo_bloqueio_livre(pessoa)
    if bloqueio is None:
        return None
    codigo, mensagem = bloqueio
    if codigo in _RESOLVIDOS_PELO_TEMPLATE and template_config.usando_meta():
        if template_configurado():
            return None
        return ERRO_SEM_TEMPLATE if codigo == CODIGO_JANELA_FECHADA else ERRO_SEM_INTERACAO_SEM_TEMPLATE
    return mensagem


def pode_enviar(pessoa) -> bool:
    return motivo_bloqueio(pessoa) is None


def montar(pessoa, questionario, link: str, texto: str | None = None) -> tuple[str, dict]:
    """(conteudo, metadata_envio extra) da mensagem do convite.

    `texto` e o texto livre (com {nome}, {questionario}, {link}); vazio usa o padrao.
    Fora da janela, o conteudo gravado e o texto real do template (o que a pessoa ve).
    """
    valores = marcadores(pessoa, questionario, link)
    conteudo = _aplicar(texto or texto_livre(), valores)
    if not vai_por_template(pessoa):
        return conteudo, {}
    meta_template = {
        'nome': template_config.meta_nome_para(TIPO),
        'idioma': template_config.meta_idioma_para(TIPO),
        'parametros': parametros(valores),
    }
    metadata = {'tipo_template': TIPO, 'meta_template': meta_template}
    return template_config.conteudo_template(meta_template, conteudo), metadata
