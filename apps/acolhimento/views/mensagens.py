"""Mensagens do WhatsApp: fila, processamento, disparo em massa, conversa e aguardando resposta."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import DetailView, FormView, ListView, TemplateView

from apps.acolhimento.visibilidade import filtrar_por_pessoa, pessoas_visiveis, ve_toda_base
from apps.acolhimento import convite_whatsapp, fila_auto, meta_service, numero_whatsapp, template_config
from apps.acolhimento.aguardando_resposta import (
	DIAS_PESSOA_NOVA,
	DIAS_RESPONDIDAS,
	ORIGEM_DISPARO_MASSA,
	anotar_conversa,
	corte_pessoa_nova,
	detalhar_aguardando,
	detalhar_respondidas,
	filtrar_aguardando,
	filtrar_respondidas,
)
from apps.acolhimento.fila_metrics import metricas_entrega
from apps.acolhimento.fila_processor import ritmo_anti_bloqueio_ativo
from apps.acolhimento.forms import DisparoMensagemMassaForm, EnfileirarMensagemForm
from apps.acolhimento.models import (
	ConfiguracaoProcessamentoFila,
	ConviteQuestionario,
	ExecucaoProcessamentoFila,
	InteracaoAcolhimento,
	MensagemContato,
	PrimeiroContato,
	TemplateWhatsapp,
)
from apps.acolhimento.whatsapp_rules import (
	JANELA_ATENDIMENTO_HORAS,
	janela_atendimento_aberta,
	motivo_bloqueio_livre,
	motivo_bloqueio_template_continuar,
	pode_enviar_livre,
	pode_enviar_template_continuar,
	precisa_template_continuar,
	proximo_template_continuar_em,
	travas_api_oficial_ativas,
	ultima_entrada_em,
)

from apps.acolhimento.views.comum import (
	ConversasPessoasPermissaoMixin,
	MensagensPermissaoMixin,
	SuperAdminPermissaoMixin,
	como_conheceu_filtro_choices,
	eh_questionario_membresia,
	pode_conversar_pessoas,
)


class MensagemFilaQuerysetMixin:
	sort_map = {
		'pessoa': 'pessoa__nome',
		'status': 'status_fila',
		'canal': 'canal',
		'direcao': 'direcao',
		'prioridade': 'prioridade',
		'enfileirada': 'enfileirada_em',
		'enviada': 'enviada_em',
	}

	def get_sort_state(self):
		sort_coluna = self.request.GET.get('sort', 'enfileirada').strip()
		direcao = self.request.GET.get('direcao', 'desc').strip().lower()

		if sort_coluna not in self.sort_map:
			sort_coluna = 'enfileirada'
		if direcao not in ('asc', 'desc'):
			direcao = 'desc'

		return sort_coluna, direcao

	def get_filtered_queryset(self, queryset, filtrar_situacao=True):
		"""Aplica os filtros da tela.

		Com `filtrar_situacao=False` ignora `status` e `resposta_status`, que sao os filtros
		que os cards do topo controlam: assim cada card conta o que a busca atual tem
		naquela situacao, e o numero bate com o que aparece ao clicar nele.
		"""
		busca = self.request.GET.get('q', '').strip()
		status = self.request.GET.get('status', '').strip() if filtrar_situacao else ''
		canal = self.request.GET.get('canal', '').strip()
		direcao_mensagem = self.request.GET.get('direcao_mensagem', '').strip()
		enviado = self.request.GET.get('enviado', '').strip()
		resposta_status = self.request.GET.get('resposta_status', '').strip() if filtrar_situacao else ''
		sort_coluna, direcao_ordenacao = self.get_sort_state()

		if busca:
			queryset = queryset.filter(
				Q(pessoa__nome__icontains=busca)
				| Q(pessoa__telefone_whatsapp__icontains=busca)
				| Q(conteudo__icontains=busca)
				| Q(referencia_externa__icontains=busca)
			)

		if status:
			queryset = queryset.filter(status_fila=status)

		if canal:
			queryset = queryset.filter(canal=canal)

		if direcao_mensagem:
			queryset = queryset.filter(direcao=direcao_mensagem)

		if enviado == 'sim':
			queryset = queryset.filter(enviada_em__isnull=False)
		elif enviado == 'nao':
			queryset = queryset.filter(enviada_em__isnull=True)

		if resposta_status == 'respondidas':
			queryset = queryset.filter(direcao='saida', resposta_recebida_em__isnull=False)
		elif resposta_status == 'sem_resposta':
			queryset = queryset.filter(direcao='saida', resposta_recebida_em__isnull=True)
		elif resposta_status == 'recebidas':
			queryset = queryset.filter(direcao='entrada')
		elif resposta_status == 'nao_lidas':
			# Mesmo criterio do contador do menu: recebida que ninguem da equipe abriu.
			queryset = queryset.filter(direcao='entrada', visualizada_equipe_em__isnull=True)

		ordering = self.sort_map.get(sort_coluna, 'enfileirada_em')
		if direcao_ordenacao == 'desc':
			ordering = f'-{ordering}'

		return queryset.order_by(ordering)


class MensagemFilaListView(LoginRequiredMixin, MensagensPermissaoMixin, MensagemFilaQuerysetMixin, ListView):
	template_name = 'mensagens_fila.html'
	model = MensagemContato
	context_object_name = 'mensagens'
	paginate_by = 20

	def get_queryset(self):
		queryset = super().get_queryset().select_related('pessoa', 'campanha', 'criado_por')
		return self.get_filtered_queryset(queryset)

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query_params = self.request.GET.copy()
		query_params.pop('page', None)
		filtro_query = query_params.urlencode()
		fila_queryset = self.get_filtered_queryset(MensagemContato.objects.all(), filtrar_situacao=False)
		resumo_fila = fila_queryset.aggregate(
			pendentes=Count('id', filter=Q(status_fila=MensagemContato.StatusFilaChoices.PENDENTE)),
			falhas=Count('id', filter=Q(status_fila=MensagemContato.StatusFilaChoices.FALHA)),
			canceladas=Count('id', filter=Q(status_fila=MensagemContato.StatusFilaChoices.CANCELADA)),
			sem_resposta=Count(
				'id',
				filter=Q(
					direcao=MensagemContato.DirecaoChoices.SAIDA,
					resposta_recebida_em__isnull=True,
				),
			),
			recebidas=Count('id', filter=Q(direcao=MensagemContato.DirecaoChoices.ENTRADA)),
			nao_lidas=Count(
				'id',
				filter=Q(
					direcao=MensagemContato.DirecaoChoices.ENTRADA,
					visualizada_equipe_em__isnull=True,
				),
			),
		)

		sort_coluna_atual, sort_direcao_atual = self.get_sort_state()
		base_sort_params = self.request.GET.copy()
		base_sort_params.pop('page', None)
		base_sort_params.pop('sort', None)
		base_sort_params.pop('direcao', None)

		sort_links = {}
		for coluna in self.sort_map:
			params = base_sort_params.copy()
			next_direcao = 'asc'
			if coluna == sort_coluna_atual and sort_direcao_atual == 'asc':
				next_direcao = 'desc'
			params['sort'] = coluna
			params['direcao'] = next_direcao
			sort_links[coluna] = params.urlencode()

		context['busca'] = self.request.GET.get('q', '').strip()
		context['status_atual'] = self.request.GET.get('status', '').strip()
		context['canal_atual'] = self.request.GET.get('canal', '').strip()
		context['direcao_mensagem_atual'] = self.request.GET.get('direcao_mensagem', '').strip()
		context['enviado_atual'] = self.request.GET.get('enviado', '').strip()
		context['resposta_status_atual'] = self.request.GET.get('resposta_status', '').strip()
		context['status_choices'] = MensagemContato.StatusFilaChoices.choices
		context['canal_choices'] = MensagemContato.CanalChoices.choices
		context['direcao_choices'] = MensagemContato.DirecaoChoices.choices
		context['resposta_status_choices'] = [
			('respondidas', 'Respondidas'),
			('sem_resposta', 'Sem resposta'),
			('recebidas', 'Mensagens recebidas'),
			('nao_lidas', 'Recebidas não lidas'),
		]
		context['sort_coluna_atual'] = sort_coluna_atual
		context['sort_direcao_atual'] = sort_direcao_atual
		context['sort_links'] = sort_links
		context['total_filtrado'] = context['paginator'].count
		context['filtro_query'] = filtro_query

		# Cada card e um atalho que troca o par status/resposta_status e mantem o resto
		# (busca, canal, ordenacao). Clicar no card ja ativo desliga o filtro.
		card_params = self.request.GET.copy()
		for chave in ('page', 'status', 'resposta_status'):
			card_params.pop(chave, None)
		situacao_atual = (context['status_atual'], context['resposta_status_atual'])
		cards = [
			('Pendentes', 'pendentes', 'is-pending', MensagemContato.StatusFilaChoices.PENDENTE, ''),
			('Falhas', 'falhas', 'is-failed', MensagemContato.StatusFilaChoices.FALHA, ''),
			('Canceladas', 'canceladas', 'is-canceled', MensagemContato.StatusFilaChoices.CANCELADA, ''),
			('Sem resposta', 'sem_resposta', 'is-waiting', '', 'sem_resposta'),
			('Recebidas', 'recebidas', 'is-inbound', '', 'recebidas'),
			('Não lidas', 'nao_lidas', 'is-unread', '', 'nao_lidas'),
		]
		context['fila_resumo_cards'] = []
		for rotulo, chave, classe, status_card, resposta_card in cards:
			ativo = situacao_atual == (status_card, resposta_card)
			params = card_params.copy()
			if not ativo:
				if status_card:
					params['status'] = status_card
				if resposta_card:
					params['resposta_status'] = resposta_card
			context['fila_resumo_cards'].append({
				'rotulo': rotulo,
				'valor': resumo_fila[chave],
				'classe': classe,
				'ativo': ativo,
				'query': params.urlencode(),
			})
		return context


class ProcessamentoFilaControleView(LoginRequiredMixin, SuperAdminPermissaoMixin, TemplateView):
	template_name = 'mensagens_processamento.html'

	def post(self, request, *args, **kwargs):
		action = (request.POST.get('action') or '').strip()

		if action == 'iniciar':
			try:
				limite = max(int(request.POST.get('limit', '20')), 1)
			except ValueError:
				limite = 20

			dry_run = request.POST.get('dry_run') == 'on'
			execucao = fila_auto.iniciar_execucao_fila(
				solicitado_por=request.user,
				limite=limite,
				dry_run=dry_run,
				origem=ExecucaoProcessamentoFila.OrigemChoices.MANUAL,
			)
			if execucao is None:
				messages.error(request, 'Ja existe um processamento em execucao.')
			else:
				messages.success(request, f'Processamento #{execucao.id} iniciado.')
			return redirect('mensagens-processamento')

		if action in ('auto_on', 'auto_off'):
			cfg = ConfiguracaoProcessamentoFila.carregar()
			cfg.auto_ativo = (action == 'auto_on')
			cfg.atualizado_por = request.user
			cfg.save(update_fields=['auto_ativo', 'atualizado_por', 'atualizado_em'])
			if cfg.auto_ativo:
				fila_auto.disparar_auto_se_ligado()
				messages.success(request, 'Processamento automatico LIGADO: a fila e consumida sozinha a cada nova mensagem enfileirada.')
			else:
				messages.info(request, 'Processamento automatico DESLIGADO: as mensagens ficam na fila ate alguem processar manualmente.')
			return redirect('mensagens-processamento')

		if action == 'parar':
			execucao_id = request.POST.get('execucao_id', '').strip()
			execucao = ExecucaoProcessamentoFila.objects.filter(
				pk=execucao_id,
				status=ExecucaoProcessamentoFila.StatusExecucaoChoices.EXECUTANDO,
			).first()
			if not execucao:
				messages.error(request, 'Execucao nao encontrada ou ja finalizada.')
				return redirect('mensagens-processamento')

			execucao.solicitar_parada = True
			execucao.save(update_fields=['solicitar_parada', 'atualizado_em'])
			messages.info(request, f'Parada solicitada para execucao #{execucao.id}.')
			return redirect('mensagens-processamento')

		messages.error(request, 'Acao invalida.')
		return redirect('mensagens-processamento')

	@staticmethod
	def _duracao_texto(execucao):
		if not (execucao.iniciado_em and execucao.finalizado_em):
			return None
		total = int((execucao.finalizado_em - execucao.iniciado_em).total_seconds())
		if total < 60:
			return f'{total}s'
		minutos, segundos = divmod(total, 60)
		if minutos < 60:
			return f'{minutos}min {segundos}s'
		horas, minutos = divmod(minutos, 60)
		return f'{horas}h {minutos}min'

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		# Destrava execucoes orfas (processo que morreu no meio) ao abrir a tela.
		fila_auto.recuperar_execucoes_presas()
		execucoes_queryset = ExecucaoProcessamentoFila.objects.select_related('solicitado_por')
		paginator = Paginator(execucoes_queryset, 8)
		page_obj = paginator.get_page(self.request.GET.get('page'))

		execucoes = list(page_obj.object_list)
		for execucao in execucoes:
			execucao.duracao_texto = self._duracao_texto(execucao)
			execucao.log_linhas = len(execucao.log_execucao.strip().splitlines()) if execucao.log_execucao else 0

		execucao_ativa = execucoes_queryset.filter(
			status=ExecucaoProcessamentoFila.StatusExecucaoChoices.EXECUTANDO
		).first()
		if execucao_ativa:
			linhas = execucao_ativa.log_execucao.strip().splitlines() if execucao_ativa.log_execucao else []
			execucao_ativa.log_tail = '\n'.join(linhas[-8:])

		status_fila = MensagemContato.StatusFilaChoices
		fila = MensagemContato.objects.filter(
			direcao=MensagemContato.DirecaoChoices.SAIDA
		).aggregate(
			pendentes=Count('id', filter=Q(status_fila=status_fila.PENDENTE)),
			agendadas=Count('id', filter=Q(status_fila=status_fila.AGENDADA)),
			processando=Count('id', filter=Q(status_fila=status_fila.PROCESSANDO)),
			falhas=Count('id', filter=Q(status_fila=status_fila.FALHA)),
			enviadas_hoje=Count(
				'id',
				filter=Q(status_fila=status_fila.ENVIADA, enviada_em__date=timezone.localdate()),
			),
		)

		context['execucoes'] = execucoes
		context['page_obj'] = page_obj
		context['paginator'] = paginator
		context['is_paginated'] = paginator.num_pages > 1
		context['execucao_ativa'] = execucao_ativa
		context['total_execucoes'] = paginator.count
		context['fila'] = fila
		context['entrega'] = metricas_entrega()
		context['auto_ativo'] = ConfiguracaoProcessamentoFila.auto_ligado()
		# Ritmo anti-bloqueio (escalonamento/pausa) so vale fora do modo Meta.
		context['ritmo_anti_bloqueio'] = ritmo_anti_bloqueio_ativo()
		context['ritmo_cfg'] = ConfiguracaoProcessamentoFila.carregar()
		return context


class DisparoMensagemMassaView(LoginRequiredMixin, MensagensPermissaoMixin, FormView):
	template_name = 'mensagens_disparo_massa.html'
	form_class = DisparoMensagemMassaForm
	success_url = reverse_lazy('mensagens-disparo-massa')

	def get_pessoas_queryset(self):
		busca = self.request.GET.get('q', '').strip()
		status = self.request.GET.get('status', '').strip()
		origem = self.request.GET.get('origem', '').strip()
		responsavel = self.request.GET.get('responsavel', '').strip()
		sem_pendente = self.request.GET.get('sem_pendente', '').strip()
		como_conheceu = self.request.GET.get('como_conheceu', '').strip()

		queryset = PrimeiroContato.objects.select_related('responsavel_atual')
		# Primeiro contato so entra quando escolhido de proposito no filtro de status:
		# o padrao continua sendo a audiencia de quem ja passou do primeiro contato.
		if status != PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO:
			queryset = queryset.exclude(status=PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO)

		if como_conheceu:
			queryset = queryset.filter(como_conheceu=como_conheceu)

		if busca:
			queryset = queryset.filter(
				Q(nome__icontains=busca)
				| Q(telefone_whatsapp__icontains=busca)
				| Q(email__icontains=busca)
			)

		if status:
			queryset = queryset.filter(status=status)

		if origem:
			queryset = queryset.filter(origem_cadastro=origem)

		if responsavel == 'sem_responsavel':
			queryset = queryset.filter(responsavel_atual__isnull=True)
		elif responsavel:
			queryset = queryset.filter(responsavel_atual_id=responsavel)

		if sem_pendente == 'sim':
			queryset = queryset.exclude(mensagens__status_fila=MensagemContato.StatusFilaChoices.PENDENTE)

		return (
			queryset.annotate(
				ultima_entrada=Max(
					'mensagens__enfileirada_em',
					filter=Q(mensagens__direcao=MensagemContato.DirecaoChoices.ENTRADA),
				)
			)
			.order_by('nome')
			.distinct()
		)

	def get_form_kwargs(self):
		kwargs = super().get_form_kwargs()
		kwargs['pessoas_queryset'] = self.get_pessoas_queryset()
		return kwargs

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		queryset_filtrado = self.get_pessoas_queryset()
		responsaveis_raw = (
			PrimeiroContato.objects.exclude(responsavel_atual__isnull=True)
			.values_list('responsavel_atual_id', 'responsavel_atual__first_name', 'responsavel_atual__last_name', 'responsavel_atual__username')
			.distinct()
		)
		responsaveis_choices = []
		for responsavel_id, first_name, last_name, username in responsaveis_raw:
			nome_completo = f'{first_name or ""} {last_name or ""}'.strip()
			label = nome_completo or username
			responsaveis_choices.append((responsavel_id, label))

		selected_pessoas = []
		if self.request.method == 'POST':
			selected_pessoas = [
				int(valor)
				for valor in self.request.POST.getlist('pessoas')
				if valor.isdigit()
			]

		# Status da janela de 24h por pessoa (sem N+1: usa a anotacao ultima_entrada).
		# Travas de opt-in/janela so na API oficial da Meta — ver whatsapp_rules.py.
		limite_janela = timezone.now() - timedelta(hours=JANELA_ATENDIMENTO_HORAS)
		travas_ativas = travas_api_oficial_ativas()
		audiencia = []
		total_janela_aberta = 0
		convite_template = convite_whatsapp.template_configurado()
		for pessoa in queryset_filtrado:
			ultima = getattr(pessoa, 'ultima_entrada', None)
			janela_aberta = bool(ultima and ultima >= limite_janela)
			if travas_ativas:
				pode_livre = bool(pessoa.iniciou_interacao and janela_aberta)
				total_janela_aberta += int(pode_livre)
			else:
				pode_livre = True
				total_janela_aberta += int(janela_aberta)
			# Convite de questionario: fora da janela vai pelo template (se configurado).
			# Fora da janela ou sem opt-in, vai pelo template de convite (se configurado).
			pode_convite = pode_livre or convite_template
			audiencia.append({
				'pessoa': pessoa, 'janela_aberta': janela_aberta, 'pode_livre': pode_livre,
				'pode_convite': pode_convite,
			})

		context['busca'] = self.request.GET.get('q', '').strip()
		context['status_atual'] = self.request.GET.get('status', '').strip()
		context['origem_atual'] = self.request.GET.get('origem', '').strip()
		context['responsavel_atual_filtro'] = self.request.GET.get('responsavel', '').strip()
		context['sem_pendente_atual'] = self.request.GET.get('sem_pendente', '').strip()
		context['como_conheceu_atual'] = self.request.GET.get('como_conheceu', '').strip()
		context['como_conheceu_choices'] = como_conheceu_filtro_choices()
		context['status_choices'] = PrimeiroContato.StatusAcolhimento.choices
		context['filtrando_primeiro_contato'] = (
			context['status_atual'] == PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO
		)
		context['origem_choices'] = PrimeiroContato.OrigemCadastroChoices.choices
		context['responsaveis_choices'] = responsaveis_choices
		context['audiencia'] = audiencia
		context['total_pessoas_filtradas'] = len(audiencia)
		context['total_janela_aberta'] = total_janela_aberta
		context['travas_janela_ativas'] = travas_ativas
		context['convite_por_template'] = convite_template
		context['selected_pessoas'] = selected_pessoas
		context['usa_meta'] = template_config.usando_meta()
		context['usa_evolution'] = template_config.usando_evolution()
		context['modo_livre'] = DisparoMensagemMassaForm.MODO_LIVRE
		context['modo_template'] = DisparoMensagemMassaForm.MODO_TEMPLATE
		context['modo_questionario'] = DisparoMensagemMassaForm.MODO_QUESTIONARIO
		context['modo_atual'] = (
			self.request.POST.get('modo') if self.request.method == 'POST' else ''
		) or DisparoMensagemMassaForm.MODO_LIVRE
		return context

	def _enfileirar_template(self, form):
		"""Modo template: envia um template (marketing) para todos os selecionados.

		Na API oficial da Meta o template e o nome aprovado + idioma (o campo
		`content_sid` do formulario guarda o nome).
		"""
		pessoas = list(form.cleaned_data['pessoas'])
		content_sid = form.cleaned_data['content_sid'].strip()
		base_vars = form.cleaned_data.get('content_variables') or {}
		usa_meta = template_config.usando_meta()
		idioma = (form.cleaned_data.get('template_idioma') or '').strip() or 'pt_BR'

		# Midia do cabecalho (Meta): sobe o arquivo uma vez e todas as mensagens usam o
		# mesmo id. A Meta guarda o arquivo por 30 dias, folga de sobra para a fila.
		cabecalho = None
		info_cabecalho = form.cleaned_data.get('cabecalho_info') if usa_meta else None
		if info_cabecalho:
			arquivo = form.cleaned_data['cabecalho_midia']
			try:
				arquivo.seek(0)
				media_id = meta_service.enviar_arquivo_para_meta(
					arquivo.read(),
					mime=info_cabecalho['mime'],
					nome=info_cabecalho['nome'],
				)
			except meta_service.MetaWhatsAppError as exc:
				form.add_error('cabecalho_midia', f'Nao foi possivel enviar o arquivo para a Meta: {exc}')
				return self.form_invalid(form)
			cabecalho = {
				'tipo': info_cabecalho['tipo'],
				'id': media_id,
				'nome': info_cabecalho['nome'],
				'enviado_em': timezone.now().isoformat(),
			}

		def _variaveis_dict(pessoa):
			nome = (pessoa.nome or '').strip()
			return {
				str(chave): (valor.replace('{nome}', nome) if isinstance(valor, str) else valor)
				for chave, valor in base_vars.items()
			}

		def _metadata_para(pessoa):
			meta_template = {
				'nome': content_sid,
				'idioma': idioma,
				'parametros': _variaveis_dict(pessoa),
			}
			if cabecalho:
				meta_template['cabecalho'] = cabecalho
			return {
				'tipo_template': 'marketing_massa',
				'meta_template': meta_template,
			}

		def _mensagem_para(pessoa):
			metadata = _metadata_para(pessoa)
			marcador = f'[Template] {content_sid}'
			conteudo = template_config.conteudo_template(metadata['meta_template'], marcador)
			return MensagemContato(
				pessoa=pessoa,
				criado_por=self.request.user,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
				prioridade=5,
				agendada_para=None,
				conteudo=conteudo,
				metadata_envio=metadata,
			)

		mensagens = [_mensagem_para(pessoa) for pessoa in pessoas]
		MensagemContato.objects.bulk_create(mensagens)
		messages.success(self.request, f'{len(mensagens)} template(s) enfileirado(s) para disparo em massa.')
		return super().form_valid(form)

	def _enfileirar_livre(self, form):
		"""Modo livre: mensagem de texto so para quem esta com a janela de 24h aberta."""
		pessoas = list(form.cleaned_data['pessoas'])
		conteudo = form.cleaned_data['conteudo']

		pessoas_bloqueadas = [pessoa for pessoa in pessoas if not pode_enviar_livre(pessoa)]
		pessoas = [pessoa for pessoa in pessoas if pode_enviar_livre(pessoa)]

		if pessoas_bloqueadas:
			messages.warning(
				self.request,
				f'{len(pessoas_bloqueadas)} pessoa(s) ignorada(s): janela de 24h fechada. '
				'Use o disparo por template para alcanca-las.',
			)

		if not pessoas:
			messages.error(
				self.request,
				'Nenhuma mensagem livre foi criada: nenhum selecionado esta com a janela de 24h aberta.',
			)
			return redirect(self.success_url)

		mensagens = [
			MensagemContato(
				pessoa=pessoa,
				criado_por=self.request.user,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
				prioridade=5,
				agendada_para=None,
				conteudo=conteudo,
				# Envio em lote: nao conta como resposta na tela "Aguardando resposta".
				metadata_envio={'origem': ORIGEM_DISPARO_MASSA},
			)
			for pessoa in pessoas
		]
		MensagemContato.objects.bulk_create(mensagens)
		messages.success(self.request, f'{len(mensagens)} mensagem(ns) enfileirada(s) com sucesso.')
		return super().form_valid(form)

	def _mensagem_convite(self, texto, pessoa, questionario, convite):
		"""(conteudo, metadata extra): texto livre na janela; fora dela, o template da Meta."""
		link = self.request.build_absolute_uri(
			reverse('responder-questionario', kwargs={'token': convite.token})
		)
		return convite_whatsapp.montar(pessoa, questionario, link, texto)

	def _enfileirar_questionario(self, form):
		"""Modo questionario: cada pessoa recebe o proprio link de resposta.

		Reaproveita o link pendente de quem ja tem um e deixa de fora quem ja respondeu.
		O questionario de membresia so vai para quem esta como Participante.
		"""
		questionario = form.cleaned_data['questionario']
		texto = form.cleaned_data['texto_convite'].strip()
		pessoas = list(form.cleaned_data['pessoas'])
		ignoradas = []

		# Dentro da janela vai como texto livre; fora dela ou sem opt-in, pelo template
		# de convite. Sem o template configurado, essas pessoas ficam de fora.
		bloqueadas = [pessoa for pessoa in pessoas if not convite_whatsapp.pode_enviar(pessoa)]
		if bloqueadas:
			janela_fechada = sum(
				1 for pessoa in bloqueadas
				if (motivo_bloqueio_livre(pessoa) or ('',))[0] == convite_whatsapp.CODIGO_JANELA_FECHADA
			)
			if janela_fechada:
				dica = ' (configure o template "Convite de questionário")' if template_config.usando_meta() else ''
				ignoradas.append(f'{janela_fechada} com a janela de 24h fechada{dica}')
			if len(bloqueadas) > janela_fechada:
				dica = ' (configure o template "Convite de questionário")' if template_config.usando_meta() else ''
				ignoradas.append(f'{len(bloqueadas) - janela_fechada} que ainda nao responderam a nenhuma mensagem{dica}')
			pessoas = [pessoa for pessoa in pessoas if convite_whatsapp.pode_enviar(pessoa)]

		if eh_questionario_membresia(questionario):
			participantes = [
				pessoa for pessoa in pessoas
				if pessoa.status == PrimeiroContato.StatusAcolhimento.PARTICIPANTE
			]
			if len(participantes) < len(pessoas):
				ignoradas.append(
					f'{len(pessoas) - len(participantes)} fora do status Ingressante '
					'(o de membresia e so para eles)'
				)
				pessoas = participantes

		pendentes = {}
		respondidos = set()
		for convite in ConviteQuestionario.objects.filter(questionario=questionario, pessoa__in=pessoas):
			if convite.status == ConviteQuestionario.StatusConvite.PENDENTE:
				pendentes.setdefault(convite.pessoa_id, convite)
			else:
				respondidos.add(convite.pessoa_id)
		ja_responderam = respondidos - set(pendentes)
		if ja_responderam:
			ignoradas.append(f'{len(ja_responderam)} que ja responderam este questionario')
			pessoas = [pessoa for pessoa in pessoas if pessoa.pk not in ja_responderam]

		if not pessoas:
			messages.error(
				self.request,
				'Nenhum convite foi enfileirado: ' + '; '.join(ignoradas) + '.',
			)
			return redirect(self.success_url)

		with transaction.atomic():
			novos = ConviteQuestionario.objects.bulk_create([
				ConviteQuestionario(questionario=questionario, pessoa=pessoa, criado_por=self.request.user)
				for pessoa in pessoas
				if pessoa.pk not in pendentes
			])
			convites = {**pendentes, **{convite.pessoa_id: convite for convite in novos}}
			mensagens = []
			por_template = 0
			for pessoa in pessoas:
				conteudo, extra = self._mensagem_convite(texto, pessoa, questionario, convites[pessoa.pk])
				por_template += int(bool(extra))
				mensagens.append(MensagemContato(
					pessoa=pessoa,
					criado_por=self.request.user,
					canal=MensagemContato.CanalChoices.WHATSAPP,
					direcao=MensagemContato.DirecaoChoices.SAIDA,
					status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
					prioridade=5,
					conteudo=conteudo,
					# Envio em lote: nao conta como resposta na tela "Aguardando resposta".
					metadata_envio={
						'origem': ORIGEM_DISPARO_MASSA,
						'convite_questionario_id': convites[pessoa.pk].pk,
						**extra,
					},
				))
			MensagemContato.objects.bulk_create(mensagens)
			InteracaoAcolhimento.objects.bulk_create([
				InteracaoAcolhimento(
					pessoa=pessoa,
					tipo=InteracaoAcolhimento.TipoInteracao.TENTATIVA_CONTATO,
					descricao=(
						f'Link do questionario "{questionario.titulo}" enfileirado para envio '
						'pelo WhatsApp (disparo em massa).'
					),
				)
				for pessoa in pessoas
			])

		sucesso = (
			f'{len(pessoas)} convite(s) do questionario "{questionario.titulo}" enfileirado(s), '
			'cada um com o proprio link.'
		)
		if pendentes:
			sucesso += f' {len(pendentes)} reaproveitaram o link pendente que ja existia.'
		if por_template:
			sucesso += f' {por_template} com a janela de 24h fechada vao pelo template da Meta.'
		messages.success(self.request, sucesso)
		if ignoradas:
			messages.warning(self.request, 'Ficaram de fora: ' + '; '.join(ignoradas) + '.')
		return super().form_valid(form)

	def form_valid(self, form):
		modo = form.cleaned_data['modo']
		if modo == DisparoMensagemMassaForm.MODO_TEMPLATE:
			resposta = self._enfileirar_template(form)
		elif modo == DisparoMensagemMassaForm.MODO_QUESTIONARIO:
			resposta = self._enfileirar_questionario(form)
		else:
			resposta = self._enfileirar_livre(form)
		# Processamento automatico: bulk_create nao emite signal, entao dispara aqui.
		fila_auto.agendar_disparo_auto()
		return resposta


class PrimeiroContatoMensagensView(LoginRequiredMixin, ConversasPessoasPermissaoMixin, DetailView):
	template_name = 'pessoa_mensagens.html'
	model = PrimeiroContato
	context_object_name = 'pessoa'

	def get_queryset(self):
		return pessoas_visiveis(self.request.user, super().get_queryset())
	page_size = 20

	def get_canal_atual(self):
		canal_atual = self.request.GET.get('canal', 'todos').strip()
		canais_validos = {choice[0] for choice in MensagemContato.CanalChoices.choices}
		if canal_atual not in canais_validos:
			canal_atual = 'todos'
		return canal_atual

	def get_mensagens_queryset(self, canal_atual):
		mensagens_queryset = self.object.mensagens.select_related('campanha', 'criado_por')
		if canal_atual != 'todos':
			mensagens_queryset = mensagens_queryset.filter(canal=canal_atual)
		return mensagens_queryset

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		agora = timezone.now()
		self.object.mensagens.filter(
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			visualizada_equipe_em__isnull=True,
		).update(visualizada_equipe_em=agora)
		context['falha_numero'] = numero_whatsapp.falha_do_numero(self.object)

		canal_atual = self.get_canal_atual()
		mensagens_queryset = self.get_mensagens_queryset(canal_atual)

		total_mensagens = mensagens_queryset.count()
		mensagens_recentes = list(mensagens_queryset.order_by('-enfileirada_em', '-id')[:self.page_size])
		abas_canal = [
			{
				'valor': 'todos',
				'rotulo': 'Todos',
				'total': self.object.mensagens.count(),
			},
			{
				'valor': MensagemContato.CanalChoices.WHATSAPP,
				'rotulo': 'WhatsApp',
				'total': self.object.mensagens.filter(canal=MensagemContato.CanalChoices.WHATSAPP).count(),
			},
			# Aba de e-mail desativada por enquanto (reativar quando o canal de e-mail voltar):
			# {
			# 	'valor': MensagemContato.CanalChoices.EMAIL,
			# 	'rotulo': 'E-mail',
			# 	'total': self.object.mensagens.filter(canal=MensagemContato.CanalChoices.EMAIL).count(),
			# },
		]

		mensagens = list(reversed(mensagens_recentes))
		context['mensagens'] = mensagens
		context['abas_canal'] = abas_canal
		context['canal_atual'] = canal_atual
		context['has_more_messages'] = total_mensagens > len(mensagens_recentes)
		context['oldest_message_id'] = mensagens[0].id if mensagens else ''
		context['enfileirar_mensagem_form'] = kwargs.get('enfileirar_mensagem_form', EnfileirarMensagemForm())

		ultima_entrada = ultima_entrada_em(self.object)
		context['ultima_entrada'] = ultima_entrada
		context['janela_fecha_em'] = (
			ultima_entrada + timedelta(hours=JANELA_ATENDIMENTO_HORAS) if ultima_entrada else None
		)
		context['janela_aberta'] = janela_atendimento_aberta(self.object)
		context['precisa_template_continuar'] = precisa_template_continuar(self.object)
		context['travas_janela_ativas'] = travas_api_oficial_ativas()
		context['usa_evolution'] = template_config.usando_evolution()
		context['usa_meta'] = template_config.usando_meta()
		context['template_continuar_configurado'] = template_config.continuar_configurado()
		context['pode_enviar_template_continuar'] = pode_enviar_template_continuar(self.object)
		context['template_continuar_liberado_em'] = proximo_template_continuar_em(self.object)
		return context


class PrimeiroContatoMensagensMaisView(LoginRequiredMixin, ConversasPessoasPermissaoMixin, View):
	page_size = 20

	def get(self, request, pk, *args, **kwargs):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		canal_atual = request.GET.get('canal', 'todos').strip()
		canais_validos = {choice[0] for choice in MensagemContato.CanalChoices.choices}
		if canal_atual not in canais_validos:
			canal_atual = 'todos'

		mensagens_queryset = pessoa.mensagens.select_related('campanha', 'criado_por')
		if canal_atual != 'todos':
			mensagens_queryset = mensagens_queryset.filter(canal=canal_atual)

		before_id = request.GET.get('before', '').strip()
		if before_id.isdigit():
			mensagem_cursor = mensagens_queryset.filter(id=int(before_id)).first()
			if mensagem_cursor:
				mensagens_queryset = mensagens_queryset.filter(
					Q(enfileirada_em__lt=mensagem_cursor.enfileirada_em)
					| Q(enfileirada_em=mensagem_cursor.enfileirada_em, id__lt=mensagem_cursor.id)
				)

		mensagens_recentes = list(mensagens_queryset.order_by('-enfileirada_em', '-id')[: self.page_size + 1])
		has_more = len(mensagens_recentes) > self.page_size
		mensagens = list(reversed(mensagens_recentes[: self.page_size]))
		html = ''.join(
			render_to_string(
				'partials/mensagem_conversa_item.html',
				{'mensagem': mensagem, 'pessoa': pessoa, 'canal_atual': canal_atual},
				request=request,
			)
			for mensagem in mensagens
		)

		return JsonResponse(
			{
				'html': html,
				'has_more': has_more,
				'next_before': mensagens[0].id if mensagens and has_more else '',
			}
		)


class PrimeiroContatoMensagensNovasView(LoginRequiredMixin, ConversasPessoasPermissaoMixin, View):
	"""Consulta periodica da tela de conversa (sem recarregar a pagina).

	- `depois`: maior id que a pagina ja tem -> devolve as mensagens novas.
	- `v`: "id:versao,..." das bolhas na tela -> devolve as que mudaram (status,
	  midia baixada, erro) e as que sumiram (pendente removida).
	- `visivel=1`: a aba esta aberta na frente; marca as entradas como vistas.
	"""

	limite_novas = 50
	limite_versoes = 60

	def get(self, request, pk, *args, **kwargs):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		canal_atual = request.GET.get('canal', 'todos').strip()
		canais_validos = {choice[0] for choice in MensagemContato.CanalChoices.choices}
		if canal_atual not in canais_validos:
			canal_atual = 'todos'

		mensagens_queryset = pessoa.mensagens.select_related('campanha', 'criado_por')
		if canal_atual != 'todos':
			mensagens_queryset = mensagens_queryset.filter(canal=canal_atual)

		if request.GET.get('visivel') == '1':
			pessoa.mensagens.filter(
				direcao=MensagemContato.DirecaoChoices.ENTRADA,
				visualizada_equipe_em__isnull=True,
			).update(visualizada_equipe_em=timezone.now())

		def render(mensagem):
			return render_to_string(
				'partials/mensagem_conversa_item.html',
				{'mensagem': mensagem, 'pessoa': pessoa, 'canal_atual': canal_atual},
				request=request,
			)

		depois_txt = request.GET.get('depois', '').strip()
		depois = int(depois_txt) if depois_txt.isdigit() else 0
		novas = list(mensagens_queryset.filter(id__gt=depois).order_by('enfileirada_em', 'id')[: self.limite_novas])

		versoes_pagina = {}
		for item in request.GET.get('v', '').split(','):
			mensagem_id, _sep, versao = item.partition(':')
			if mensagem_id.isdigit() and versao:
				versoes_pagina[int(mensagem_id)] = versao
			if len(versoes_pagina) >= self.limite_versoes:
				break

		atualizadas = {}
		removidas = []
		if versoes_pagina:
			atuais = {m.id: m for m in mensagens_queryset.filter(id__in=versoes_pagina)}
			for mensagem_id, versao in versoes_pagina.items():
				mensagem = atuais.get(mensagem_id)
				if mensagem is None:
					removidas.append(mensagem_id)
				elif mensagem.versao_conversa != versao:
					atualizadas[str(mensagem_id)] = render(mensagem)

		return JsonResponse(
			{
				'novas': ''.join(render(mensagem) for mensagem in novas),
				'ultimo_id': max([depois] + [mensagem.id for mensagem in novas]),
				'novas_entrada': sum(1 for m in novas if m.direcao == MensagemContato.DirecaoChoices.ENTRADA),
				'atualizadas': atualizadas,
				'removidas': removidas,
				'janela_aberta': janela_atendimento_aberta(pessoa),
			}
		)


class AguardandoRespostaView(LoginRequiredMixin, ListView):
	"""Quem mandou mensagem no WhatsApp e ainda espera resposta da equipe.

	Aberta a todos os usuarios (a equipe acompanha pelo celular). O texto das
	mensagens so aparece para quem pode conversar com as pessoas, a mesma regra
	da tela de conversa.
	"""

	template_name = 'aguardando_resposta.html'
	context_object_name = 'pessoas'
	paginate_by = 20

	def get_aba(self):
		return 'respondidas' if self.request.GET.get('aba') == 'respondidas' else 'aguardando'

	def filtrar(self, queryset):
		busca = self.request.GET.get('q', '').strip()
		responsavel = self.request.GET.get('responsavel', '').strip()
		nova = self.request.GET.get('nova', '').strip()
		status = self.request.GET.get('status', '').strip()

		if busca:
			queryset = queryset.filter(Q(nome__icontains=busca) | Q(telefone_whatsapp__icontains=busca))

		if responsavel == 'meus':
			queryset = queryset.filter(responsavel_atual=self.request.user)
		elif responsavel == 'sem':
			queryset = queryset.filter(responsavel_atual__isnull=True)
		elif responsavel.isdigit():
			queryset = queryset.filter(responsavel_atual_id=int(responsavel))

		if nova == 'sim':
			queryset = queryset.filter(data_primeiro_contato__gte=corte_pessoa_nova())
		elif nova == 'nao':
			queryset = queryset.filter(data_primeiro_contato__lt=corte_pessoa_nova())

		if status in PrimeiroContato.StatusAcolhimento.values:
			queryset = queryset.filter(status=status)

		return queryset

	def get_queryset(self):
		visiveis = pessoas_visiveis(self.request.user, PrimeiroContato.objects.select_related('responsavel_atual'))
		queryset = self.filtrar(anotar_conversa(visiveis))
		if self.get_aba() == 'respondidas':
			return filtrar_respondidas(queryset).order_by('-ultima_resposta', '-pk')

		queryset = filtrar_aguardando(queryset)
		if self.request.GET.get('ordem') == 'espera':
			return queryset.order_by('aguardando_desde', 'pk')
		return queryset.order_by('-ultima_entrada', '-pk')

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		user = self.request.user
		aba = self.get_aba()
		corte_nova = corte_pessoa_nova()

		pessoas = context['pessoas']
		if aba == 'respondidas':
			detalhar_respondidas(pessoas)
		else:
			detalhar_aguardando(pessoas)
		for pessoa in pessoas:
			pessoa.eh_nova = pessoa.data_primeiro_contato >= corte_nova

		# Atalhos do topo: retrato de toda a fila, independente dos filtros.
		context['resumo'] = filtrar_aguardando(anotar_conversa(pessoas_visiveis(user))).aggregate(
			total=Count('pk'),
			sem_responsavel=Count('pk', filter=Q(responsavel_atual__isnull=True)),
			novas=Count('pk', filter=Q(data_primeiro_contato__gte=corte_nova)),
			meus=Count('pk', filter=Q(responsavel_atual=user)),
		)
		filtradas = self.filtrar(anotar_conversa(pessoas_visiveis(user)))
		context['total_aguardando'] = filtrar_aguardando(filtradas).count()
		context['total_respondidas'] = filtrar_respondidas(filtradas).count()

		params = self.request.GET.copy()
		params.pop('page', None)
		context['filtro_query'] = params.urlencode()
		params.pop('aba', None)
		context['abas_query'] = params.urlencode()

		context['aba'] = aba
		context['busca'] = self.request.GET.get('q', '').strip()
		context['responsavel_selecionado'] = self.request.GET.get('responsavel', '').strip()
		context['nova_atual'] = self.request.GET.get('nova', '').strip()
		context['status_atual'] = self.request.GET.get('status', '').strip()
		context['ordem_atual'] = self.request.GET.get('ordem', '').strip()
		context['filtros_ativos'] = sum(
			1 for chave in ('q', 'responsavel', 'nova', 'status') if self.request.GET.get(chave, '').strip()
		)
		context['responsaveis'] = (
			get_user_model().objects.filter(primeiros_contatos_responsaveis__isnull=False)
			.distinct()
			.order_by('first_name', 'username')
		)
		context['status_choices'] = PrimeiroContato.StatusAcolhimento.choices
		context['pode_conversar'] = pode_conversar_pessoas(user)
		context['ve_toda_base'] = ve_toda_base(user)
		context['dias_pessoa_nova'] = DIAS_PESSOA_NOVA
		context['dias_respondidas'] = DIAS_RESPONDIDAS
		return context


class PrimeiroContatoEnfileirarMensagemView(LoginRequiredMixin, ConversasPessoasPermissaoMixin, View):
	def post(self, request, pk, *args, **kwargs):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		form = EnfileirarMensagemForm(request.POST)

		if form.is_valid():
			mensagem = form.save(commit=False)
			mensagem.pessoa = pessoa
			mensagem.criado_por = request.user
			mensagem.prioridade = 5
			mensagem.agendada_para = None
			# Canal fixo em WhatsApp por enquanto (envio por e-mail desativado).
			mensagem.canal = MensagemContato.CanalChoices.WHATSAPP
			mensagem.direcao = MensagemContato.DirecaoChoices.SAIDA
			mensagem.status_fila = MensagemContato.StatusFilaChoices.PENDENTE

			if mensagem.canal == MensagemContato.CanalChoices.WHATSAPP:
				bloqueio = motivo_bloqueio_livre(pessoa)
				if bloqueio:
					messages.error(request, bloqueio[1])
					return redirect('pessoas-mensagens', pk=pessoa.pk)

			mensagem.save()
			messages.success(request, 'Mensagem enfileirada com sucesso.')
			return redirect('pessoas-mensagens', pk=pessoa.pk)

		messages.error(request, 'Nao foi possivel enfileirar a mensagem. Verifique os campos.')
		for campo, erros in form.errors.items():
			for erro in erros:
				messages.error(request, f'{campo}: {erro}')
		return redirect('pessoas-mensagens', pk=pessoa.pk)


class EnviarTemplateContinuarView(LoginRequiredMixin, ConversasPessoasPermissaoMixin, View):
	"""Enfileira o template de continuacao para reabrir a janela de 24h do WhatsApp."""

	def post(self, request, pk, *args, **kwargs):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		tipo_template = TemplateWhatsapp.Tipo.CONTINUAR
		usa_evolution = template_config.usando_evolution()
		usa_meta = template_config.usando_meta()
		if not template_config.continuar_configurado():
			messages.error(request, template_config.mensagem_nao_configurado(tipo_template))
			return redirect('pessoas-mensagens', pk=pessoa.pk)

		bloqueio = motivo_bloqueio_template_continuar(pessoa)
		if bloqueio:
			messages.error(request, bloqueio[1])
			return redirect('pessoas-mensagens', pk=pessoa.pk)

		nome = (pessoa.nome or '').strip() or 'amigo(a)'
		metadata_envio = {'tipo_template': tipo_template}
		if usa_meta:
			metadata_envio['meta_template'] = template_config.montar_meta_template(tipo_template, pessoa)
		if usa_evolution:
			texto_evolution = template_config.continuar_texto_evolution().replace('{nome}', nome)
			metadata_envio['evolution_texto'] = texto_evolution
			conteudo = texto_evolution
		elif usa_meta:
			conteudo = template_config.conteudo_template(
				metadata_envio['meta_template'], 'Template de continuacao enfileirado',
			)
		else:
			conteudo = 'Template de continuacao enfileirado'

		MensagemContato.objects.create(
			pessoa=pessoa,
			criado_por=request.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			prioridade=5,
			conteudo=conteudo,
			metadata_envio=metadata_envio,
		)
		messages.success(
			request,
			'Template de continuacao enfileirado. Quando a pessoa responder, a janela de 24h reabre.',
		)
		return redirect('pessoas-mensagens', pk=pessoa.pk)


class MensagemContatoExcluirView(LoginRequiredMixin, ConversasPessoasPermissaoMixin, View):
	def post(self, request, pk, *args, **kwargs):
		mensagem = get_object_or_404(
			filtrar_por_pessoa(MensagemContato.objects.select_related('pessoa'), request.user), pk=pk,
		)
		pessoa = mensagem.pessoa
		primeira_mensagem = (
			MensagemContato.objects.filter(pessoa=pessoa)
			.order_by('enfileirada_em', 'id')
			.first()
		)
		eh_primeira_mensagem = bool(primeira_mensagem and primeira_mensagem.pk == mensagem.pk)
		next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or reverse('mensagens-fila')
		if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
			next_url = reverse('mensagens-fila')

		if mensagem.status_fila != MensagemContato.StatusFilaChoices.PENDENTE:
			messages.error(request, 'A mensagem so pode ser excluida enquanto estiver pendente.')
			return redirect(next_url)

		mensagem.delete()
		if eh_primeira_mensagem and pessoa.status == PrimeiroContato.StatusAcolhimento.ROBO:
			pessoa.status = PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO
			pessoa.save(update_fields=['status', 'atualizado_em'])
			messages.success(request, 'Mensagem excluida e status da pessoa retornado para Primeiro contato.')
			return redirect(next_url)

		messages.success(request, 'Mensagem excluida com sucesso.')
		return redirect(next_url)
