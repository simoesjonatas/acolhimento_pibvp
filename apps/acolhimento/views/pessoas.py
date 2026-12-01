"""Pessoas: lista, cadastro (equipe e QR code), ficha, status, responsavel, edicao e exportacao."""
import csv
import re
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView

from apps.acolhimento import visibilidade
from apps.acolhimento.visibilidade import pessoas_visiveis, ve_toda_base
from apps.acolhimento import atencao, boas_vindas, numero_whatsapp, rodizio
from apps.acolhimento.forms import (
	AutoCadastroPrimeiroContatoForm,
	InteracaoAcolhimentoForm,
	PrimeiroContatoForm,
	RegistroGabineteForm,
	RelatorioPessoasForm,
	pastores_queryset,
	responsaveis_queryset,
	rotulo_usuario,
)
from apps.acolhimento.models import (
	ConviteQuestionario,
	InteracaoAcolhimento,
	MensagemContato,
	PrimeiroContato,
	Questionario,
)
from apps.acolhimento.reports import filtrar_pessoas, gerar_relatorio, resumo_filtros, resumo_pessoas
from apps.acolhimento.whatsapp_rules import filtrar_janela_aberta, filtrar_janela_fechada

from apps.acolhimento.views.comum import (
	AdminPermissaoMixin,
	como_conheceu_filtro_choices,
	convite_membresia,
	pode_ver_gabinete,
	pode_ver_questionario,
	redirect_ficha,
)


class PrimeiroContatoQuerysetMixin:
	sort_map = {
		'nome': 'nome',
		'telefone': 'telefone_whatsapp',
		'email': 'email',
		'status': 'status',
		'data': 'data_primeiro_contato',
	}

	def get_sort_state(self):
		sort_coluna = self.request.GET.get('sort', 'data').strip()
		direcao = self.request.GET.get('direcao', 'desc').strip().lower()

		if sort_coluna not in self.sort_map:
			sort_coluna = 'data'
		if direcao not in ('asc', 'desc'):
			direcao = 'desc'

		return sort_coluna, direcao

	def get_filtered_queryset(self, queryset):
		busca = self.request.GET.get('q', '').strip()
		# Telefone completo na busca: acha a pessoa mesmo que seja de outro voluntario
		# (se ela passou o numero, quem busca esta com ela) e libera ate sair do sistema.
		ids_telefone = visibilidade.ids_por_telefone(busca) if busca else []
		self.liberadas_pela_busca = []
		if ids_telefone and not ve_toda_base(self.request.user):
			proprias = set(pessoas_visiveis(self.request.user).filter(pk__in=ids_telefone).values_list('pk', flat=True))
			self.liberadas_pela_busca = [pk for pk in ids_telefone if pk not in proprias]
			visibilidade.liberar(self.request, self.liberadas_pela_busca)
		queryset = pessoas_visiveis(self.request.user, queryset)
		status = self.request.GET.get('status', '').strip()
		origem = self.request.GET.get('origem', '').strip()
		iniciou_interacao = self.request.GET.get('iniciou_interacao', '').strip()
		janela = self.request.GET.get('janela', '').strip()
		meus = self.request.GET.get('meus', '').strip()
		como_conheceu = self.request.GET.get('como_conheceu', '').strip()
		pastor = self.request.GET.get('pastor', '').strip()
		sort_coluna, direcao = self.get_sort_state()

		if meus == '1':
			queryset = queryset.filter(responsavel_atual=self.request.user)

		# Links do painel da equipe: as pessoas de um voluntario (ou sem responsavel).
		responsavel = self.request.GET.get('responsavel', '').strip()
		if ve_toda_base(self.request.user):
			if responsavel == 'sem':
				queryset = queryset.filter(responsavel_atual__isnull=True)
			elif responsavel.isdigit():
				queryset = queryset.filter(responsavel_atual_id=int(responsavel))

		if como_conheceu:
			queryset = queryset.filter(como_conheceu=como_conheceu)

		# Gabinete e restrito: o filtro por pastor so vale para quem pode ver o gabinete.
		if pastor.isdigit() and pode_ver_gabinete(self.request.user):
			queryset = queryset.filter(registros_gabinete__pastor_id=int(pastor)).distinct()

		if busca:
			# O telefone tambem casa formatado ("(21) 97155-9396", com 55, sem o 9).
			queryset = queryset.filter(
				Q(nome__icontains=busca)
				| Q(telefone_whatsapp__icontains=busca)
				| Q(email__icontains=busca)
				| Q(religiao__icontains=busca)
				| Q(pk__in=ids_telefone)
			)

		if status in PrimeiroContato.StatusAcolhimento.values:
			queryset = queryset.filter(status=status)

		if origem:
			queryset = queryset.filter(origem_cadastro=origem)

		if iniciou_interacao == 'sim':
			queryset = queryset.filter(iniciou_interacao=True)
		elif iniciou_interacao == 'nao':
			queryset = queryset.filter(iniciou_interacao=False)

		if janela == 'aberta':
			queryset = filtrar_janela_aberta(queryset)
		elif janela == 'fechada':
			queryset = filtrar_janela_fechada(queryset)

		if self.request.GET.get('atencao', '').strip() == '1':
			queryset = atencao.anotar_ultimo_contato(queryset).filter(atencao.filtro_atrasados())
			if 'sort' not in self.request.GET:
				# Sem ordenacao escolhida: quem esta parado ha mais tempo primeiro.
				return queryset.order_by('ultimo_contato', 'pk')

		ordering = self.sort_map.get(sort_coluna, 'data_primeiro_contato')
		if direcao == 'desc':
			ordering = f'-{ordering}'

		queryset = queryset.order_by(ordering)
		return queryset


class PrimeiroContatoListView(LoginRequiredMixin, PrimeiroContatoQuerysetMixin, ListView):
	template_name = 'pessoas.html'
	model = PrimeiroContato
	context_object_name = 'pessoas'
	paginate_by = 10

	def get_queryset(self):
		queryset = super().get_queryset()
		queryset = self.get_filtered_queryset(queryset)
		retorno_pendente_subquery = MensagemContato.objects.filter(
			pessoa=OuterRef('pk'),
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			visualizada_equipe_em__isnull=True,
		)
		queryset = queryset.annotate(has_novo_retorno=Exists(retorno_pendente_subquery))

		return queryset

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query_params = self.request.GET.copy()
		query_params.pop('page', None)
		filtro_query = query_params.urlencode()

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
		context['origem_atual'] = self.request.GET.get('origem', '').strip()
		context['iniciou_interacao_atual'] = self.request.GET.get('iniciou_interacao', '').strip()
		context['janela_atual'] = self.request.GET.get('janela', '').strip()
		context['meus_atual'] = self.request.GET.get('meus', '').strip()
		context['atencao_atual'] = self.request.GET.get('atencao', '').strip()
		context['ve_toda_base'] = ve_toda_base(self.request.user)
		context['liberadas_pela_busca'] = len(getattr(self, 'liberadas_pela_busca', []))
		responsavel = self.request.GET.get('responsavel', '').strip()
		if context['ve_toda_base'] and responsavel.isdigit():
			context['responsavel_filtrado'] = get_user_model().objects.filter(pk=int(responsavel)).first()
		elif context['ve_toda_base'] and responsavel == 'sem':
			context['responsavel_filtrado'] = 'sem'
		if context['atencao_atual'] == '1':
			atencao.marcar(context['pessoas'])
		sem_whatsapp = numero_whatsapp.falhas_por_pessoa([p.pk for p in context['pessoas']])
		for pessoa in context['pessoas']:
			pessoa.numero_nao_recebe = pessoa.pk in sem_whatsapp
		context['como_conheceu_atual'] = self.request.GET.get('como_conheceu', '').strip()
		context['como_conheceu_choices'] = como_conheceu_filtro_choices()
		context['pastor_atual'] = self.request.GET.get('pastor', '').strip()
		context['pode_ver_gabinete'] = pode_ver_gabinete(self.request.user)
		if context['pode_ver_gabinete']:
			context['pastores_choices'] = [(p.pk, rotulo_usuario(p)) for p in pastores_queryset()]
		context['status_choices'] = PrimeiroContato.StatusAcolhimento.choices
		context['origem_choices'] = PrimeiroContato.OrigemCadastroChoices.choices
		context['sort_coluna_atual'] = sort_coluna_atual
		context['sort_direcao_atual'] = sort_direcao_atual
		context['sort_links'] = sort_links
		context['total_filtrado'] = context['paginator'].count
		context['filtro_query'] = filtro_query
		return context


def _salvar_sem_telefone_repetido(view, form):
	"""CreateView.form_valid protegido: dois envios do mesmo formulario (clique duplo)
	disputavam o mesmo numero; o banco recusa o segundo e o formulario mostra o erro."""
	try:
		with transaction.atomic():
			return CreateView.form_valid(view, form)
	except IntegrityError:
		form.instance.pk = None
		form.add_error('telefone_whatsapp', 'Este número de WhatsApp já está cadastrado.')
		return None


class PrimeiroContatoCreateView(LoginRequiredMixin, CreateView):
	template_name = 'pessoa_form.html'
	form_class = PrimeiroContatoForm
	success_url = reverse_lazy('pessoas-lista')

	def form_valid(self, form):
		form.instance.origem_cadastro = PrimeiroContato.OrigemCadastroChoices.EQUIPE
		form.instance.criado_por = self.request.user
		# So vira responsavel quem conversa com as pessoas. Quem so cadastra deixa a pessoa
		# sem responsavel (senao ela ficaria presa com alguem que nao consegue responder):
		# ela vai para a equipe pelo rodizio quando interagir e pedir alguem.
		atende = rodizio.atende_mensagens(self.request.user)
		if not form.instance.responsavel_atual_id and atende:
			form.instance.responsavel_atual = self.request.user
		response = _salvar_sem_telefone_repetido(self, form)
		if response is None:
			return self.form_invalid(form)
		textos = ['Pessoa cadastrada com sucesso.']
		if not atende:
			textos.append('Ela fica sem responsável até falar com o atendimento e pedir alguém da equipe.')
		if boas_vindas.ao_cadastrar(self.object, self.request.user):
			textos.append('Boas-vindas enviadas para a fila do WhatsApp.')
		messages.success(self.request, ' '.join(textos))
		return response

	def form_invalid(self, form):
		messages.error(self.request, 'Nao foi possivel salvar. Verifique os campos e tente novamente.')
		return super().form_invalid(form)


class AutoCadastroCreateView(CreateView):
	template_name = 'auto_cadastro_form.html'
	form_class = AutoCadastroPrimeiroContatoForm
	success_url = reverse_lazy('auto-cadastro-sucesso')

	def form_valid(self, form):
		form.instance.origem_cadastro = PrimeiroContato.OrigemCadastroChoices.AUTO_CADASTRO
		form.instance.criado_por = None
		response = _salvar_sem_telefone_repetido(self, form)
		if response is None:
			return self.form_invalid(form)
		# Sem rodizio aqui: a pessoa so ganha responsavel quando interagir e pedir alguem.
		boas_vindas.ao_cadastrar(self.object)
		return response


class AutoCadastroSuccessView(TemplateView):
	template_name = 'auto_cadastro_sucesso.html'

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		# Opt-in-first (anti-bloqueio): oferece a PESSOA iniciar a conversa. Quando ela
		# manda a 1a mensagem, o webhook marca iniciou_interacao=True e o atendimento
		# reativo assume — sem cold outreach (o maior fator de bloqueio do WhatsApp).
		numero = re.sub(r'\D', '', getattr(settings, 'PIB_WHATSAPP_NUMERO_OPTIN', '') or '')
		if numero:
			texto = (getattr(settings, 'PIB_WHATSAPP_OPTIN_TEXTO', '') or '').strip()
			sufixo = f'?text={quote(texto)}' if texto else ''
			context['whatsapp_optin_url'] = f'https://wa.me/{numero}{sufixo}'
		return context


class PrimeiroContatoDetailView(LoginRequiredMixin, DetailView):
	template_name = 'pessoa_detail.html'
	model = PrimeiroContato
	context_object_name = 'pessoa'

	def get_queryset(self):
		return pessoas_visiveis(self.request.user, super().get_queryset())

	def get_timeline_queryset(self):
		queryset = self.object.interacoes.all()
		busca = self.request.GET.get('timeline_q', '').strip()
		tipo = self.request.GET.get('timeline_tipo', '').strip()
		ordem = self.request.GET.get('timeline_ordem', 'desc').strip()

		if busca:
			queryset = queryset.filter(
				Q(descricao__icontains=busca)
				| Q(tipo__icontains=busca)
			)

		tipos_validos = {choice[0] for choice in InteracaoAcolhimento.TipoInteracao.choices}
		if tipo in tipos_validos:
			queryset = queryset.filter(tipo=tipo)
		else:
			tipo = ''

		if ordem == 'asc':
			queryset = queryset.order_by('data_interacao', 'hora_interacao', 'criado_em')
		else:
			ordem = 'desc'
			queryset = queryset.order_by('-data_interacao', '-hora_interacao', '-criado_em')

		return queryset, {
			'timeline_q': busca,
			'timeline_tipo': tipo,
			'timeline_ordem': ordem,
		}

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		interacoes, timeline_filtros = self.get_timeline_queryset()
		context['interacoes'] = interacoes
		context['timeline_total'] = self.object.interacoes.count()
		context['timeline_total_filtrado'] = interacoes.count()
		context['timeline_filtros'] = timeline_filtros
		context['timeline_tipo_choices'] = InteracaoAcolhimento.TipoInteracao.choices
		context['interacao_form'] = kwargs.get('interacao_form', InteracaoAcolhimentoForm())
		context['tem_novo_retorno'] = self.object.mensagens.filter(
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			visualizada_equipe_em__isnull=True,
		).exists()
		# A ultima coisa que a pessoa disse foi o botao "Agora nao" do template da Meta.
		ultima_entrada = (
			self.object.mensagens.filter(direcao=MensagemContato.DirecaoChoices.ENTRADA)
			.order_by('-enfileirada_em', '-id')
			.first()
		)
		context['pediu_falar_depois'] = (
			ultima_entrada
			if ultima_entrada and (ultima_entrada.metadata_resposta or {}).get('meta_botao') == 'agora_nao'
			else None
		)

		# Fluxo evolutivo do acolhimento, na ordem de declaracao do TextChoices.
		valores = list(PrimeiroContato.StatusAcolhimento.values)
		atual_index = valores.index(self.object.status) if self.object.status in valores else -1
		status_fluxo = []
		for indice, (valor, rotulo) in enumerate(PrimeiroContato.StatusAcolhimento.choices):
			if indice < atual_index:
				estado = 'concluido'
			elif indice == atual_index:
				estado = 'atual'
			else:
				estado = 'futuro'
			status_fluxo.append({'valor': valor, 'rotulo': rotulo, 'estado': estado})

		context['status_choices'] = PrimeiroContato.StatusAcolhimento.choices
		context['status_atual'] = self.object.status
		context['status_fluxo'] = status_fluxo
		context['falha_numero'] = numero_whatsapp.falha_do_numero(self.object)

		user = self.request.user
		ver_questionario = pode_ver_questionario(user)
		context['pode_ver_questionario'] = ver_questionario
		context['pode_excluir_convite'] = user.is_staff or user.is_superuser

		# Gabinete pastoral: nem os registros vao para o contexto de quem nao pode ver.
		ver_gabinete = pode_ver_gabinete(user)
		context['pode_ver_gabinete'] = ver_gabinete
		if ver_gabinete:
			context['registros_gabinete'] = self.object.registros_gabinete.select_related('criado_por', 'pastor')
			context['gabinete_form'] = RegistroGabineteForm(usuario=user)

		pode_gerenciar_responsavel = user.is_staff or user.is_superuser
		context['pode_gerenciar_responsavel'] = pode_gerenciar_responsavel
		if pode_gerenciar_responsavel:
			# So quem tem o perfil "Mensagens das pessoas" ou Pastor (o atual continua na lista).
			context['usuarios_responsaveis'] = responsaveis_queryset(incluir=self.object.responsavel_atual_id)
		else:
			context['usuarios_responsaveis'] = get_user_model().objects.none()

		convites = []
		if ver_questionario:
			convites = list(self.object.convites_questionario.select_related('questionario'))
			for convite in convites:
				convite.link = self.request.build_absolute_uri(
					reverse('responder-questionario', kwargs={'token': convite.token})
				)
			context['convites_questionario'] = convites
			questionarios_ativos = Questionario.objects.filter(ativo=True)
			membresia = Questionario.membresia()
			if membresia and self.object.status != PrimeiroContato.StatusAcolhimento.PARTICIPANTE:
				questionarios_ativos = questionarios_ativos.exclude(pk=membresia.pk)
			context['questionarios_ativos'] = questionarios_ativos
		else:
			context['convites_questionario'] = []
			context['questionarios_ativos'] = Questionario.objects.none()

		# `?membresia=<pk>` chega do redirect da troca de status: abre o pop-up
		# perguntando se a equipe quer preencher agora ou enviar o link. Nao depende do
		# perfil de questionarios: quem mudou para Ingressante precisa do link.
		convite_destacado = (self.request.GET.get('membresia') or '').strip()
		membresia_convite = None
		if convite_destacado.isdigit():
			membresia_convite = (
				self.object.convites_questionario.select_related('questionario')
				.filter(pk=int(convite_destacado)).first()
			)
			if membresia_convite is not None and membresia_convite.respondido:
				membresia_convite = None
		if membresia_convite is not None:
			membresia_convite.link = self.request.build_absolute_uri(
				reverse('responder-questionario', kwargs={'token': membresia_convite.token})
			)
		context['membresia_convite'] = membresia_convite
		# Sem a aba Questionarios (sem o perfil): botao para reabrir o link pendente.
		context['membresia_pendente'] = None
		if not ver_questionario and self.object.status == PrimeiroContato.StatusAcolhimento.PARTICIPANTE:
			membresia = Questionario.membresia()
			if membresia is not None:
				context['membresia_pendente'] = (
					self.object.convites_questionario.filter(
						questionario=membresia, status=ConviteQuestionario.StatusConvite.PENDENTE,
					).order_by('-criado_em').first()
				)

		# Aba aberta: vem do ?aba= (redirects e F5) e so vale se o usuario pode ver a aba.
		abas = {'timeline', 'dados'}
		if ver_questionario:
			abas.add('questionarios')
		if ver_gabinete:
			abas.add('gabinete')
		aba = (self.request.GET.get('aba') or '').strip()
		context['aba_ativa'] = aba if aba in abas else 'timeline'
		return context

	def post(self, request, *args, **kwargs):
		self.object = self.get_object()
		form = InteracaoAcolhimentoForm(request.POST)

		if form.is_valid():
			interacao = form.save(commit=False)
			interacao.pessoa = self.object
			interacao.save()
			messages.success(request, 'Evento adicionado na timeline com sucesso.')
			return redirect('pessoas-detalhe', pk=self.object.pk)

		messages.error(request, 'Nao foi possivel adicionar o evento. Revise os dados informados.')
		context = self.get_context_data(interacao_form=form)
		return self.render_to_response(context)


class PrimeiroContatoStatusUpdateView(LoginRequiredMixin, View):
	def post(self, request, pk, *args, **kwargs):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		novo_status = (request.POST.get('status') or '').strip()

		if novo_status not in PrimeiroContato.StatusAcolhimento.values:
			messages.error(request, 'Status invalido.')
			return redirect('pessoas-detalhe', pk=pessoa.pk)

		if novo_status == pessoa.status:
			messages.info(request, 'A pessoa ja esta neste status.')
			return redirect('pessoas-detalhe', pk=pessoa.pk)

		status_anterior_label = pessoa.get_status_display()
		pessoa.status = novo_status
		pessoa.save(update_fields=['status', 'atualizado_em'])

		InteracaoAcolhimento.objects.create(
			pessoa=pessoa,
			tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
			descricao=f'Status alterado de "{status_anterior_label}" para "{pessoa.get_status_display()}".',
		)

		messages.success(request, f'Status atualizado para "{pessoa.get_status_display()}".')

		# Participante e o gatilho da membresia: ja deixa o link pronto e abre o
		# pop-up para a equipe escolher entre preencher na hora ou enviar.
		# Vale para quem mudou o status, com ou sem o perfil de mensagens: quem esta na
		# recepcao preenche com a pessoa na hora (o envio pelo WhatsApp pede o perfil).
		if novo_status == PrimeiroContato.StatusAcolhimento.PARTICIPANTE:
			convite, criado = convite_membresia(pessoa, request.user)
			if convite is None:
				messages.warning(
					request,
					'Nenhum questionario de membresia ativo com perguntas: o link nao foi gerado.',
				)
			elif not convite.respondido:
				if criado:
					messages.success(request, 'Link do questionario de membresia gerado.')
				url = reverse('pessoas-detalhe', kwargs={'pk': pessoa.pk})
				return redirect(f'{url}?membresia={convite.pk}')

		return redirect('pessoas-detalhe', pk=pessoa.pk)


class PrimeiroContatoResponsavelUpdateView(LoginRequiredMixin, AdminPermissaoMixin, View):
	"""Associa ou troca o responsavel atual. Apenas staff/superuser podem alterar."""

	@staticmethod
	def _rotulo(usuario):
		if usuario is None:
			return 'Ninguem'
		return usuario.get_full_name() or usuario.get_username()

	def post(self, request, pk, *args, **kwargs):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		responsavel_id = (request.POST.get('responsavel_atual') or '').strip()

		if responsavel_id:
			novo_responsavel = responsaveis_queryset().filter(pk=responsavel_id).first() if responsavel_id.isdigit() else None
			if novo_responsavel is None:
				messages.error(request, 'Responsavel invalido: escolha alguem com o perfil de mensagens ou de pastor.')
				return redirect_ficha(pessoa.pk, 'dados')
		else:
			novo_responsavel = None

		anterior = pessoa.responsavel_atual
		if novo_responsavel == anterior:
			messages.info(request, 'Nenhuma alteracao no responsavel.')
			return redirect_ficha(pessoa.pk, 'dados')

		pessoa.responsavel_atual = novo_responsavel
		pessoa.save(update_fields=['responsavel_atual', 'atualizado_em'])

		InteracaoAcolhimento.objects.create(
			pessoa=pessoa,
			tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
			descricao=f'Responsavel alterado de "{self._rotulo(anterior)}" para "{self._rotulo(novo_responsavel)}".',
		)

		messages.success(request, f'Responsavel atualizado para "{self._rotulo(novo_responsavel)}".')
		return redirect_ficha(pessoa.pk, 'dados')


class PrimeiroContatoUpdateView(LoginRequiredMixin, UpdateView):
	template_name = 'pessoa_form.html'
	model = PrimeiroContato
	form_class = PrimeiroContatoForm
	success_url = reverse_lazy('pessoas-lista')

	def get_queryset(self):
		return pessoas_visiveis(self.request.user, super().get_queryset())

	def form_valid(self, form):
		telefone_mudou = 'telefone_whatsapp' in form.changed_data
		response = super().form_valid(form)
		messages.success(self.request, 'Cadastro atualizado com sucesso.')
		# Telefone corrigido: o aviso de "numero nao recebe" deixa de valer.
		if telefone_mudou:
			numero_whatsapp.marcar_numero_corrigido(self.object)
		return response

	def form_invalid(self, form):
		messages.error(self.request, 'Nao foi possivel atualizar. Verifique os campos e tente novamente.')
		return super().form_invalid(form)


class PrimeiroContatoDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
	template_name = 'pessoa_confirm_delete.html'
	model = PrimeiroContato
	context_object_name = 'pessoa'
	success_url = reverse_lazy('pessoas-lista')
	raise_exception = True

	def test_func(self):
		return self.request.user.is_staff or self.request.user.is_superuser

	def delete(self, request, *args, **kwargs):
		messages.success(request, 'Cadastro excluido com sucesso.')
		return super().delete(request, *args, **kwargs)


class PrimeiroContatoExportCsvView(LoginRequiredMixin, PrimeiroContatoQuerysetMixin, View):
	def get(self, request, *args, **kwargs):
		queryset = self.get_filtered_queryset(PrimeiroContato.objects.all())

		response = HttpResponse(content_type='text/csv; charset=utf-8')
		response['Content-Disposition'] = 'attachment; filename="primeiros_contatos.csv"'

		writer = csv.writer(response)
		writer.writerow([
			'Nome',
			'Telefone WhatsApp',
			'Primeira vez',
			'Como conheceu',
			'O que busca',
			'Responsavel atual',
			'E-mail',
			'Genero',
			'Idade',
			'Religiao',
			'Estado civil',
			'Cidade',
			'Status',
			'Data do primeiro contato',
			'Observacoes',
		])

		for pessoa in queryset:
			if pessoa.responsavel_atual:
				responsavel_nome = pessoa.responsavel_atual.get_full_name() or pessoa.responsavel_atual.get_username()
			else:
				responsavel_nome = ''

			writer.writerow([
				pessoa.nome,
				pessoa.telefone_whatsapp,
				'Sim' if pessoa.primeira_vez else 'Nao',
				pessoa.get_como_conheceu_display(),
				pessoa.get_o_que_busca_display(),
				responsavel_nome,
				pessoa.email,
				pessoa.get_genero_display(),
				pessoa.idade,
				pessoa.religiao,
				pessoa.get_estado_civil_display(),
				pessoa.cidade,
				pessoa.get_status_display(),
				pessoa.data_primeiro_contato.strftime('%d/%m/%Y'),
				pessoa.observacoes,
			])

		return response


class RelatorioPessoasView(AdminPermissaoMixin, View):
	template_name = 'relatorio_pessoas.html'

	def get(self, request, *args, **kwargs):
		tem_filtros = bool(request.GET)
		form = RelatorioPessoasForm(request.GET or None)
		context = {'form': form, 'resumo': None}

		if tem_filtros:
			if form.is_valid():
				queryset = filtrar_pessoas(form.cleaned_data)
				if request.GET.get('acao') == 'gerar':
					return gerar_relatorio(
						queryset,
						form.cleaned_data['colunas'],
						form.cleaned_data['formato'],
						resumo_filtros(form.cleaned_data),
					)
				context['resumo'] = resumo_pessoas(queryset)
		else:
			context['resumo'] = resumo_pessoas(PrimeiroContato.objects.all())

		return render(request, self.template_name, context)
