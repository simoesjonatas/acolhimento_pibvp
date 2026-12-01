"""Resolve as mensagens padrao do WhatsApp.

Usa o valor salvo no banco (editado pela tela de configuracao) e, se vazio,
cai no valor do .env (settings). Na API oficial da Meta os templates usam nome +
idioma + variaveis; no Evolution os mesmos fluxos usam texto simples.
"""

import json

from django.conf import settings

from apps.acolhimento.models import TemplateWhatsapp


# tipo -> settings usados como fallback do .env
_FALLBACK = {
    TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO: {
        'texto_evolution': 'EVOLUTION_TEXTO_OPTIN',
        'meta_nome': 'META_TEMPLATE_OPT_IN_NOME',
        'meta_idioma': 'META_TEMPLATE_OPT_IN_IDIOMA',
        'meta_variables': 'META_TEMPLATE_OPT_IN_VARIABLES',
    },
    TemplateWhatsapp.Tipo.CONTINUAR: {
        'texto_evolution': 'EVOLUTION_TEXTO_CONTINUAR',
        'meta_nome': 'META_TEMPLATE_CONTINUAR_NOME',
        'meta_idioma': 'META_TEMPLATE_CONTINUAR_IDIOMA',
        'meta_variables': 'META_TEMPLATE_CONTINUAR_VARIABLES',
    },
    # Avisos do gabinete agendado: so Meta (template) e texto livre.
    TemplateWhatsapp.Tipo.GABINETE_PESSOA: {
        'texto_evolution': '',
        'meta_nome': 'META_TEMPLATE_GABINETE_PESSOA_NOME',
        'meta_idioma': 'META_TEMPLATE_GABINETE_PESSOA_IDIOMA',
        'meta_variables': '',
    },
    TemplateWhatsapp.Tipo.GABINETE_PASTOR: {
        'texto_evolution': '',
        'meta_nome': 'META_TEMPLATE_GABINETE_PASTOR_NOME',
        'meta_idioma': 'META_TEMPLATE_GABINETE_PASTOR_IDIOMA',
        'meta_variables': '',
    },
    # Lembrete do gabinete na vespera, para a pessoa: so Meta (template) e texto livre.
    TemplateWhatsapp.Tipo.GABINETE_LEMBRETE: {
        'texto_evolution': '',
        'meta_nome': 'META_TEMPLATE_GABINETE_LEMBRETE_NOME',
        'meta_idioma': 'META_TEMPLATE_GABINETE_LEMBRETE_IDIOMA',
        'meta_variables': '',
    },
    # Aviso ao voluntario que recebeu uma pessoa pelo rodizio: so Meta e texto livre.
    TemplateWhatsapp.Tipo.RESPONSAVEL_ATRIBUIDO: {
        'texto_evolution': '',
        'meta_nome': 'META_TEMPLATE_RESPONSAVEL_NOME',
        'meta_idioma': 'META_TEMPLATE_RESPONSAVEL_IDIOMA',
        'meta_variables': '',
    },
    # Alerta ao administrador (backup, fila, Meta): so Meta (template) e texto livre.
    TemplateWhatsapp.Tipo.ALERTA_SISTEMA: {
        'texto_evolution': '',
        'meta_nome': 'META_TEMPLATE_ALERTA_NOME',
        'meta_idioma': 'META_TEMPLATE_ALERTA_IDIOMA',
        'meta_variables': '',
    },
    # Link de questionario fora da janela de 24h: so Meta (template) e texto livre.
    TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO: {
        'texto_evolution': '',
        'meta_nome': 'META_TEMPLATE_CONVITE_QUESTIONARIO_NOME',
        'meta_idioma': 'META_TEMPLATE_CONVITE_QUESTIONARIO_IDIOMA',
        'meta_variables': '',
    },
}

PROVIDER_META = 'meta'
PROVIDER_EVOLUTION = 'evolution'


def _config(tipo):
    return TemplateWhatsapp.objects.filter(tipo=tipo).first()


def provider() -> str:
    """'evolution' ou 'meta' (padrao; qualquer outro valor cai na Meta)."""
    valor = (getattr(settings, 'WHATSAPP_PROVIDER', '') or '').strip().lower()
    return PROVIDER_EVOLUTION if valor == PROVIDER_EVOLUTION else PROVIDER_META


def usando_evolution() -> bool:
    return provider() == PROVIDER_EVOLUTION


def usando_meta() -> bool:
    return provider() == PROVIDER_META


def _json_objeto_valido(valor: str) -> bool:
    try:
        return isinstance(json.loads(valor), dict)
    except ValueError:
        return False


def variables_para(tipo) -> str:
    """Variaveis (string JSON) efetivas do template (banco tem prioridade; senao, o .env).

    O valor do .env passa por uma checagem de JSON: um valor quebrado no ambiente
    (ex.: `{}}`) chegava ate a tela de configuracao e reprovava o formulario, travando
    o salvamento de campos que nao tem nada a ver — e ninguem consegue corrigir um
    env var pela interface. O valor salvo no banco vai como esta, para que um JSON
    invalido digitado na tela seja apontado e possa ser corrigido ali mesmo.
    """
    config = _config(tipo)
    if config and (config.content_variables or '').strip():
        return config.content_variables
    do_env = getattr(settings, _FALLBACK[tipo]['meta_variables'], '') or '{}'
    return do_env if _json_objeto_valido(do_env) else '{}'


def variaveis_dict_para(tipo) -> dict:
    """As variaveis como dict (nunca levanta: JSON invalido => {})."""
    try:
        parsed = json.loads(variables_para(tipo) or '{}')
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def texto_evolution_para(tipo) -> str:
    """Texto efetivo usado pelo Evolution para um fluxo de template."""
    config = _config(tipo)
    if config and (config.texto_evolution or '').strip():
        return config.texto_evolution.strip()
    return (getattr(settings, _FALLBACK[tipo]['texto_evolution'], '') or '').strip()


def renderizar_texto_evolution(tipo, pessoa) -> str:
    nome = (getattr(pessoa, 'nome', '') or '').strip() or 'amigo(a)'
    return texto_evolution_para(tipo).replace('{nome}', nome)


def meta_nome_para(tipo) -> str:
    """Nome do template aprovado na Meta (banco tem prioridade; senao, o .env)."""
    config = _config(tipo)
    if config and (config.meta_nome or '').strip():
        return config.meta_nome.strip()
    return (getattr(settings, _FALLBACK[tipo]['meta_nome'], '') or '').strip()


def meta_idioma_para(tipo) -> str:
    """Codigo de idioma do template na Meta (ex.: pt_BR)."""
    config = _config(tipo)
    if config and (config.meta_idioma or '').strip():
        return config.meta_idioma.strip()
    return (getattr(settings, _FALLBACK[tipo]['meta_idioma'], '') or '').strip() or 'pt_BR'


def parametros_meta_para(tipo, pessoa) -> dict:
    """Variaveis do template ja resolvidas para a pessoa.

    Convencao: a variavel "1" recebe o nome da pessoa e `{nome}`
    dentro de qualquer valor e substituido pelo nome.
    """
    nome = (getattr(pessoa, 'nome', '') or '').strip() or 'amigo(a)'
    base = variaveis_dict_para(tipo)
    resolvidas = {
        str(chave): (valor.replace('{nome}', nome) if isinstance(valor, str) else valor)
        for chave, valor in base.items()
    }
    resolvidas['1'] = nome
    return resolvidas


def montar_meta_template(tipo, pessoa) -> dict:
    """Bloco `meta_template` gravado em metadata_envio da mensagem enfileirada."""
    return {
        'nome': meta_nome_para(tipo),
        'idioma': meta_idioma_para(tipo),
        'parametros': parametros_meta_para(tipo, pessoa),
    }


def configurado_para(tipo) -> bool:
    """True quando o provider ativo tem a configuracao minima para enviar."""
    if usando_evolution():
        return bool(texto_evolution_para(tipo))
    return bool(meta_nome_para(tipo))


def mensagem_nao_configurado(tipo) -> str:
    """Texto de erro para a tela quando o template do tipo nao esta configurado."""
    if usando_evolution():
        if tipo == TemplateWhatsapp.Tipo.CONTINUAR:
            return (
                'Mensagem de continuacao do WhatsApp nao configurada. '
                'Defina o texto na tela de configuracao de templates.'
            )
        return (
            'Mensagem de boas-vindas do WhatsApp nao configurada. '
            'Defina o texto na tela de configuracao de templates.'
        )
    if tipo == TemplateWhatsapp.Tipo.CONTINUAR:
        return (
            'Template de continuacao nao configurado. '
            'Defina o nome do template aprovado na Meta na tela de configuracao de templates.'
        )
    return (
        'Template de primeiro contato nao configurado. '
        'Defina o nome do template aprovado na Meta na tela de configuracao de templates.'
    )


def opt_in_variables() -> str:
    return variables_para(TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO)


def opt_in_texto_evolution() -> str:
    return texto_evolution_para(TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO)


def opt_in_meta_nome() -> str:
    return meta_nome_para(TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO)


def opt_in_meta_idioma() -> str:
    return meta_idioma_para(TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO)


def opt_in_configurado() -> bool:
    return configurado_para(TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO)


def continuar_variables() -> str:
    return variables_para(TemplateWhatsapp.Tipo.CONTINUAR)


def continuar_texto_evolution() -> str:
    return texto_evolution_para(TemplateWhatsapp.Tipo.CONTINUAR)


def continuar_meta_nome() -> str:
    return meta_nome_para(TemplateWhatsapp.Tipo.CONTINUAR)


def continuar_meta_idioma() -> str:
    return meta_idioma_para(TemplateWhatsapp.Tipo.CONTINUAR)


def continuar_configurado() -> bool:
    return configurado_para(TemplateWhatsapp.Tipo.CONTINUAR)


# Textos de marcador gravados antes de o sistema mostrar o texto real do template.
MARCADORES_TEMPLATE = (
    'Template opt-in enfileirado',
    'Template de continuacao enfileirado',
)
_CACHE_TEMPLATE_OK = 60 * 60  # 1 hora
_CACHE_TEMPLATE_FALHA = 60 * 5  # tenta de novo em 5 minutos


def _template_meta_cacheado(nome: str, idioma: str):
    """Template da Meta (com components) guardado em cache: um disparo em massa faz 1 consulta."""
    from django.core.cache import cache

    from apps.acolhimento import meta_service

    chave = f'meta_template_texto:{nome}:{idioma}'
    guardado = cache.get(chave)
    if guardado is not None:
        return guardado or None
    template = meta_service.obter_template(nome, idioma)
    cache.set(chave, template or {}, _CACHE_TEMPLATE_OK if template else _CACHE_TEMPLATE_FALHA)
    return template


def texto_meta_template(meta_template) -> str:
    """Texto que a pessoa recebe ao enviar o `meta_template` (nome, idioma, parametros).

    Devolve '' quando nao da para consultar o template na Meta; quem chama mantem
    um texto de marcador nesse caso.
    """
    from apps.acolhimento import meta_service

    if not isinstance(meta_template, dict):
        return ''
    nome = str(meta_template.get('nome') or '').strip()
    if not nome:
        return ''
    idioma = str(meta_template.get('idioma') or '').strip() or 'pt_BR'
    template = _template_meta_cacheado(nome, idioma)
    return meta_service.renderizar_template(template, meta_template.get('parametros'))


def conteudo_template(meta_template, marcador: str) -> str:
    """Conteudo gravado na mensagem: o texto real do template ou, sem ele, o marcador."""
    return texto_meta_template(meta_template) or marcador


def eh_marcador_template(conteudo: str) -> bool:
    conteudo = (conteudo or '').strip()
    return conteudo in MARCADORES_TEMPLATE or conteudo.startswith('[Template] ')
