"""Questionarios: cadastro, perguntas, convites, respostas e a pagina publica de resposta."""
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, F, Max, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views import View
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView

from apps.acolhimento.visibilidade import filtrar_por_pessoa, pessoas_visiveis
from apps.acolhimento import convite_whatsapp
from apps.acolhimento.forms import PerguntaForm, QuestionarioForm, ResponderQuestionarioForm
from apps.acolhimento.models import (
	ConviteQuestionario,
	InteracaoAcolhimento,
	MensagemContato,
	PerguntaQuestionario,
	PrimeiroContato,
	Questionario,
	RespostaPergunta,
)
from apps.acolhimento.reports import gerar_exportacao_respostas

from apps.acolhimento.views.comum import (
	AdminPermissaoMixin,
	ConversasPessoasPermissaoMixin,
	SuperAdminPermissaoMixin,
	motivo_bloqueio_convite,
	redirect_ficha,
)


# ----------------------------------------------------------------------------
# Questionarios (construtor + convites + resposta publica)
# ----------------------------------------------------------------------------

class QuestionarioListView(SuperAdminPermissaoMixin, ListView):
	template_name = 'questionarios_lista.html'
	model = Questionario
	context_object_name = 'questionarios'

	def get_queryset(self):
		return Questionario.objects.annotate(total_perguntas=Count('perguntas'))


class ConviteRespostasQuerysetMixin:
	"""Filtros da central de respostas: a listagem e a exportacao usam os mesmos."""

	def get_filtered_queryset(self):
		queryset = (
			ConviteQuestionario.objects
			.select_related('pessoa', 'questionario', 'criado_por', 'respondido_por')
			.prefetch_related(
				'questionario__perguntas',
				Prefetch(
					'respostas',
					queryset=RespostaPergunta.objects.select_related('pergunta', 'opcao').order_by(
						'pergunta__ordem', 'pergunta__id'
					),
				),
			)
		)

		queryset = filtrar_por_pessoa(queryset, self.request.user)
		busca = self.request.GET.get('q', '').strip()
		status = self.request.GET.get('status', '').strip()
		questionario_id = self.request.GET.get('questionario', '').strip()
		status_pessoa = self.request.GET.get('status_pessoa', '').strip()
		ordem = self.request.GET.get('ordem', 'recentes').strip()

		if busca:
			queryset = queryset.filter(
				Q(pessoa__nome__icontains=busca)
				| Q(pessoa__telefone_whatsapp__icontains=busca)
				| Q(respondente_nome__icontains=busca)
				| Q(questionario__titulo__icontains=busca)
				| Q(respostas__valor_texto__icontains=busca)
				| Q(respostas__opcao__texto__icontains=busca)
			).distinct()

		if status in ConviteQuestionario.StatusConvite.values:
			queryset = queryset.filter(status=status)

		if questionario_id.isdigit():
			queryset = queryset.filter(questionario_id=int(questionario_id))

		# Status atual da pessoa (ex.: todos que estao Em gabinete).
		if status_pessoa in PrimeiroContato.StatusAcolhimento.values:
			queryset = queryset.filter(pessoa__status=status_pessoa)

		if ordem == 'antigos':
			queryset = queryset.order_by('criado_em', 'id')
		elif ordem == 'respondidos':
			queryset = queryset.order_by(F('respondido_em').desc(nulls_last=True), '-criado_em', '-id')
		else:
			queryset = queryset.order_by('-criado_em', '-id')

		return queryset

	def link_convite(self, convite):
		return self.request.build_absolute_uri(
			reverse('responder-questionario', kwargs={'token': convite.token})
		)


class QuestionarioRespostasListView(ConversasPessoasPermissaoMixin, ConviteRespostasQuerysetMixin, ListView):
	template_name = 'questionario_respostas.html'
	model = ConviteQuestionario
	context_object_name = 'convites'
	paginate_by = 12

	def get_queryset(self):
		return self.get_filtered_queryset()

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query_params = self.request.GET.copy()
		query_params.pop('page', None)

		for convite in context['convites']:
			respostas = {resposta.pergunta_id: resposta for resposta in convite.respostas.all()}
			convite.itens_resposta = [
				{'pergunta': pergunta, 'resposta': respostas.get(pergunta.id)}
				for pergunta in convite.questionario.perguntas.all()
			]
			convite.link = self.link_convite(convite)

		resumo = filtrar_por_pessoa(ConviteQuestionario.objects.all(), self.request.user).aggregate(
			total=Count('id'),
			pendentes=Count(
				'id',
				filter=Q(status=ConviteQuestionario.StatusConvite.PENDENTE),
			),
			respondidos=Count(
				'id',
				filter=Q(status=ConviteQuestionario.StatusConvite.RESPONDIDO),
			),
		)

		context['busca'] = self.request.GET.get('q', '').strip()
		context['status_atual'] = self.request.GET.get('status', '').strip()
		context['questionario_atual'] = self.request.GET.get('questionario', '').strip()
		context['status_pessoa_atual'] = self.request.GET.get('status_pessoa', '').strip()
		context['status_pessoa_choices'] = PrimeiroContato.StatusAcolhimento.choices
		context['ordem_atual'] = self.request.GET.get('ordem', 'recentes').strip()
		context['status_choices'] = ConviteQuestionario.StatusConvite.choices
		context['questionarios'] = Questionario.objects.order_by('titulo')
		context['resumo_convites'] = resumo
		context['total_filtrado'] = context['paginator'].count
		context['filtro_query'] = query_params.urlencode()
		return context


class QuestionarioRespostasExportView(ConversasPessoasPermissaoMixin, ConviteRespostasQuerysetMixin, View):
	"""Exporta (Excel ou CSV) todos os convites do filtro aplicado, sem paginacao."""

	def get(self, request, *args, **kwargs):
		return gerar_exportacao_respostas(
			list(self.get_filtered_queryset()),
			request.GET.get('formato', 'xlsx'),
			self.link_convite,
		)


class QuestionarioCreateView(SuperAdminPermissaoMixin, CreateView):
	template_name = 'questionario_form.html'
	form_class = QuestionarioForm

	def form_valid(self, form):
		form.instance.criado_por = self.request.user
		self.object = form.save()
		messages.success(self.request, 'Questionario criado. Adicione as perguntas.')
		return redirect('questionario-builder', pk=self.object.pk)


class QuestionarioUpdateView(SuperAdminPermissaoMixin, UpdateView):
	template_name = 'questionario_form.html'
	model = Questionario
	form_class = QuestionarioForm

	def get_success_url(self):
		return reverse('questionario-builder', kwargs={'pk': self.object.pk})


class QuestionarioDeleteView(SuperAdminPermissaoMixin, DeleteView):
	template_name = 'questionario_confirm_delete.html'
	model = Questionario
	context_object_name = 'questionario'
	success_url = reverse_lazy('questionarios-lista')


class QuestionarioBuilderView(SuperAdminPermissaoMixin, View):
	template_name = 'questionario_builder.html'

	def _render(self, request, questionario, form):
		return render(request, self.template_name, {
			'questionario': questionario,
			'perguntas': questionario.perguntas.prefetch_related('opcoes'),
			'form': form,
		})

	def get(self, request, pk):
		questionario = get_object_or_404(Questionario, pk=pk)
		return self._render(request, questionario, PerguntaForm())

	def post(self, request, pk):
		questionario = get_object_or_404(Questionario, pk=pk)
		form = PerguntaForm(request.POST)
		if form.is_valid():
			pergunta = form.save(commit=False)
			pergunta.questionario = questionario
			pergunta.ordem = (questionario.perguntas.aggregate(m=Max('ordem'))['m'] or 0) + 1
			pergunta.save()
			form.salvar_opcoes(pergunta)
			messages.success(request, 'Pergunta adicionada.')
			return redirect('questionario-builder', pk=questionario.pk)
		messages.error(request, 'Nao foi possivel adicionar a pergunta. Verifique os campos.')
		return self._render(request, questionario, form)


class QuestionarioPreviewView(SuperAdminPermissaoMixin, DetailView):
	template_name = 'questionario_preview.html'
	model = Questionario
	context_object_name = 'questionario'

	def get_queryset(self):
		return Questionario.objects.prefetch_related('perguntas__opcoes')

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		form = ResponderQuestionarioForm(
			questionario=self.object,
			initial={'respondente_nome': 'Nome do respondente'},
		)
		for field in form.fields.values():
			field.disabled = True
		context['form'] = form
		return context


class PerguntaUpdateView(SuperAdminPermissaoMixin, UpdateView):
	template_name = 'pergunta_form.html'
	model = PerguntaQuestionario
	form_class = PerguntaForm
	context_object_name = 'pergunta'

	def get_success_url(self):
		messages.success(self.request, 'Pergunta atualizada.')
		return reverse('questionario-builder', kwargs={'pk': self.object.questionario_id})


class PerguntaDeleteView(SuperAdminPermissaoMixin, View):
	def post(self, request, pk):
		pergunta = get_object_or_404(PerguntaQuestionario, pk=pk)
		questionario_id = pergunta.questionario_id
		pergunta.delete()
		messages.success(request, 'Pergunta removida.')
		return redirect('questionario-builder', pk=questionario_id)


class PerguntaMoverView(SuperAdminPermissaoMixin, View):
	def post(self, request, pk):
		pergunta = get_object_or_404(PerguntaQuestionario, pk=pk)
		direcao = request.POST.get('direcao')
		perguntas = list(pergunta.questionario.perguntas.all())
		ids = [p.id for p in perguntas]
		indice = ids.index(pergunta.id)
		alvo = indice - 1 if direcao == 'subir' else indice + 1
		if 0 <= alvo < len(perguntas):
			perguntas[indice], perguntas[alvo] = perguntas[alvo], perguntas[indice]
			for nova_ordem, item in enumerate(perguntas):
				if item.ordem != nova_ordem:
					item.ordem = nova_ordem
					item.save(update_fields=['ordem'])
		return redirect('questionario-builder', pk=pergunta.questionario_id)


class GerarConviteQuestionarioView(ConversasPessoasPermissaoMixin, View):
	def post(self, request, pk):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		questionario = get_object_or_404(Questionario, pk=request.POST.get('questionario'), ativo=True)
		bloqueio = motivo_bloqueio_convite(pessoa, questionario)
		if bloqueio:
			messages.error(request, bloqueio)
			return redirect_ficha(pessoa.pk, 'questionarios')

		if not questionario.perguntas.exists():
			messages.error(request, 'Este questionario ainda nao tem perguntas.')
			return redirect_ficha(pessoa.pk, 'questionarios')

		# Evita duplicar link ao clicar mais de uma vez: reaproveita o pendente existente.
		ja_pendente = ConviteQuestionario.objects.filter(
			pessoa=pessoa,
			questionario=questionario,
			status=ConviteQuestionario.StatusConvite.PENDENTE,
		).exists()
		if ja_pendente:
			messages.info(request, 'Ja existe um link pendente para este questionario.')
			return redirect_ficha(pessoa.pk, 'questionarios')

		with transaction.atomic():
			ConviteQuestionario.objects.create(
				questionario=questionario,
				pessoa=pessoa,
				criado_por=request.user,
			)
			InteracaoAcolhimento.objects.create(
				pessoa=pessoa,
				tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
				descricao=f'Link do questionario "{questionario.titulo}" gerado para preenchimento.',
			)
		messages.success(request, 'Link do questionario gerado.')
		return redirect_ficha(pessoa.pk, 'questionarios')


class ExcluirConviteQuestionarioView(AdminPermissaoMixin, View):
	def post(self, request, pk):
		convite = get_object_or_404(
			ConviteQuestionario.objects.select_related('pessoa', 'questionario'), pk=pk
		)
		pessoa = convite.pessoa
		pessoa_id = convite.pessoa_id
		questionario_titulo = convite.questionario.titulo
		with transaction.atomic():
			InteracaoAcolhimento.objects.create(
				pessoa=pessoa,
				tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
				descricao=f'Link do questionario "{questionario_titulo}" apagado.',
			)
			convite.delete()
		messages.success(request, 'Link do questionario removido.')
		return redirect_ficha(pessoa_id, 'questionarios')


class EnviarConviteWhatsappView(ConversasPessoasPermissaoMixin, View):
	def post(self, request, pk):
		convite = get_object_or_404(
			filtrar_por_pessoa(ConviteQuestionario.objects.select_related('pessoa', 'questionario'), request.user),
			pk=pk,
		)
		pessoa = convite.pessoa
		bloqueio = convite_whatsapp.motivo_bloqueio(pessoa)
		if bloqueio:
			messages.error(request, bloqueio)
			return redirect_ficha(pessoa.pk, 'questionarios')

		link = request.build_absolute_uri(
			reverse('responder-questionario', kwargs={'token': convite.token})
		)
		# Fora da janela de 24h vai pelo template de convite da Meta.
		conteudo, extra = convite_whatsapp.montar(pessoa, convite.questionario, link)
		with transaction.atomic():
			MensagemContato.objects.create(
				pessoa=pessoa,
				criado_por=request.user,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
				prioridade=5,
				conteudo=conteudo,
				metadata_envio={'convite_questionario_id': convite.pk, **extra},
			)
			InteracaoAcolhimento.objects.create(
				pessoa=pessoa,
				tipo=InteracaoAcolhimento.TipoInteracao.TENTATIVA_CONTATO,
				descricao=(
					f'Mensagem com link do questionario "{convite.questionario.titulo}" '
					'enfileirada para envio pelo WhatsApp'
					+ (' (template da Meta, janela de 24h fechada).' if extra else '.')
				),
			)
		if extra:
			messages.success(
				request,
				'Link enfileirado pelo template da Meta (a janela de 24h estava fechada). '
				'Quando a pessoa responder, a conversa reabre.',
			)
		else:
			messages.success(request, 'Mensagem com o link enfileirada no WhatsApp.')
		return redirect_ficha(pessoa.pk, 'questionarios')


class RespostaConviteDetailView(ConversasPessoasPermissaoMixin, DetailView):
	template_name = 'resposta_detail.html'
	model = ConviteQuestionario
	context_object_name = 'convite'

	def get_queryset(self):
		return filtrar_por_pessoa(super().get_queryset(), self.request.user)

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		respostas = {r.pergunta_id: r for r in self.object.respostas.select_related('opcao', 'pergunta')}
		context['itens'] = [
			{'pergunta': pergunta, 'resposta': respostas.get(pergunta.id)}
			for pergunta in self.object.questionario.perguntas.all()
		]
		return context


class ResponderQuestionarioView(View):
	"""Pagina publica (sem login) para responder um questionario via token."""

	template_name = 'responder_questionario.html'

	def get_convite(self, token):
		return get_object_or_404(
			ConviteQuestionario.objects.select_related('pessoa', 'questionario'), token=token
		)

	def get(self, request, token):
		convite = self.get_convite(token)
		if convite.respondido:
			return render(request, self.template_name, {'convite': convite, 'ja_respondido': True})
		nome_inicial = request.user.get_full_name() if request.user.is_authenticated else ''
		form = ResponderQuestionarioForm(
			questionario=convite.questionario,
			initial={'respondente_nome': nome_inicial},
		)
		return render(request, self.template_name, {'convite': convite, 'form': form})

	def post(self, request, token):
		convite = self.get_convite(token)
		if convite.respondido:
			return render(request, self.template_name, {'convite': convite, 'ja_respondido': True})

		form = ResponderQuestionarioForm(request.POST, questionario=convite.questionario)
		if form.is_valid():
			with transaction.atomic():
				form.salvar_respostas(convite)
				convite.status = ConviteQuestionario.StatusConvite.RESPONDIDO
				convite.respondido_em = timezone.now()
				convite.respondente_nome = form.cleaned_data['respondente_nome']
				if request.user.is_authenticated:
					convite.respondido_por = request.user
				convite.save(update_fields=['status', 'respondido_em', 'respondente_nome', 'respondido_por'])
				InteracaoAcolhimento.objects.create(
					pessoa=convite.pessoa,
					tipo=InteracaoAcolhimento.TipoInteracao.RESPOSTA_RECEBIDA,
					descricao=(
						f'Questionario "{convite.questionario.titulo}" respondido por '
						f'{convite.respondente_nome}.'
					),
				)
			return redirect('responder-questionario-sucesso')

		messages.error(request, 'Verifique os campos obrigatorios e tente novamente.')
		return render(request, self.template_name, {'convite': convite, 'form': form})


class ResponderSucessoView(TemplateView):
	template_name = 'responder_sucesso.html'
