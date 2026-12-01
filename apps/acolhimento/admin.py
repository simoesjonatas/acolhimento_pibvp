from django.contrib import admin

from apps.acolhimento.fila_processor import ritmo_anti_bloqueio_ativo
from apps.acolhimento.forms import PrimeiroContatoAdminForm
from apps.acolhimento.models import AlertaSistema, CampanhaComunicacao, ConfiguracaoProcessamentoFila, ExecucaoProcessamentoFila, InteracaoAcolhimento, MensagemContato, PrimeiroContato, RegistroGabinete, TemplateWhatsapp


@admin.register(PrimeiroContato)
class PrimeiroContatoAdmin(admin.ModelAdmin):
	form = PrimeiroContatoAdminForm
	list_display = (
		'nome',
		'telefone_whatsapp',
		'primeira_vez',
		'origem_cadastro',
		'criado_por',
		'responsavel_atual',
		'status',
		'data_primeiro_contato',
	)
	list_filter = ('origem_cadastro', 'responsavel_atual', 'status', 'data_primeiro_contato')
	search_fields = ('nome', 'telefone_whatsapp', 'email', 'responsavel_atual__username', 'responsavel_atual__first_name', 'responsavel_atual__last_name')


@admin.register(InteracaoAcolhimento)
class InteracaoAcolhimentoAdmin(admin.ModelAdmin):
	list_display = ('pessoa', 'tipo', 'data_interacao', 'criado_em')
	list_filter = ('tipo', 'data_interacao')
	search_fields = ('pessoa__nome', 'descricao')


@admin.register(RegistroGabinete)
class RegistroGabineteAdmin(admin.ModelAdmin):
	list_display = ('pessoa', 'tipo', 'data', 'hora', 'criado_por', 'criado_em')
	list_filter = ('tipo', 'data')
	search_fields = ('pessoa__nome',)


@admin.register(CampanhaComunicacao)
class CampanhaComunicacaoAdmin(admin.ModelAdmin):
	list_display = (
		'titulo',
		'canal',
		'status',
		'agendada_para',
		'criado_por',
		'criado_em',
	)
	list_filter = ('canal', 'status', 'agendada_para', 'criado_em')
	search_fields = ('titulo', 'descricao', 'publico_alvo_descricao', 'resultado')
	filter_horizontal = ('contatos_alvo',)


@admin.register(MensagemContato)
class MensagemContatoAdmin(admin.ModelAdmin):
	list_display = (
		'pessoa',
		'canal',
		'direcao',
		'status_fila',
		'agendada_para',
		'enviada_em',
		'referencia_externa',
	)
	list_filter = ('canal', 'direcao', 'status_fila', 'agendada_para', 'enviada_em')
	search_fields = ('pessoa__nome', 'pessoa__telefone_whatsapp', 'conteudo', 'referencia_externa', 'resposta_conteudo')
	readonly_fields = (
		'enfileirada_em', 'atualizado_em', 'midia_tipo', 'midia_id', 'midia_status',
		'midia_mime', 'midia_tamanho', 'midia_nome_original', 'midia_tentativas', 'midia_erro',
	)
	# O arquivo nao tem URL publica (o widget do admin quebraria tentando montar uma):
	# a midia so e vista pela conversa da pessoa.
	exclude = ('midia_arquivo',)


@admin.register(ExecucaoProcessamentoFila)
class ExecucaoProcessamentoFilaAdmin(admin.ModelAdmin):
	list_display = ('id', 'status', 'limite', 'dry_run', 'total_selecionado', 'total_sucesso', 'total_falha', 'iniciado_em', 'finalizado_em')
	list_filter = ('status', 'dry_run', 'iniciado_em')
	search_fields = ('id', 'solicitado_por__username', 'solicitado_por__first_name', 'solicitado_por__last_name')
	readonly_fields = ('iniciado_em', 'finalizado_em', 'atualizado_em')


@admin.register(TemplateWhatsapp)
class TemplateWhatsappAdmin(admin.ModelAdmin):
	list_display = ('tipo', 'meta_nome', 'atualizado_em', 'atualizado_por')
	search_fields = ('tipo', 'meta_nome', 'texto_evolution')
	readonly_fields = ('atualizado_em',)


@admin.register(ConfiguracaoProcessamentoFila)
class ConfiguracaoProcessamentoFilaAdmin(admin.ModelAdmin):
	list_display = (
		'__str__',
		'intervalo_min_seg',
		'intervalo_max_seg',
		'teto_diario',
		'janela_envio_inicio',
		'janela_envio_fim',
		'atualizado_em',
	)
	readonly_fields = ('atualizado_em',)
	fieldsets = (
		(None, {'fields': ('auto_ativo',)}),
		('Ritmo anti-bloqueio', {
			'description': (
				'Espaca os envios para nao parecer disparo em massa. Modo seguro: '
				'intervalo 60-120s, teto diario baixo ao esquentar um numero novo, '
				'envio so em horario comercial.'
			),
			'fields': (
				('intervalo_min_seg', 'intervalo_max_seg'),
				'teto_diario',
				('janela_envio_inicio', 'janela_envio_fim'),
				('delay_digitando_min_ms', 'delay_digitando_max_ms'),
			),
		}),
		('Auditoria', {'fields': ('atualizado_por', 'atualizado_em')}),
	)
	# Na API oficial da Meta nao ha escalonamento, pausa nem "digitando...": so o
	# teto diario (opcional) continua valendo.
	fieldsets_meta = (
		(None, {'fields': ('auto_ativo',)}),
		('Limite de envio', {
			'description': (
				'Modo API oficial (Meta): as mensagens saem assim que entram na fila. '
				'Intervalo entre mensagens, horario permitido e "digitando..." so valem '
				'no modo Evolution (WhatsApp Web). O teto diario e opcional (0 = sem limite).'
			),
			'fields': ('teto_diario',),
		}),
		('Auditoria', {'fields': ('atualizado_por', 'atualizado_em')}),
	)

	def get_fieldsets(self, request, obj=None):
		return self.fieldsets if ritmo_anti_bloqueio_ativo() else self.fieldsets_meta


@admin.register(AlertaSistema)
class AlertaSistemaAdmin(admin.ModelAdmin):
	list_display = ('criado_em', 'chave', 'mensagem', 'resultado')
	list_filter = ('chave',)
	search_fields = ('mensagem', 'resultado')
	readonly_fields = ('chave', 'mensagem', 'resultado', 'criado_em')
