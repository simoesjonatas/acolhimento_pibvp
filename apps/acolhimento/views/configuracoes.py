"""Configuracao das mensagens do WhatsApp (templates da Meta e textos)."""
import json

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse_lazy
from django.views import View
from django.views.generic import FormView

from apps.acolhimento import (
	alertas,
	convite_whatsapp,
	gabinete_avisos,
	rodizio,
	template_config,
	templates_tela,
)
from apps.acolhimento.forms import TemplatesWhatsappForm
from apps.acolhimento.models import TemplateWhatsapp

from apps.acolhimento.views.comum import SuperAdminPermissaoMixin


class ConfiguracaoTemplatesView(LoginRequiredMixin, SuperAdminPermissaoMixin, FormView):
	"""Tela (superusuario) para ligar as mensagens aos templates da Meta e aos textos."""

	template_name = 'configuracao_templates.html'
	form_class = TemplatesWhatsappForm
	success_url = reverse_lazy('configuracao-templates')
	raise_exception = True

	def get_initial(self):
		return {
			'opt_in_variables': template_config.opt_in_variables(),
			'opt_in_texto_evolution': template_config.opt_in_texto_evolution(),
			'opt_in_meta_nome': template_config.opt_in_meta_nome(),
			'opt_in_meta_idioma': template_config.opt_in_meta_idioma(),
			'continuar_variables': template_config.continuar_variables(),
			'continuar_texto_evolution': template_config.continuar_texto_evolution(),
			'continuar_meta_nome': template_config.continuar_meta_nome(),
			'continuar_meta_idioma': template_config.continuar_meta_idioma(),
			**self._initial_gabinete('gab_pessoa', TemplateWhatsapp.Tipo.GABINETE_PESSOA, gabinete_avisos.VARIAVEIS_PESSOA_PADRAO),
			**self._initial_gabinete('gab_pastor', TemplateWhatsapp.Tipo.GABINETE_PASTOR, gabinete_avisos.VARIAVEIS_PASTOR_PADRAO),
			**self._initial_gabinete('gab_lembrete', TemplateWhatsapp.Tipo.GABINETE_LEMBRETE, gabinete_avisos.VARIAVEIS_LEMBRETE_PADRAO),
			'resp_texto': rodizio.texto_aviso(),
			'resp_meta_nome': template_config.meta_nome_para(TemplateWhatsapp.Tipo.RESPONSAVEL_ATRIBUIDO),
			'resp_meta_idioma': template_config.meta_idioma_para(TemplateWhatsapp.Tipo.RESPONSAVEL_ATRIBUIDO),
			'resp_variables': json.dumps(
				template_config.variaveis_dict_para(TemplateWhatsapp.Tipo.RESPONSAVEL_ATRIBUIDO)
				or rodizio.VARIAVEIS_AVISO_PADRAO,
				ensure_ascii=False,
			),
			'quest_texto': (
				template_config.texto_evolution_para(TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO)
				or convite_whatsapp.TEXTO_PADRAO
			),
			'quest_meta_nome': template_config.meta_nome_para(TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO),
			'quest_meta_idioma': template_config.meta_idioma_para(TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO),
			'quest_variables': json.dumps(
				template_config.variaveis_dict_para(TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO)
				or convite_whatsapp.VARIAVEIS_PADRAO,
				ensure_ascii=False,
			),
			'alerta_texto': (
				template_config.texto_evolution_para(TemplateWhatsapp.Tipo.ALERTA_SISTEMA) or alertas.TEXTO_PADRAO
			),
			'alerta_meta_nome': template_config.meta_nome_para(TemplateWhatsapp.Tipo.ALERTA_SISTEMA),
			'alerta_meta_idioma': template_config.meta_idioma_para(TemplateWhatsapp.Tipo.ALERTA_SISTEMA),
			'alerta_variables': json.dumps(
				template_config.variaveis_dict_para(TemplateWhatsapp.Tipo.ALERTA_SISTEMA)
				or alertas.VARIAVEIS_PADRAO,
				ensure_ascii=False,
			),
		}

	@staticmethod
	def _initial_gabinete(prefixo, tipo, variaveis_padrao):
		return {
			f'{prefixo}_texto': gabinete_avisos.texto_para(tipo),
			f'{prefixo}_meta_nome': template_config.meta_nome_para(tipo),
			f'{prefixo}_meta_idioma': template_config.meta_idioma_para(tipo),
			f'{prefixo}_variables': json.dumps(
				template_config.variaveis_dict_para(tipo) or variaveis_padrao, ensure_ascii=False,
			),
		}

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		context['usa_evolution'] = template_config.usando_evolution()
		context['usa_meta'] = template_config.usando_meta()
		context['whatsapp_provider'] = template_config.provider()
		context['env_opt_in_texto_evolution'] = (settings.EVOLUTION_TEXTO_OPTIN or '').strip()
		context['env_continuar_texto_evolution'] = (settings.EVOLUTION_TEXTO_CONTINUAR or '').strip()
		context['env_opt_in_meta_nome'] = (getattr(settings, 'META_TEMPLATE_OPT_IN_NOME', '') or '').strip()
		context['env_continuar_meta_nome'] = (getattr(settings, 'META_TEMPLATE_CONTINUAR_NOME', '') or '').strip()
		context['configs'] = {
			cfg.tipo: cfg
			for cfg in TemplateWhatsapp.objects.select_related('atualizado_por')
		}
		abas = templates_tela.montar_abas(
			context['form'],
			usa_meta=context['usa_meta'],
			usa_evolution=context['usa_evolution'],
			configs=context['configs'],
			env={
				'opt_in': {
					'nome': context['env_opt_in_meta_nome'],
					'texto': context['env_opt_in_texto_evolution'],
				},
				'continuar': {
					'nome': context['env_continuar_meta_nome'],
					'texto': context['env_continuar_texto_evolution'],
				},
			},
		)
		context['abas'] = abas
		# Com erro, abre a primeira aba que tem campo para corrigir; senao, a pedida.
		com_erro = [aba['slug'] for aba in abas if aba['erros']]
		pedida = (self.request.GET.get('aba') or self.request.POST.get('aba') or '').strip()
		if com_erro:
			context['aba_ativa'] = com_erro[0]
		else:
			context['aba_ativa'] = pedida if pedida in templates_tela.ABAS_VALIDAS else templates_tela.ABAS_VALIDAS[0]
		return context

	def get_success_url(self):
		aba = (self.request.POST.get('aba') or '').strip()
		url = super().get_success_url()
		return f'{url}?aba={aba}' if aba in templates_tela.ABAS_VALIDAS else url

	def form_valid(self, form):
		dados = form.cleaned_data
		valores = {
			TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO: {
				'content_variables': dados['opt_in_variables'],
				'texto_evolution': dados['opt_in_texto_evolution'],
				'meta_nome': dados['opt_in_meta_nome'],
				'meta_idioma': dados['opt_in_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.CONTINUAR: {
				'content_variables': dados['continuar_variables'],
				'texto_evolution': dados['continuar_texto_evolution'],
				'meta_nome': dados['continuar_meta_nome'],
				'meta_idioma': dados['continuar_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.GABINETE_PESSOA: {
				'content_variables': dados['gab_pessoa_variables'],
				'texto_evolution': dados['gab_pessoa_texto'],
				'meta_nome': dados['gab_pessoa_meta_nome'],
				'meta_idioma': dados['gab_pessoa_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.GABINETE_PASTOR: {
				'content_variables': dados['gab_pastor_variables'],
				'texto_evolution': dados['gab_pastor_texto'],
				'meta_nome': dados['gab_pastor_meta_nome'],
				'meta_idioma': dados['gab_pastor_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.GABINETE_LEMBRETE: {
				'content_variables': dados['gab_lembrete_variables'],
				'texto_evolution': dados['gab_lembrete_texto'],
				'meta_nome': dados['gab_lembrete_meta_nome'],
				'meta_idioma': dados['gab_lembrete_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.RESPONSAVEL_ATRIBUIDO: {
				'content_variables': dados['resp_variables'],
				'texto_evolution': dados['resp_texto'],
				'meta_nome': dados['resp_meta_nome'],
				'meta_idioma': dados['resp_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO: {
				'content_variables': dados['quest_variables'],
				'texto_evolution': dados['quest_texto'],
				'meta_nome': dados['quest_meta_nome'],
				'meta_idioma': dados['quest_meta_idioma'],
			},
			TemplateWhatsapp.Tipo.ALERTA_SISTEMA: {
				'content_variables': dados['alerta_variables'],
				'texto_evolution': dados['alerta_texto'],
				'meta_nome': dados['alerta_meta_nome'],
				'meta_idioma': dados['alerta_meta_idioma'],
			},
		}
		for tipo, defaults in valores.items():
			TemplateWhatsapp.objects.update_or_create(
				tipo=tipo,
				defaults={
					**defaults,
					'atualizado_por': self.request.user,
				},
			)
		messages.success(self.request, 'Templates do WhatsApp atualizados com sucesso.')
		return super().form_valid(form)

	def form_invalid(self, form):
		messages.error(self.request, 'Nao foi possivel salvar. Verifique os campos destacados.')
		return super().form_invalid(form)


class ConfiguracaoTemplatesStatusView(LoginRequiredMixin, SuperAdminPermissaoMixin, View):
	"""Status de cada template na Meta + previa do texto, pedido pela tela depois de abrir."""

	def get(self, request, *args, **kwargs):
		return JsonResponse(templates_tela.status_cartoes())
