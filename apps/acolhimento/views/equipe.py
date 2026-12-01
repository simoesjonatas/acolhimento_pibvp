"""Lideranca: painel da equipe e conversas da IA."""
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.mixins import UserPassesTestMixin
from django.views.generic import ListView, TemplateView

from apps.acolhimento.visibilidade import eh_lideranca
from apps.acolhimento import atencao, conversas_ia, painel_equipe
from apps.acolhimento.models import ConfiguracaoAtendimentoBot, PrimeiroContato

from apps.acolhimento.views.comum import AdminPermissaoMixin


class PainelEquipeView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
	"""Painel do lider: acolhidos, atrasos e tempo de resposta de cada voluntario."""

	template_name = 'painel_equipe.html'
	raise_exception = True

	def test_func(self):
		return eh_lideranca(self.request.user)

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		dias = self.request.GET.get('dias', '')
		dias = int(dias) if dias.isdigit() and int(dias) in painel_equipe.PERIODOS else painel_equipe.PERIODO_PADRAO
		context['painel'] = painel_equipe.resumo(dias)
		context['periodos'] = painel_equipe.PERIODOS
		context['prazos'] = [
			(PrimeiroContato.StatusAcolhimento(status).label, prazo) for status, prazo in atencao.PRAZO_DIAS.items()
		]
		return context


class ConversasIAView(LoginRequiredMixin, AdminPermissaoMixin, ListView):
	"""O que a IA fez com cada mensagem: pergunta, decisao, resposta e gasto."""

	template_name = 'conversas_ia.html'
	context_object_name = 'atendimentos'
	paginate_by = 25
	raise_exception = True

	def _dias(self):
		dias = self.request.GET.get('dias', '')
		if dias == 'todos':
			return None
		return int(dias) if dias.isdigit() and int(dias) in conversas_ia.PERIODOS else conversas_ia.PERIODO_PADRAO

	def get_queryset(self):
		return conversas_ia.atendimentos(
			dias=self._dias(),
			filtro=self.request.GET.get('filtro', ''),
			busca=self.request.GET.get('q', ''),
		)

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		conversas_ia.detalhar(context['atendimentos'])
		# Os numeros do topo seguem o periodo, mas nao o filtro (mostram o retrato todo).
		context['resumo'] = conversas_ia.resumo(conversas_ia.atendimentos(dias=self._dias()))
		dias = self._dias()
		context['dias_atual'] = 'todos' if dias is None else dias
		context['periodos'] = conversas_ia.PERIODOS
		context['filtros'] = [(chave, rotulo) for chave, (rotulo, _) in conversas_ia.FILTROS.items()]
		context['filtro_atual'] = self.request.GET.get('filtro', '')
		context['busca'] = self.request.GET.get('q', '').strip()
		params = self.request.GET.copy()
		params.pop('page', None)
		context['filtro_query'] = params.urlencode()
		cfg = ConfiguracaoAtendimentoBot.carregar()
		context['ia_ligada'] = cfg.ia_ativa
		return context
