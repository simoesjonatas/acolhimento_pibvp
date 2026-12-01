import csv
import io
import json
from datetime import time, timedelta
from unittest.mock import patch

from openpyxl import load_workbook

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.http import QueryDict
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from apps.acolhimento import atendimento_bot
from apps.acolhimento.aguardando_resposta import DIAS_PESSOA_NOVA, ORIGEM_DISPARO_MASSA, tempo_espera
from apps.acolhimento import (
	evolution_service,
	fila_auto,
	mensagem_variacao,
	whatsapp_gateway,
	whatsapp_saude,
)
from apps.acolhimento.fila_processor import processar_fila_mensagens
from apps.acolhimento.whatsapp_rules import travas_api_oficial_ativas
from apps.acolhimento.forms import AutoCadastroPrimeiroContatoForm, PerguntaForm, PrimeiroContatoForm, RelatorioPessoasForm, ResponderQuestionarioForm
from apps.acolhimento.models import (
	ConfiguracaoAtendimentoBot,
	ConfiguracaoProcessamentoFila,
	ConviteQuestionario,
	OpcaoComoConheceu,
	InteracaoAcolhimento,
	MensagemContato,
	OpcaoAtendimentoBot,
	OpcaoPergunta,
	PerguntaQuestionario,
	PrimeiroContato,
	Questionario,
	RegistroGabinete,
	RespostaPergunta,
	TemplateWhatsapp,
)
from apps.acolhimento.views import (
	PERMISSAO_CONVERSAR_PESSOAS,
	ConfiguracaoTemplatesView,
	DisparoMensagemMassaView,
	ExcluirConviteQuestionarioView,
	MensagemFilaListView,
	PrimeiroContatoMensagensView,
	ProcessamentoFilaControleView,
	QuestionarioListView,
	QuestionarioRespostasExportView,
	QuestionarioRespostasListView,
	RelatorioPessoasView,
)
from apps.core.views import UsuarioListView


SIMPLE_STATIC_STORAGES = {
	'default': {
		'BACKEND': 'django.core.files.storage.FileSystemStorage',
	},
	'staticfiles': {
		'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
	},
}


def _dados_form(telefone, nome='Fulano', sobrenome='Silva'):
	return {
		'nome': nome,
		'sobrenome': sobrenome,
		'telefone_whatsapp': telefone,
		'primeira_vez': 'True',
		'como_conheceu': PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
		'o_que_busca': PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
	}


class TelefoneWhatsappUnicoTests(TestCase):
	def setUp(self):
		self.pessoa = PrimeiroContato.objects.create(
			nome='Maria',
			telefone_whatsapp='31999999999',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)

	def test_bloqueia_numero_identico(self):
		form = PrimeiroContatoForm(data=_dados_form('31999999999'))
		self.assertFalse(form.is_valid())
		self.assertIn('telefone_whatsapp', form.errors)

	def test_bloqueia_numero_com_mascara_diferente(self):
		form = PrimeiroContatoForm(data=_dados_form('(31) 99999-9999'))
		self.assertFalse(form.is_valid())
		self.assertIn('telefone_whatsapp', form.errors)

	def test_bloqueia_numero_com_ddi_55(self):
		form = PrimeiroContatoForm(data=_dados_form('5531999999999'))
		self.assertFalse(form.is_valid())
		self.assertIn('telefone_whatsapp', form.errors)

	def test_bloqueia_numero_sem_nono_digito(self):
		form = PrimeiroContatoForm(data=_dados_form('3199999999'))
		self.assertFalse(form.is_valid())
		self.assertIn('telefone_whatsapp', form.errors)

	def test_permite_numero_diferente(self):
		form = PrimeiroContatoForm(data=_dados_form('31988888888'))
		self.assertTrue(form.is_valid(), form.errors)

	def test_permite_editar_a_propria_pessoa(self):
		form = PrimeiroContatoForm(data=_dados_form('31999999999', nome='Maria Atualizada'), instance=self.pessoa)
		self.assertTrue(form.is_valid(), form.errors)

	def test_team_form_revela_nome_do_duplicado(self):
		form = PrimeiroContatoForm(data=_dados_form('31999999999'))
		self.assertFalse(form.is_valid())
		self.assertIn('Maria', form.errors['telefone_whatsapp'][0])

	def test_auto_cadastro_nao_revela_nome_do_duplicado(self):
		form = AutoCadastroPrimeiroContatoForm(data=_dados_form('31999999999', sobrenome='Silva'))
		self.assertFalse(form.is_valid())
		self.assertNotIn('Maria', form.errors['telefone_whatsapp'][0])

	def test_auto_cadastro_sem_como_conheceu_e_o_que_busca(self):
		dados = _dados_form('31988888888', sobrenome='Silva')
		dados.pop('como_conheceu')
		dados.pop('o_que_busca')
		form = AutoCadastroPrimeiroContatoForm(data=dados)
		self.assertTrue(form.is_valid(), form.errors)
		pessoa = form.save()
		self.assertEqual(pessoa.como_conheceu, '')
		self.assertEqual(pessoa.o_que_busca, '')


class AutoCadastroSobrenomeTests(TestCase):
	def test_sobrenome_obrigatorio(self):
		for form_class in (AutoCadastroPrimeiroContatoForm, PrimeiroContatoForm):
			form = form_class(data=_dados_form('31988888888', sobrenome=''))
			self.assertFalse(form.is_valid())
			self.assertIn('sobrenome', form.errors)

	def test_cadastro_interno_salva_nome_completo(self):
		form = PrimeiroContatoForm(data=_dados_form('31988888888', nome='Joao', sobrenome='Silva'))
		self.assertTrue(form.is_valid(), form.errors)
		pessoa = form.save()
		self.assertEqual(pessoa.nome, 'Joao Silva')
		self.assertNotIn('o_que_busca', form.fields)
		self.assertEqual(pessoa.o_que_busca, '')

	def test_edicao_interna_nao_pede_sobrenome(self):
		pessoa = PrimeiroContato.objects.create(
			nome='Joao Silva', telefone_whatsapp='31977777777', como_conheceu='instagram',
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)
		form = PrimeiroContatoForm(data=_dados_form('31977777777', nome='Joao Silva', sobrenome=''), instance=pessoa)
		self.assertNotIn('sobrenome', form.fields)
		self.assertIn('o_que_busca', form.fields)
		self.assertTrue(form.is_valid(), form.errors)
		self.assertEqual(form.save().nome, 'Joao Silva')

	def test_salva_nome_completo(self):
		form = AutoCadastroPrimeiroContatoForm(data=_dados_form('31988888888', nome=' Joao ', sobrenome=' Silva '))
		self.assertTrue(form.is_valid(), form.errors)
		self.assertEqual(form.save().nome, 'Joao Silva')

	def test_sobrenome_vem_logo_apos_o_nome(self):
		campos = list(AutoCadastroPrimeiroContatoForm().fields)
		self.assertEqual(campos[:2], ['nome', 'sobrenome'])


class OpcaoComoConheceuTests(TestCase):
	def setUp(self):
		self.admin = get_user_model().objects.create_superuser(username='admin', password='x')
		self.instagram = OpcaoComoConheceu.objects.get(valor='instagram')

	def _valores(self, form):
		return [valor for valor, _ in form.fields['como_conheceu'].choices if valor]

	def test_opcao_inativa_some_dos_formularios(self):
		self.instagram.ativa = False
		self.instagram.save()
		self.assertNotIn('instagram', self._valores(AutoCadastroPrimeiroContatoForm()))
		self.assertNotIn('instagram', self._valores(PrimeiroContatoForm()))
		form = AutoCadastroPrimeiroContatoForm(data=_dados_form('31988888888', sobrenome='Silva'))
		self.assertFalse(form.is_valid())
		self.assertIn('como_conheceu', form.errors)

	def test_opcao_nova_aparece_e_e_salva(self):
		opcao = OpcaoComoConheceu.objects.create(rotulo='Radio da cidade', ordem=9)
		self.assertEqual(opcao.valor, 'radio_da_cidade')
		dados = _dados_form('31988888888', sobrenome='Silva')
		dados['como_conheceu'] = opcao.valor
		form = AutoCadastroPrimeiroContatoForm(data=dados)
		self.assertTrue(form.is_valid(), form.errors)
		pessoa = form.save()
		self.assertEqual(pessoa.get_como_conheceu_display(), 'Radio da cidade')

	def test_renomear_mantem_valor_e_atualiza_rotulo_dos_cadastros(self):
		pessoa = PrimeiroContato.objects.create(
			nome='Maria', telefone_whatsapp='31999999999', como_conheceu='instagram',
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)
		self.instagram.rotulo = 'Redes sociais'
		self.instagram.save()
		self.assertEqual(self.instagram.valor, 'instagram')
		self.assertEqual(pessoa.get_como_conheceu_display(), 'Redes sociais')

	def test_edicao_interna_mantem_opcao_inativa_ja_escolhida(self):
		pessoa = PrimeiroContato.objects.create(
			nome='Maria', telefone_whatsapp='31999999999', como_conheceu='instagram',
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)
		self.instagram.ativa = False
		self.instagram.save()
		self.assertIn('instagram', self._valores(PrimeiroContatoForm(instance=pessoa)))

	def test_sem_opcoes_ativas_campo_some_do_auto_cadastro(self):
		OpcaoComoConheceu.objects.update(ativa=False)
		self.assertNotIn('como_conheceu', AutoCadastroPrimeiroContatoForm().fields)

	def test_crud_exige_superusuario(self):
		equipe = get_user_model().objects.create_user(username='equipe', password='x', is_staff=True)
		self.client.force_login(equipe)
		self.assertEqual(self.client.get(reverse('configuracao-como-conheceu')).status_code, 403)

	def test_lista_cria_e_alterna(self):
		self.client.force_login(self.admin)
		self.assertContains(self.client.get(reverse('configuracao-como-conheceu')), 'Instagram')
		self.client.post(reverse('como-conheceu-opcao-nova'), {'rotulo': 'Panfleto', 'ativa': 'on'})
		nova = OpcaoComoConheceu.objects.get(rotulo='Panfleto')
		self.assertTrue(nova.ativa)
		self.client.post(reverse('como-conheceu-opcao-ativar', args=[nova.pk]))
		nova.refresh_from_db()
		self.assertFalse(nova.ativa)

	def test_nao_exclui_opcao_em_uso(self):
		PrimeiroContato.objects.create(
			nome='Maria', telefone_whatsapp='31999999999', como_conheceu='instagram',
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)
		self.client.force_login(self.admin)
		self.client.post(reverse('como-conheceu-opcao-excluir', args=[self.instagram.pk]))
		self.assertTrue(OpcaoComoConheceu.objects.filter(pk=self.instagram.pk).exists())
		evento = OpcaoComoConheceu.objects.get(valor='evento')
		self.client.post(reverse('como-conheceu-opcao-excluir', args=[evento.pk]))
		self.assertFalse(OpcaoComoConheceu.objects.filter(pk=evento.pk).exists())


class StatusEvolutivoTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username='equipe', password='x', is_staff=True)
		self.pessoa = PrimeiroContato.objects.create(
			nome='Joao',
			telefone_whatsapp='31977777777',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO,
		)
		self.client.force_login(self.user)

	def test_participante_vem_antes_de_membro(self):
		valores = list(PrimeiroContato.StatusAcolhimento.values)
		self.assertIn('participante', valores)
		self.assertLess(valores.index('participante'), valores.index('membro'))

	def test_aprovado_fica_entre_em_gabinete_e_membro(self):
		# Ingressante -> Em gabinete -> Aprovado -> Membro.
		valores = list(PrimeiroContato.StatusAcolhimento.values)
		self.assertEqual(valores.index('em_gabinete'), valores.index('participante') + 1)
		self.assertEqual(valores.index('aprovado'), valores.index('em_gabinete') + 1)
		self.assertEqual(valores.index('membro'), valores.index('aprovado') + 1)

	def test_robo_e_participante_so_mudaram_o_nome_na_tela(self):
		# O valor gravado no banco continua o mesmo: so o rotulo mudou.
		rotulos = dict(PrimeiroContato.StatusAcolhimento.choices)
		self.assertEqual(rotulos['robo'], 'Visitante')
		self.assertEqual(rotulos['participante'], 'Ingressante')
		self.assertEqual(rotulos['aprovado'], 'Aprovado')

	def test_troca_para_aprovado_registra_timeline(self):
		self.pessoa.status = PrimeiroContato.StatusAcolhimento.PARTICIPANTE
		self.pessoa.save(update_fields=['status'])

		self.client.post(reverse('pessoas-status', args=[self.pessoa.pk]), {'status': 'aprovado'})

		self.pessoa.refresh_from_db()
		self.assertEqual(self.pessoa.status, PrimeiroContato.StatusAcolhimento.APROVADO)
		self.assertTrue(
			self.pessoa.interacoes.filter(
				descricao='Status alterado de "Ingressante" para "Aprovado".'
			).exists()
		)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_dashboard_mostra_os_novos_nomes_e_o_card_de_aprovados(self):
		self.pessoa.status = PrimeiroContato.StatusAcolhimento.APROVADO
		self.pessoa.save(update_fields=['status'])

		resp = self.client.get(reverse('dashboard'))

		self.assertEqual(resp.context['total_aprovado'], 1)
		self.assertContains(resp, f'{reverse("pessoas-lista")}?status=aprovado')
		for rotulo in ('Visitantes', 'Ingressantes', 'Aprovados'):
			self.assertContains(resp, f'<span class="kpi-label">{rotulo}</span>')
		self.assertNotContains(resp, '<span class="kpi-label">Robo</span>')

	def test_troca_status_valida_e_registra_timeline(self):
		url = reverse('pessoas-status', args=[self.pessoa.pk])
		resp = self.client.post(url, {'status': 'participante'})
		# fetch_redirect_response=False evita renderizar o alvo (incompat Django 4.2 + Python 3.14).
		self.assertRedirects(
			resp,
			reverse('pessoas-detalhe', args=[self.pessoa.pk]),
			fetch_redirect_response=False,
		)
		self.pessoa.refresh_from_db()
		self.assertEqual(self.pessoa.status, PrimeiroContato.StatusAcolhimento.PARTICIPANTE)
		self.assertTrue(
			self.pessoa.interacoes.filter(tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO).exists()
		)

	def test_troca_status_invalida_nao_altera(self):
		url = reverse('pessoas-status', args=[self.pessoa.pk])
		self.client.post(url, {'status': 'inexistente'})
		self.pessoa.refresh_from_db()
		self.assertEqual(self.pessoa.status, PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_timeline_renderiza_hora_e_filtra_eventos(self):
		InteracaoAcolhimento.objects.create(
			pessoa=self.pessoa,
			tipo=InteracaoAcolhimento.TipoInteracao.VISITA_AGENDADA,
			descricao='Cafe agendado',
			data_interacao='2026-07-24',
			hora_interacao=time(15, 45),
		)
		InteracaoAcolhimento.objects.create(
			pessoa=self.pessoa,
			tipo=InteracaoAcolhimento.TipoInteracao.TENTATIVA_CONTATO,
			descricao='Mensagem inicial',
			data_interacao='2026-07-23',
			hora_interacao=time(9, 10),
		)

		resp = self.client.get(
			reverse('pessoas-detalhe', args=[self.pessoa.pk]),
			{
				'timeline_q': 'Cafe',
				'timeline_tipo': InteracaoAcolhimento.TipoInteracao.VISITA_AGENDADA,
			},
		)

		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, '15:45')
		self.assertContains(resp, 'Cafe agendado')
		self.assertNotContains(resp, 'Mensagem inicial')

	def test_novo_evento_timeline_salva_data_e_hora(self):
		resp = self.client.post(
			reverse('pessoas-detalhe', args=[self.pessoa.pk]),
			{
				'tipo': InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
				'data_interacao': '2026-07-24',
				'hora_interacao': '16:20',
				'descricao': 'Conversa registrada com horario.',
			},
		)

		self.assertEqual(resp.status_code, 302)
		interacao = self.pessoa.interacoes.get(descricao='Conversa registrada com horario.')
		self.assertEqual(interacao.hora_interacao, time(16, 20))


class BloqueioWhatsappOptInTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username='equipe', password='x', is_staff=True)
		self.pessoa = PrimeiroContato.objects.create(
			nome='Visitante',
			telefone_whatsapp='31955554444',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.ROBO,
			iniciou_interacao=False,
		)
		self.client.force_login(self.user)

	def test_bloqueia_mensagem_whatsapp_manual_sem_resposta_ao_template(self):
		url = reverse('pessoas-enfileirar-mensagem', args=[self.pessoa.pk])
		resp = self.client.post(
			url,
			{
				'canal': MensagemContato.CanalChoices.WHATSAPP,
				'conteudo': 'Oi, tudo bem?',
			},
		)

		self.assertEqual(resp.status_code, 302)
		self.assertFalse(
			MensagemContato.objects.filter(
				pessoa=self.pessoa,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
			).exists()
		)

	def test_envio_manual_nao_cria_email(self):
		# E-mail desativado no envio manual: canal=email nao gera mensagem de e-mail.
		url = reverse('pessoas-enfileirar-mensagem', args=[self.pessoa.pk])
		resp = self.client.post(
			url,
			{
				'canal': MensagemContato.CanalChoices.EMAIL,
				'conteudo': 'Oi por email.',
			},
		)

		self.assertEqual(resp.status_code, 302)
		self.assertFalse(
			MensagemContato.objects.filter(
				pessoa=self.pessoa,
				canal=MensagemContato.CanalChoices.EMAIL,
			).exists()
		)

	def test_envio_manual_fixa_whatsapp(self):
		# Mesmo enviando canal=email, o form ignora e usa WhatsApp (canal fixo).
		self.pessoa.iniciou_interacao = True
		self.pessoa.save(update_fields=['iniciou_interacao'])
		# Entrada recente -> janela de 24h aberta (senao o envio livre e bloqueado).
		MensagemContato.objects.create(
			pessoa=self.pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='Oi',
		)
		url = reverse('pessoas-enfileirar-mensagem', args=[self.pessoa.pk])
		resp = self.client.post(
			url,
			{
				'canal': MensagemContato.CanalChoices.EMAIL,
				'conteudo': 'Mensagem manual.',
			},
		)

		self.assertEqual(resp.status_code, 302)
		self.assertFalse(
			MensagemContato.objects.filter(pessoa=self.pessoa, canal=MensagemContato.CanalChoices.EMAIL).exists()
		)
		self.assertTrue(
			MensagemContato.objects.filter(
				pessoa=self.pessoa,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
			).exists()
		)

	def test_processador_cancela_whatsapp_sem_resposta_ao_template(self):
		mensagem = MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Mensagem normal antes do aceite.',
		)

		resultado = processar_fila_mensagens(limit=5)
		mensagem.refresh_from_db()

		self.assertEqual(resultado['total_processado'], 1)
		self.assertEqual(resultado['falha'], 1)
		self.assertEqual(mensagem.status_fila, MensagemContato.StatusFilaChoices.CANCELADA)
		self.assertIn('ainda nao respondeu', mensagem.erro_ultimo_envio)
		self.assertEqual(mensagem.metadata_envio['bloqueio_envio']['motivo'], 'whatsapp_sem_interacao_previa')

	def test_processador_permite_template_primeiro_contato_sem_resposta(self):
		mensagem = MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Template opt-in enfileirado',
			metadata_envio={'tipo_template': 'primeiro_contato_opt_in'},
		)

		resultado = processar_fila_mensagens(limit=5, dry_run=True)
		mensagem.refresh_from_db()

		self.assertEqual(resultado['total_processado'], 1)
		self.assertEqual(resultado['falha'], 0)
		self.assertEqual(mensagem.status_fila, MensagemContato.StatusFilaChoices.PENDENTE)

	def test_webhook_resposta_libera_envio_whatsapp_para_pessoa_existente(self):
		resp = self.client.post(
			reverse('mensagens-webhook-twilio-inbound'),
			{
				'From': 'whatsapp:+5531955554444',
				'MessageSid': 'SM123',
				'Body': 'Pode me mandar mensagem.',
			},
		)

		self.assertEqual(resp.status_code, 200)
		self.pessoa.refresh_from_db()
		self.assertTrue(self.pessoa.iniciou_interacao)
		self.assertEqual(self.pessoa.status, PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO)
		self.assertTrue(
			self.pessoa.interacoes.filter(
				tipo=InteracaoAcolhimento.TipoInteracao.RESPOSTA_RECEBIDA,
				descricao__icontains='liberou',
			).exists()
		)


class BoasVindasEvolutionTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user('equipe_evolution', password='x', is_staff=True)
		self.client.force_login(self.user)
		self.pessoa = PrimeiroContato.objects.create(
			nome='Visitante',
			telefone_whatsapp='31955554444',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO,
		)

	@override_settings(WHATSAPP_PROVIDER='evolution', TWILIO_TEMPLATE_OPT_IN_SID='', EVOLUTION_TEXTO_OPTIN='')
	def test_dashboard_enfileira_boas_vindas_evolution_sem_sid(self):
		TemplateWhatsapp.objects.create(
			tipo=TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO,
			texto_evolution='Bem-vindo, {nome}!',
		)

		resp = self.client.post(reverse('dashboard'), {'action': 'disparar_template_opt_in'})
		self.assertEqual(resp.status_code, 302)

		mensagem = MensagemContato.objects.get(pessoa=self.pessoa)
		self.assertEqual(mensagem.conteudo, 'Bem-vindo, Visitante!')
		self.assertEqual(mensagem.metadata_envio['tipo_template'], 'primeiro_contato_opt_in')
		self.assertEqual(mensagem.metadata_envio['evolution_texto'], 'Bem-vindo, Visitante!')
		self.assertNotIn('twilio_template', mensagem.metadata_envio)

		self.pessoa.refresh_from_db()
		self.assertEqual(self.pessoa.status, PrimeiroContato.StatusAcolhimento.ROBO)

	@override_settings(WHATSAPP_PROVIDER='evolution', TWILIO_TEMPLATE_OPT_IN_SID='', EVOLUTION_TEXTO_OPTIN='')
	def test_dashboard_exige_texto_evolution(self):
		resp = self.client.post(reverse('dashboard'), {'action': 'disparar_template_opt_in'})
		self.assertEqual(resp.status_code, 302)
		self.assertFalse(MensagemContato.objects.filter(pessoa=self.pessoa).exists())


class PermissaoConversasPessoasTests(TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		self.user = get_user_model().objects.create_user(username='mensagens', password='x', is_staff=False)
		self.pessoa = PrimeiroContato.objects.create(
			responsavel_atual=self.user,
			nome='Visitante',
			telefone_whatsapp='31966666666',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INDICACAO,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.FAZER_AMIZADES,
		)

	def test_usuario_com_permissao_acessa_conversa_individual(self):
		permission = Permission.objects.get(codename='pode_conversar_pessoas')
		self.user.user_permissions.add(permission)
		request = self.factory.get(reverse('pessoas-mensagens', args=[self.pessoa.pk]))
		request.user = self.user

		resp = PrimeiroContatoMensagensView.as_view()(request, pk=self.pessoa.pk)

		self.assertEqual(resp.status_code, 200)
		self.assertTrue(self.user.has_perm(PERMISSAO_CONVERSAR_PESSOAS))

	def test_usuario_com_permissao_nao_acessa_telas_administrativas_de_mensagem(self):
		permission = Permission.objects.get(codename='pode_conversar_pessoas')
		self.user.user_permissions.add(permission)
		views_bloqueadas = [
			(reverse('mensagens-fila'), MensagemFilaListView.as_view()),
			(reverse('mensagens-processamento'), ProcessamentoFilaControleView.as_view()),
			(reverse('mensagens-disparo-massa'), DisparoMensagemMassaView.as_view()),
			(reverse('usuarios-lista'), UsuarioListView.as_view()),
		]

		for url, view in views_bloqueadas:
			with self.subTest(url=url):
				request = self.factory.get(url)
				request.user = self.user
				with self.assertRaises(PermissionDenied):
					view(request)

	def test_staff_nao_acessa_telas_da_engrenagem(self):
		staff = get_user_model().objects.create_user(username='staff', password='x', is_staff=True)
		request = self.factory.get(reverse('mensagens-processamento'))
		request.user = staff

		with self.assertRaises(PermissionDenied):
			ProcessamentoFilaControleView.as_view()(request)

		request = self.factory.get(reverse('usuarios-lista'))
		request.user = staff

		with self.assertRaises(PermissionDenied):
			UsuarioListView.as_view()(request)

	def test_usuario_sem_permissao_nao_acessa_conversa_individual(self):
		request = self.factory.get(reverse('pessoas-mensagens', args=[self.pessoa.pk]))
		request.user = self.user

		with self.assertRaises(PermissionDenied):
			PrimeiroContatoMensagensView.as_view()(request, pk=self.pessoa.pk)


class RelatorioPessoasTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username='equipe', password='x', is_staff=True)
		for nome, telefone, status in [
			('Ana', '31999990001', PrimeiroContato.StatusAcolhimento.PARTICIPANTE),
			('Bruno', '31999990002', PrimeiroContato.StatusAcolhimento.MEMBRO),
			('Carla', '31999990003', PrimeiroContato.StatusAcolhimento.PARTICIPANTE),
		]:
			PrimeiroContato.objects.create(
				nome=nome,
				telefone_whatsapp=telefone,
				primeira_vez=True,
				como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
				o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
				status=status,
			)
		self.url = reverse('pessoas-relatorios')
		self.client.force_login(self.user)

	def _params(self, **extra):
		dados = {'acao': 'gerar', 'formato': 'csv', 'colunas': ['nome', 'status']}
		dados.update(extra)
		return dados

	def test_login_obrigatorio(self):
		self.client.logout()
		resp = self.client.get(self.url)
		self.assertEqual(resp.status_code, 302)
		self.assertIn('/login/', resp['Location'])

	def test_gera_csv_com_colunas_escolhidas(self):
		resp = self.client.get(self.url, self._params(formato='csv'))
		self.assertEqual(resp.status_code, 200)
		self.assertEqual(resp['Content-Type'], 'text/csv; charset=utf-8')
		self.assertIn('attachment; filename="relatorio_pessoas_', resp['Content-Disposition'])
		conteudo = resp.content.decode('utf-8')
		self.assertIn('Nome', conteudo)
		self.assertIn('Status', conteudo)
		self.assertNotIn('WhatsApp', conteudo)

	def test_gera_xlsx(self):
		resp = self.client.get(self.url, self._params(formato='xlsx'))
		self.assertEqual(resp.status_code, 200)
		self.assertEqual(
			resp['Content-Type'],
			'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
		)

	def test_gera_pdf(self):
		resp = self.client.get(self.url, self._params(formato='pdf'))
		self.assertEqual(resp.status_code, 200)
		self.assertEqual(resp['Content-Type'], 'application/pdf')
		self.assertTrue(resp.content.startswith(b'%PDF'))

	def test_filtro_status_reduz_registros(self):
		resp = self.client.get(self.url, self._params(formato='csv', status='participante'))
		linhas = [linha for linha in resp.content.decode('utf-8').splitlines() if linha.strip()]
		self.assertEqual(len(linhas), 3)  # cabecalho + 2 participantes

	def test_form_sem_colunas_invalido(self):
		form = RelatorioPessoasForm(data={'formato': 'csv'})
		self.assertFalse(form.is_valid())
		self.assertIn('colunas', form.errors)
		self.assertIn('ao menos uma coluna', form.errors['colunas'][0])

	def test_colunas_seguem_ordem_canonica(self):
		form = RelatorioPessoasForm(data={'formato': 'csv', 'colunas': ['status', 'nome']})
		self.assertTrue(form.is_valid(), form.errors)
		self.assertEqual(form.cleaned_data['colunas'], ['nome', 'status'])

	def test_filtro_por_responsavel(self):
		from apps.acolhimento.reports import filtrar_pessoas

		voluntario = get_user_model().objects.create_user(username='voluntario', password='x')
		ana = PrimeiroContato.objects.get(nome='Ana')
		ana.responsavel_atual = voluntario
		ana.save(update_fields=['responsavel_atual'])

		com_resp = filtrar_pessoas({'responsavel': str(voluntario.id)})
		self.assertEqual(list(com_resp.values_list('nome', flat=True)), ['Ana'])

		sem_resp = filtrar_pessoas({'responsavel': 'sem'})
		self.assertEqual(sorted(sem_resp.values_list('nome', flat=True)), ['Bruno', 'Carla'])

	def test_resumo_por_status(self):
		from apps.acolhimento.reports import resumo_pessoas

		resumo = resumo_pessoas(PrimeiroContato.objects.all())
		self.assertEqual(resumo['total'], 3)
		por_status = {item['rotulo']: item['total'] for item in resumo['por_status']}
		self.assertEqual(por_status.get('Ingressante'), 2)
		self.assertEqual(por_status.get('Membro'), 1)

	def test_usuario_comum_nao_emite_relatorio(self):
		comum = get_user_model().objects.create_user(username='comum', password='x')
		request = RequestFactory().get(self.url)
		request.user = comum
		with self.assertRaises(PermissionDenied):
			RelatorioPessoasView.as_view()(request)

	def test_admin_emite_relatorio(self):
		# o usuario do setUp e is_staff -> deve conseguir gerar
		resp = self.client.get(self.url, self._params(formato='csv'))
		self.assertEqual(resp.status_code, 200)


class QuestionarioTests(TestCase):
	def setUp(self):
		self.admin = get_user_model().objects.create_user(
			'admin', password='x', is_staff=True, is_superuser=True,
		)
		self.staff_admin = get_user_model().objects.create_user('staff_admin', password='x', is_staff=True)
		self.comum = get_user_model().objects.create_user('comum', password='x')
		self.pessoa = PrimeiroContato.objects.create(
			nome='Ana',
			telefone_whatsapp='31999990001',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
		)
		self.questionario = Questionario.objects.create(titulo='Q1', ativo=True)
		self.p_texto = PerguntaQuestionario.objects.create(
			questionario=self.questionario, texto='Seu nome?', tipo='texto_curto', obrigatoria=True, ordem=0,
		)
		self.p_escolha = PerguntaQuestionario.objects.create(
			questionario=self.questionario, texto='Sexo?', tipo='escolha_unica', obrigatoria=True, ordem=1,
		)
		self.op_m = OpcaoPergunta.objects.create(pergunta=self.p_escolha, texto='Masculino', ordem=0)
		self.op_f = OpcaoPergunta.objects.create(pergunta=self.p_escolha, texto='Feminino', ordem=1)

	def test_gerar_convite_cria_token_pendente(self):
		self.client.force_login(self.admin)
		resp = self.client.post(
			reverse('pessoas-gerar-convite', args=[self.pessoa.pk]),
			{'questionario': self.questionario.pk},
		)
		self.assertEqual(resp.status_code, 302)
		convite = ConviteQuestionario.objects.get(pessoa=self.pessoa)
		self.assertEqual(convite.status, ConviteQuestionario.StatusConvite.PENDENTE)
		self.assertIsNotNone(convite.token)
		self.assertTrue(
			self.pessoa.interacoes.filter(
				tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
				descricao__icontains='gerado para preenchimento',
			).exists()
		)

	def test_responder_publico_sem_login_salva(self):
		convite = ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=self.pessoa)
		data = {
			'respondente_nome': 'Ana',
			f'pergunta_{self.p_texto.id}': 'Ana Maria',
			f'pergunta_{self.p_escolha.id}': str(self.op_f.id),
		}
		# cliente anonimo (sem login) posta no link publico
		resp = self.client.post(reverse('responder-questionario', args=[convite.token]), data)
		self.assertRedirects(resp, reverse('responder-questionario-sucesso'), fetch_redirect_response=False)
		convite.refresh_from_db()
		self.assertTrue(convite.respondido)
		self.assertEqual(convite.respondente_nome, 'Ana')
		self.assertEqual(convite.respostas.count(), 2)
		self.assertEqual(convite.respostas.get(pergunta=self.p_escolha).opcao_id, self.op_f.id)
		self.assertTrue(
			self.pessoa.interacoes.filter(
				tipo=InteracaoAcolhimento.TipoInteracao.RESPOSTA_RECEBIDA,
				descricao__icontains='respondido por Ana',
			).exists()
		)

	def test_responder_obrigatoria_faltando_invalida(self):
		form = ResponderQuestionarioForm(
			data={'respondente_nome': 'X', f'pergunta_{self.p_escolha.id}': str(self.op_f.id)},
			questionario=self.questionario,
		)
		self.assertFalse(form.is_valid())
		self.assertIn(f'pergunta_{self.p_texto.id}', form.errors)

	def test_pergunta_form_parseia_opcoes(self):
		form = PerguntaForm(data={
			'texto': 'Cor favorita?',
			'tipo': 'escolha_unica',
			'opcoes_texto': 'Azul\nVerde\n\nVermelho',
		})
		self.assertTrue(form.is_valid(), form.errors)
		pergunta = form.save(commit=False)
		pergunta.questionario = self.questionario
		pergunta.save()
		form.salvar_opcoes(pergunta)
		self.assertEqual(list(pergunta.opcoes.values_list('texto', flat=True)), ['Azul', 'Verde', 'Vermelho'])

	def test_pergunta_escolha_sem_opcoes_invalida(self):
		form = PerguntaForm(data={'texto': 'X?', 'tipo': 'escolha_unica', 'opcoes_texto': ''})
		self.assertFalse(form.is_valid())
		self.assertIn('opcoes_texto', form.errors)

	def test_construtor_e_admin_only(self):
		request = RequestFactory().get(reverse('questionarios-lista'))
		request.user = self.comum
		with self.assertRaises(PermissionDenied):
			QuestionarioListView.as_view()(request)

		request = RequestFactory().get(reverse('questionarios-lista'))
		request.user = self.staff_admin
		with self.assertRaises(PermissionDenied):
			QuestionarioListView.as_view()(request)

		request = RequestFactory().get(reverse('questionarios-lista'))
		request.user = self.admin
		resp = QuestionarioListView.as_view()(request)
		self.assertEqual(resp.status_code, 200)

	def _convite_respondido(self):
		convite = ConviteQuestionario.objects.create(
			questionario=self.questionario,
			pessoa=self.pessoa,
			status=ConviteQuestionario.StatusConvite.RESPONDIDO,
			respondente_nome='Ana Maria',
			respondido_em=timezone.now(),
		)
		RespostaPergunta.objects.create(
			convite=convite,
			pergunta=self.p_texto,
			valor_texto='Ana respondeu aqui',
		)
		RespostaPergunta.objects.create(
			convite=convite,
			pergunta=self.p_escolha,
			opcao=self.op_f,
		)
		return convite

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_central_respostas_mostra_respondidos_e_pendentes(self):
		self._convite_respondido()
		pessoa_pendente = PrimeiroContato.objects.create(
			nome='Bruno Pendente',
			telefone_whatsapp='31999990002',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
		)
		ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=pessoa_pendente)

		self.client.force_login(self.staff_admin)
		resp = self.client.get(reverse('questionarios-respostas'))

		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Respostas dos questionarios')
		self.assertContains(resp, 'Ana Maria')
		self.assertContains(resp, 'Feminino')
		self.assertContains(resp, 'Bruno Pendente')
		self.assertContains(resp, 'Aguardando resposta')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_central_respostas_filtra_pendentes(self):
		self._convite_respondido()
		pessoa_pendente = PrimeiroContato.objects.create(
			nome='Carla Pendente',
			telefone_whatsapp='31999990003',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
		)
		ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=pessoa_pendente)

		self.client.force_login(self.staff_admin)
		resp = self.client.get(
			reverse('questionarios-respostas'),
			{'status': ConviteQuestionario.StatusConvite.PENDENTE},
		)

		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Carla Pendente')
		self.assertNotContains(resp, 'Ana Maria')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_central_respostas_busca_no_conteudo_da_resposta(self):
		self._convite_respondido()
		self.client.force_login(self.staff_admin)

		resp = self.client.get(reverse('questionarios-respostas'), {'q': 'Ana respondeu'})

		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Ana Maria')
		self.assertContains(resp, 'Ana respondeu aqui')

	def test_central_respostas_exige_permissao_de_conversa(self):
		request = RequestFactory().get(reverse('questionarios-respostas'))
		request.user = self.comum
		with self.assertRaises(PermissionDenied):
			QuestionarioRespostasListView.as_view()(request)

	def _convite_pendente(self):
		pessoa = PrimeiroContato.objects.create(
			nome='Carla Pendente',
			telefone_whatsapp='31999990003',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
		)
		return ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=pessoa)

	def _exportar(self, **params):
		self.client.force_login(self.staff_admin)
		return self.client.get(reverse('questionarios-respostas-exportar'), params)

	def _linhas_csv(self, resp):
		return list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))

	def test_exportar_xlsx_traz_uma_coluna_por_pergunta(self):
		self._convite_respondido()

		resp = self._exportar(formato='xlsx')

		self.assertEqual(resp.status_code, 200)
		self.assertEqual(
			resp['Content-Type'],
			'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
		)
		self.assertIn('attachment; filename="respostas_questionarios_', resp['Content-Disposition'])
		ws = load_workbook(io.BytesIO(resp.content))['Q1']
		cabecalho, linha = [[cell.value for cell in row] for row in ws.iter_rows()]
		self.assertEqual(cabecalho[-2:], ['Seu nome?', 'Sexo?'])
		self.assertEqual(linha[0], 'Ana')
		self.assertEqual(linha[-2:], ['Ana respondeu aqui', 'Feminino'])

	def test_exportar_csv_respeita_filtro_aplicado(self):
		self._convite_respondido()
		pendente = self._convite_pendente()

		resp = self._exportar(formato='csv', status=ConviteQuestionario.StatusConvite.PENDENTE)

		self.assertEqual(resp.status_code, 200)
		self.assertEqual(resp['Content-Type'], 'text/csv; charset=utf-8')
		cabecalho, *linhas = self._linhas_csv(resp)
		self.assertEqual(len(linhas), 1)
		exportado = dict(zip(cabecalho, linhas[0]))
		self.assertEqual(exportado['Pessoa'], 'Carla Pendente')
		self.assertEqual(exportado['Status'], 'Pendente')
		self.assertIn(str(pendente.token), exportado['Link para responder'])

	def test_exportar_csv_busca_no_conteudo_da_resposta(self):
		self._convite_respondido()
		self._convite_pendente()

		cabecalho, *linhas = self._linhas_csv(self._exportar(formato='csv', q='Ana respondeu'))

		self.assertEqual([linha[0] for linha in linhas], ['Ana'])
		self.assertEqual(dict(zip(cabecalho, linhas[0]))['Link para responder'], '')

	def test_filtro_por_status_da_pessoa_na_tela_e_na_exportacao(self):
		self._convite_respondido()
		pendente = self._convite_pendente()
		PrimeiroContato.objects.filter(pk=pendente.pessoa_id).update(status=PrimeiroContato.StatusAcolhimento.EM_GABINETE)

		self.client.force_login(self.staff_admin)
		tela = self.client.get(reverse('questionarios-respostas'), {'status_pessoa': 'em_gabinete'})
		self.assertContains(tela, 'Carla Pendente')
		self.assertNotContains(tela, 'Ana Maria')
		self.assertContains(tela, '1 convite(s) encontrado(s)')
		self.assertContains(tela, '<option value="em_gabinete" selected>', html=False)

		cabecalho, *linhas = self._linhas_csv(self._exportar(formato='csv', status_pessoa='em_gabinete'))
		self.assertEqual([linha[0] for linha in linhas], ['Carla Pendente'])
		self.assertEqual(dict(zip(cabecalho, linhas[0]))['Status da pessoa'], 'Em gabinete')

		# Valor desconhecido nao filtra nada.
		todos = self.client.get(reverse('questionarios-respostas'), {'status_pessoa': 'xyz'})
		self.assertContains(todos, '2 convite(s) encontrado(s)')

	def test_exportar_varios_questionarios_separa_perguntas(self):
		self._convite_respondido()
		batismo = Questionario.objects.create(titulo='Batismo', ativo=True)
		PerguntaQuestionario.objects.create(questionario=batismo, texto='Seu nome?', tipo='texto_curto', ordem=0)
		ConviteQuestionario.objects.create(questionario=batismo, pessoa=self.pessoa)

		planilha = load_workbook(io.BytesIO(self._exportar(formato='xlsx').content))
		self.assertEqual(planilha.sheetnames, ['Batismo', 'Q1'])

		# No CSV (arquivo unico) o titulo do questionario diferencia perguntas iguais.
		cabecalho = self._linhas_csv(self._exportar(formato='csv'))[0]
		self.assertEqual(cabecalho[-3:], ['Batismo - Seu nome?', 'Q1 - Seu nome?', 'Q1 - Sexo?'])

	def test_exportar_xlsx_grava_texto_livre_sem_virar_formula(self):
		convite = self._convite_respondido()
		convite.respostas.filter(pergunta=self.p_texto).update(valor_texto='=) obrigado\x0b')

		ws = load_workbook(io.BytesIO(self._exportar(formato='xlsx').content))['Q1']

		celula = ws.cell(row=2, column=ws.max_column - 1)
		self.assertEqual(celula.value, '=) obrigado')
		self.assertEqual(celula.data_type, 's')

	def test_exportar_exige_permissao_de_conversa(self):
		request = RequestFactory().get(reverse('questionarios-respostas-exportar'))
		request.user = self.comum
		with self.assertRaises(PermissionDenied):
			QuestionarioRespostasExportView.as_view()(request)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_central_respostas_botoes_de_exportar_levam_filtro_aplicado(self):
		self._convite_respondido()
		self.client.force_login(self.staff_admin)
		url_exportar = reverse('questionarios-respostas-exportar')

		resp = self.client.get(reverse('questionarios-respostas'), {'status': 'respondido', 'page': 1})
		self.assertContains(resp, f'{url_exportar}?status=respondido&amp;formato=xlsx')
		self.assertContains(resp, f'{url_exportar}?status=respondido&amp;formato=csv')

		# Sem resultado no filtro, nao ha o que exportar.
		resp = self.client.get(reverse('questionarios-respostas'), {'status': 'pendente'})
		self.assertNotContains(resp, url_exportar)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_menu_configuracoes_staff_ve_apenas_qrcodes(self):
		# Staff enxerga a engrenagem, mas apenas com QR Codes: os itens de
		# superuser (Usuarios, Processar fila, Questionarios) continuam ocultos.
		self.client.force_login(self.staff_admin)
		resp = self.client.get(reverse('dashboard'))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'settings-navigation')
		self.assertContains(resp, 'QR Codes')
		self.assertNotContains(resp, 'Usuarios')
		self.assertNotContains(resp, 'Processar fila')
		self.assertNotContains(resp, 'Questionarios')

		# Superuser continua vendo tudo, inclusive QR Codes.
		self.client.force_login(self.admin)
		resp = self.client.get(reverse('dashboard'))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'settings-navigation')
		self.assertContains(resp, 'QR Codes')
		self.assertContains(resp, 'Usuarios')
		self.assertContains(resp, 'Processar fila')
		self.assertContains(resp, 'Questionarios')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_staff_gera_convite_questionario(self):
		self.client.force_login(self.staff_admin)
		resp = self.client.post(
			reverse('pessoas-gerar-convite', args=[self.pessoa.pk]),
			{'questionario': self.questionario.pk},
		)
		self.assertEqual(resp.status_code, 302)
		self.assertEqual(ConviteQuestionario.objects.filter(pessoa=self.pessoa).count(), 1)

	def test_permissao_mensagens_gera_mas_nao_exclui_convite(self):
		# Usuario com a permissao 'pode_conversar_pessoas' (nao staff/super):
		# pode gerar o link, mas nao pode excluir.
		operador = get_user_model().objects.create_user('operador', password='x')
		perm = Permission.objects.get(codename='pode_conversar_pessoas', content_type__app_label='acolhimento')
		operador.user_permissions.add(perm)
		PrimeiroContato.objects.filter(pk=self.pessoa.pk).update(responsavel_atual=operador)
		self.client.force_login(operador)

		# Pode gerar (302, redirect sem render)
		resp = self.client.post(
			reverse('pessoas-gerar-convite', args=[self.pessoa.pk]),
			{'questionario': self.questionario.pk},
		)
		self.assertEqual(resp.status_code, 302)
		convite = ConviteQuestionario.objects.get(pessoa=self.pessoa)

		# NAO pode excluir -> PermissionDenied
		request = RequestFactory().post(reverse('convite-excluir', args=[convite.pk]))
		request.user = operador
		with self.assertRaises(PermissionDenied):
			ExcluirConviteQuestionarioView.as_view()(request, pk=convite.pk)
		self.assertTrue(ConviteQuestionario.objects.filter(pk=convite.pk).exists())

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_novo_questionario_renderiza_form_para_admin(self):
		self.client.force_login(self.admin)
		resp = self.client.get(reverse('questionarios-novo'))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Dados do questionario')
		self.assertContains(resp, 'Questionario ativo')
		self.assertContains(resp, 'Salvar questionario')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_builder_questionario_renderiza_para_admin(self):
		self.client.force_login(self.admin)
		resp = self.client.get(reverse('questionario-builder', args=[self.questionario.pk]))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Estrutura')
		self.assertContains(resp, 'Adicionar pergunta')
		self.assertContains(resp, 'Seu nome?')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_editar_pergunta_renderiza_form_para_admin(self):
		self.client.force_login(self.admin)
		resp = self.client.get(reverse('pergunta-editar', args=[self.p_escolha.pk]))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Dados da pergunta')
		self.assertContains(resp, 'Salvar pergunta')
		self.assertContains(resp, 'Feminino')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_visualizar_questionario_renderiza_previa_para_admin(self):
		self.client.force_login(self.admin)
		resp = self.client.get(reverse('questionario-visualizar', args=[self.questionario.pk]))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Visualizar questionario')
		self.assertContains(resp, 'Seu nome?')
		self.assertContains(resp, 'Feminino')

	def test_gerar_convite_nao_duplica_no_clique_duplo(self):
		self.client.force_login(self.admin)
		url = reverse('pessoas-gerar-convite', args=[self.pessoa.pk])
		self.client.post(url, {'questionario': self.questionario.pk})
		self.client.post(url, {'questionario': self.questionario.pk})
		self.assertEqual(
			ConviteQuestionario.objects.filter(pessoa=self.pessoa, questionario=self.questionario).count(),
			1,
		)

	def test_gerar_convite_de_outro_questionario_fora_de_participante(self):
		# Ex.: convite do cafe com o pastor para quem esta em acompanhamento.
		self.pessoa.status = PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO
		self.pessoa.save(update_fields=['status'])
		self.client.force_login(self.admin)
		self.client.post(
			reverse('pessoas-gerar-convite', args=[self.pessoa.pk]),
			{'questionario': self.questionario.pk},
		)
		self.assertTrue(ConviteQuestionario.objects.filter(pessoa=self.pessoa).exists())

	def test_convite_de_membresia_bloqueado_fora_de_participante(self):
		self.questionario.padrao_membresia = True
		self.questionario.save()
		self.pessoa.status = PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO
		self.pessoa.save(update_fields=['status'])
		self.client.force_login(self.admin)
		self.client.post(
			reverse('pessoas-gerar-convite', args=[self.pessoa.pk]),
			{'questionario': self.questionario.pk},
		)
		self.assertFalse(ConviteQuestionario.objects.filter(pessoa=self.pessoa).exists())

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_ficha_mostra_questionarios_fora_de_participante_sem_o_de_membresia(self):
		membresia = Questionario.objects.create(titulo='Membresia', ativo=True, padrao_membresia=True)
		self.pessoa.status = PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO
		self.pessoa.save(update_fields=['status'])
		self.client.force_login(self.admin)

		resp = self.client.get(reverse('pessoas-detalhe', args=[self.pessoa.pk]))

		self.assertContains(resp, reverse('pessoas-gerar-convite', args=[self.pessoa.pk]))
		self.assertEqual(list(resp.context['questionarios_ativos']), [self.questionario])
		self.assertNotIn(membresia, resp.context['questionarios_ativos'])

	def test_excluir_convite(self):
		convite = ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=self.pessoa)
		self.client.force_login(self.admin)
		resp = self.client.post(reverse('convite-excluir', args=[convite.pk]))
		self.assertEqual(resp.status_code, 302)
		self.assertFalse(ConviteQuestionario.objects.filter(pk=convite.pk).exists())
		self.assertTrue(
			self.pessoa.interacoes.filter(
				tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
				descricao__icontains='apagado',
			).exists()
		)

	def test_enviar_convite_whatsapp_registra_timeline(self):
		self.pessoa.iniciou_interacao = True
		self.pessoa.save(update_fields=['iniciou_interacao'])
		# Entrada recente -> janela de 24h aberta.
		MensagemContato.objects.create(
			pessoa=self.pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='Oi',
		)
		convite = ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=self.pessoa)
		self.client.force_login(self.admin)
		resp = self.client.post(reverse('convite-enviar-whatsapp', args=[convite.pk]))
		self.assertEqual(resp.status_code, 302)
		self.assertTrue(
			MensagemContato.objects.filter(
				pessoa=self.pessoa,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				conteudo__icontains=self.questionario.titulo,
			).exists()
		)
		self.assertTrue(
			self.pessoa.interacoes.filter(
				tipo=InteracaoAcolhimento.TipoInteracao.TENTATIVA_CONTATO,
				descricao__icontains='WhatsApp',
			).exists()
		)


class MembresiaAutomaticaTests(TestCase):
	"""Participante gera o link de membresia e abre o pop-up de preencher/enviar."""

	def setUp(self):
		self.admin = get_user_model().objects.create_user(
			'admin_membresia', password='x', is_staff=True, is_superuser=True,
		)
		self.pessoa = PrimeiroContato.objects.create(
			nome='Clara',
			telefone_whatsapp='31988880001',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO,
		)
		self.membresia = Questionario.objects.create(
			titulo='Formulario de Membresia', ativo=True, padrao_membresia=True,
		)
		PerguntaQuestionario.objects.create(
			questionario=self.membresia, texto='Seu nome?', tipo='texto_curto', ordem=0,
		)
		self.client.force_login(self.admin)

	def _virar_participante(self):
		return self.client.post(
			reverse('pessoas-status', args=[self.pessoa.pk]), {'status': 'participante'}
		)

	def test_participante_gera_convite_e_redireciona_para_o_popup(self):
		resp = self._virar_participante()
		convite = ConviteQuestionario.objects.get(pessoa=self.pessoa, questionario=self.membresia)
		self.assertEqual(convite.status, ConviteQuestionario.StatusConvite.PENDENTE)
		self.assertEqual(
			resp['Location'],
			f"{reverse('pessoas-detalhe', args=[self.pessoa.pk])}?membresia={convite.pk}",
		)
		self.assertTrue(
			self.pessoa.interacoes.filter(descricao__contains='Formulario de Membresia').exists()
		)

	def test_outro_status_nao_gera_convite(self):
		resp = self.client.post(
			reverse('pessoas-status', args=[self.pessoa.pk]), {'status': 'membro'}
		)
		self.assertEqual(resp['Location'], reverse('pessoas-detalhe', args=[self.pessoa.pk]))
		self.assertFalse(ConviteQuestionario.objects.filter(pessoa=self.pessoa).exists())

	def test_convite_pendente_existente_e_reaproveitado(self):
		existente = ConviteQuestionario.objects.create(
			questionario=self.membresia, pessoa=self.pessoa, criado_por=self.admin,
		)
		resp = self._virar_participante()
		self.assertEqual(ConviteQuestionario.objects.filter(pessoa=self.pessoa).count(), 1)
		self.assertEqual(
			resp['Location'],
			f"{reverse('pessoas-detalhe', args=[self.pessoa.pk])}?membresia={existente.pk}",
		)

	def test_convite_ja_respondido_nao_reabre_o_popup(self):
		ConviteQuestionario.objects.create(
			questionario=self.membresia,
			pessoa=self.pessoa,
			criado_por=self.admin,
			status=ConviteQuestionario.StatusConvite.RESPONDIDO,
			respondido_em=timezone.now(),
		)
		resp = self._virar_participante()
		self.assertEqual(ConviteQuestionario.objects.filter(pessoa=self.pessoa).count(), 1)
		self.assertEqual(resp['Location'], reverse('pessoas-detalhe', args=[self.pessoa.pk]))

	def test_sem_questionario_de_membresia_apenas_troca_o_status(self):
		self.membresia.delete()
		resp = self._virar_participante()
		self.pessoa.refresh_from_db()
		self.assertEqual(self.pessoa.status, PrimeiroContato.StatusAcolhimento.PARTICIPANTE)
		self.assertEqual(resp['Location'], reverse('pessoas-detalhe', args=[self.pessoa.pk]))
		self.assertFalse(ConviteQuestionario.objects.filter(pessoa=self.pessoa).exists())

	def test_questionario_sem_perguntas_nao_gera_convite(self):
		self.membresia.perguntas.all().delete()
		self._virar_participante()
		self.assertFalse(ConviteQuestionario.objects.filter(pessoa=self.pessoa).exists())

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_detalhe_abre_o_popup_com_as_duas_opcoes(self):
		self._virar_participante()
		convite = ConviteQuestionario.objects.get(pessoa=self.pessoa)
		resp = self.client.get(
			reverse('pessoas-detalhe', args=[self.pessoa.pk]), {'membresia': convite.pk}
		)
		self.assertEqual(resp.context['membresia_convite'], convite)
		conteudo = resp.content.decode()
		self.assertIn('data-membresia-modal', conteudo)
		self.assertIn('Preencher agora', conteudo)
		self.assertIn(reverse('convite-enviar-whatsapp', args=[convite.pk]), conteudo)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_sem_perfil_de_mensagens_tambem_abre_o_popup_sem_o_envio(self):
		# Caso de producao: usuario so com acesso a ficha mudou para Ingressante e o
		# link era gerado em silencio, sem o pop-up.
		recepcao = get_user_model().objects.create_user('recepcao_membresia', password='x')
		self.pessoa.responsavel_atual = recepcao
		self.pessoa.save(update_fields=['responsavel_atual'])
		self.client.force_login(recepcao)
		resp = self._virar_participante()
		convite = ConviteQuestionario.objects.get(pessoa=self.pessoa, questionario=self.membresia)
		self.assertEqual(resp['Location'], f"{reverse('pessoas-detalhe', args=[self.pessoa.pk])}?membresia={convite.pk}")
		resp = self.client.get(resp['Location'])
		conteudo = resp.content.decode()
		self.assertIn('data-membresia-modal', conteudo)
		self.assertIn('Preencher agora', conteudo)
		self.assertIn(reverse('responder-questionario', kwargs={'token': convite.token}), conteudo)
		self.assertNotIn(reverse('convite-enviar-whatsapp', args=[convite.pk]), conteudo)
		self.assertIn('Enviar pelo WhatsApp é só para quem tem acesso às mensagens', conteudo)
		# Sem a aba Questionarios: botao para reabrir o link enquanto estiver pendente.
		resp = self.client.get(reverse('pessoas-detalhe', args=[self.pessoa.pk]))
		self.assertEqual(resp.context['membresia_pendente'], convite)
		self.assertContains(resp, f'?membresia={convite.pk}')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_convite_de_outra_pessoa_nao_abre_pelo_parametro(self):
		outra = PrimeiroContato.objects.create(
			nome='Outra', telefone_whatsapp='31988880002', primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
		)
		convite_outra = ConviteQuestionario.objects.create(questionario=self.membresia, pessoa=outra)
		resp = self.client.get(reverse('pessoas-detalhe', args=[self.pessoa.pk]), {'membresia': convite_outra.pk})
		self.assertIsNone(resp.context['membresia_convite'])

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_detalhe_sem_parametro_nao_abre_o_popup(self):
		self._virar_participante()
		resp = self.client.get(reverse('pessoas-detalhe', args=[self.pessoa.pk]))
		self.assertIsNone(resp.context['membresia_convite'])
		self.assertNotIn('data-membresia-modal', resp.content.decode())

	def test_membresia_por_titulo_quando_ninguem_marcou_a_flag(self):
		Questionario.objects.filter(pk=self.membresia.pk).update(padrao_membresia=False)
		self.assertEqual(Questionario.membresia(), self.membresia)

	def test_marcar_novo_padrao_desmarca_o_anterior(self):
		outro = Questionario.objects.create(titulo='Outro', ativo=True, padrao_membresia=True)
		self.membresia.refresh_from_db()
		self.assertFalse(self.membresia.padrao_membresia)
		self.assertEqual(Questionario.membresia(), outro)

	def test_questionario_inativo_nao_e_usado(self):
		Questionario.objects.filter(pk=self.membresia.pk).update(ativo=False)
		self.assertIsNone(Questionario.membresia())


class JanelaWhatsappTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user('equipe_janela', password='x', is_staff=True)
		self.pessoa = PrimeiroContato.objects.create(
			nome='Zeca',
			telefone_whatsapp='31988887777',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			iniciou_interacao=True,
		)
		self.client.force_login(self.user)

	def _entrada(self, quando):
		msg = MensagemContato.objects.create(
			pessoa=self.pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='oi',
		)
		MensagemContato.objects.filter(pk=msg.pk).update(enfileirada_em=quando)
		return msg

	def test_janela_aberta_com_entrada_recente(self):
		from apps.acolhimento.whatsapp_rules import janela_atendimento_aberta
		self._entrada(timezone.now() - timedelta(hours=1))
		self.assertTrue(janela_atendimento_aberta(self.pessoa))

	def test_janela_fechada_sem_entrada_recente(self):
		from apps.acolhimento.whatsapp_rules import janela_atendimento_aberta
		self._entrada(timezone.now() - timedelta(hours=30))
		self.assertFalse(janela_atendimento_aberta(self.pessoa))

	def test_processador_cancela_livre_com_janela_fechada(self):
		self._entrada(timezone.now() - timedelta(hours=30))
		mensagem = MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Mensagem livre fora da janela.',
		)
		resultado = processar_fila_mensagens(limit=5)
		mensagem.refresh_from_db()
		self.assertEqual(resultado['falha'], 1)
		self.assertEqual(mensagem.status_fila, MensagemContato.StatusFilaChoices.CANCELADA)
		self.assertEqual(mensagem.metadata_envio['bloqueio_envio']['motivo'], 'whatsapp_janela_24h_fechada')

	def test_template_continuar_isento_da_janela(self):
		# Janela fechada, mas o template de continuacao nao e bloqueado.
		mensagem = MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Template de continuacao',
			metadata_envio={'tipo_template': 'continuar_conversa'},
		)
		resultado = processar_fila_mensagens(limit=5, dry_run=True)
		mensagem.refresh_from_db()
		self.assertEqual(resultado['total_processado'], 1)
		self.assertEqual(resultado['falha'], 0)

	def test_enfileirar_livre_bloqueado_com_janela_fechada(self):
		self._entrada(timezone.now() - timedelta(hours=30))
		resp = self.client.post(
			reverse('pessoas-enfileirar-mensagem', args=[self.pessoa.pk]),
			{'conteudo': 'Oi, tudo bem?'},
		)
		self.assertEqual(resp.status_code, 302)
		self.assertFalse(
			MensagemContato.objects.filter(
				pessoa=self.pessoa,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
			).exists()
		)

	@override_settings(TWILIO_TEMPLATE_CONTINUAR_SID='HXtestecontinuar')
	def test_enviar_template_continuar_enfileira(self):
		resp = self.client.post(reverse('pessoas-template-continuar', args=[self.pessoa.pk]))
		self.assertEqual(resp.status_code, 302)
		mensagem = MensagemContato.objects.filter(
			pessoa=self.pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA
		).first()
		self.assertIsNotNone(mensagem)
		self.assertEqual(mensagem.metadata_envio.get('tipo_template'), 'continuar_conversa')

	@override_settings(WHATSAPP_PROVIDER='evolution', TWILIO_TEMPLATE_CONTINUAR_SID='', EVOLUTION_TEXTO_CONTINUAR='')
	def test_enviar_continuar_evolution_sem_sid_usa_texto_configurado(self):
		TemplateWhatsapp.objects.create(
			tipo=TemplateWhatsapp.Tipo.CONTINUAR,
			texto_evolution='Oi {nome}, podemos continuar?',
		)

		resp = self.client.post(reverse('pessoas-template-continuar', args=[self.pessoa.pk]))
		self.assertEqual(resp.status_code, 302)
		mensagem = MensagemContato.objects.filter(
			pessoa=self.pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA
		).first()

		self.assertIsNotNone(mensagem)
		self.assertEqual(mensagem.conteudo, 'Oi Zeca, podemos continuar?')
		self.assertEqual(mensagem.metadata_envio.get('tipo_template'), 'continuar_conversa')
		self.assertEqual(mensagem.metadata_envio.get('evolution_texto'), 'Oi Zeca, podemos continuar?')
		self.assertNotIn('twilio_template', mensagem.metadata_envio)

	def _templates_continuar(self):
		return MensagemContato.objects.filter(
			pessoa=self.pessoa,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			metadata_envio__tipo_template='continuar_conversa',
		)

	@override_settings(TWILIO_TEMPLATE_CONTINUAR_SID='HXtestecontinuar')
	def test_template_continuar_bloqueia_reenvio_em_24h(self):
		from apps.acolhimento.whatsapp_rules import pode_enviar_template_continuar
		url = reverse('pessoas-template-continuar', args=[self.pessoa.pk])
		self.client.post(url)
		self.assertEqual(self._templates_continuar().count(), 1)
		self.assertFalse(pode_enviar_template_continuar(self.pessoa))
		# Reenvio dentro das 24h e bloqueado (evita cobranca duplicada).
		resp = self.client.post(url)
		self.assertEqual(resp.status_code, 302)
		self.assertEqual(self._templates_continuar().count(), 1)

	@override_settings(TWILIO_TEMPLATE_CONTINUAR_SID='HXtestecontinuar')
	def test_template_continuar_liberado_apos_24h(self):
		from apps.acolhimento.whatsapp_rules import pode_enviar_template_continuar
		url = reverse('pessoas-template-continuar', args=[self.pessoa.pk])
		self.client.post(url)
		self._templates_continuar().update(enfileirada_em=timezone.now() - timedelta(hours=25))
		self.assertTrue(pode_enviar_template_continuar(self.pessoa))
		resp = self.client.post(url)
		self.assertEqual(resp.status_code, 302)
		self.assertEqual(self._templates_continuar().count(), 2)

	def test_template_continuar_falha_nao_bloqueia_reenvio(self):
		from apps.acolhimento.whatsapp_rules import pode_enviar_template_continuar
		MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.FALHA,
			conteudo='Template de continuacao',
			metadata_envio={'tipo_template': 'continuar_conversa'},
		)
		self.assertTrue(pode_enviar_template_continuar(self.pessoa))

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES, TWILIO_TEMPLATE_CONTINUAR_SID='HXtestecontinuar')
	def test_tela_mostra_botao_quando_pode_enviar_template(self):
		resp = self.client.get(reverse('pessoas-mensagens', args=[self.pessoa.pk]))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Enviar template de continuacao')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES, TWILIO_TEMPLATE_CONTINUAR_SID='HXtestecontinuar')
	def test_tela_mostra_espera_apos_enviar_template(self):
		MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Template de continuacao',
			metadata_envio={'tipo_template': 'continuar_conversa'},
		)
		resp = self.client.get(reverse('pessoas-mensagens', args=[self.pessoa.pk]))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Reenvio liberado em')
		self.assertNotContains(resp, 'Enviar template de continuacao')


class PermissaoConversaTests(TestCase):
	"""Usuarios com 'pode_conversar_pessoas' (nao staff/super) usam a tela de conversa."""

	def setUp(self):
		self.operador = get_user_model().objects.create_user('operador_conv', password='x')
		perm = Permission.objects.get(codename='pode_conversar_pessoas', content_type__app_label='acolhimento')
		self.operador.user_permissions.add(perm)
		self.sem_perm = get_user_model().objects.create_user('sem_perm_conv', password='x')
		self.pessoa = PrimeiroContato.objects.create(
			responsavel_atual=self.operador,
			nome='Contato',
			telefone_whatsapp='31955551111',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			iniciou_interacao=True,
		)
		# entrada recente -> janela de 24h aberta (permite envio livre)
		MensagemContato.objects.create(
			pessoa=self.pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='oi',
		)

	def test_operador_enfileira_mensagem(self):
		self.client.force_login(self.operador)
		resp = self.client.post(
			reverse('pessoas-enfileirar-mensagem', args=[self.pessoa.pk]),
			{'conteudo': 'Ola do operador'},
		)
		self.assertEqual(resp.status_code, 302)
		self.assertTrue(
			MensagemContato.objects.filter(
				pessoa=self.pessoa,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				conteudo='Ola do operador',
			).exists()
		)

	@override_settings(TWILIO_TEMPLATE_CONTINUAR_SID='HXtestecontinuar')
	def test_operador_envia_template_continuar(self):
		self.client.force_login(self.operador)
		resp = self.client.post(reverse('pessoas-template-continuar', args=[self.pessoa.pk]))
		self.assertEqual(resp.status_code, 302)
		mensagem = MensagemContato.objects.filter(
			pessoa=self.pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA
		).order_by('-id').first()
		self.assertEqual(mensagem.metadata_envio.get('tipo_template'), 'continuar_conversa')

	def test_sem_permissao_nao_acessa_conversa(self):
		request = RequestFactory().get(reverse('pessoas-mensagens', args=[self.pessoa.pk]))
		request.user = self.sem_perm
		with self.assertRaises(PermissionDenied):
			PrimeiroContatoMensagensView.as_view()(request, pk=self.pessoa.pk)


class DisparoMassaTests(TestCase):
	"""Disparo em massa em dois modos: mensagem livre (janela aberta) e template (marketing)."""

	def setUp(self):
		self.user = get_user_model().objects.create_user('equipe_massa', password='x', is_staff=True)
		self.client.force_login(self.user)
		self.pessoa_aberta = PrimeiroContato.objects.create(
			nome='Ana Aberta',
			telefone_whatsapp='31900001111',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
			iniciou_interacao=True,
		)
		MensagemContato.objects.create(
			pessoa=self.pessoa_aberta,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='oi',
		)
		# Sem entrada recente -> janela de 24h fechada.
		self.pessoa_fechada = PrimeiroContato.objects.create(
			nome='Bruno Fechado',
			telefone_whatsapp='31900002222',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.PARTICIPANTE,
			iniciou_interacao=True,
		)

	def _saidas(self, pessoa):
		return MensagemContato.objects.filter(
			pessoa=pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA
		)

	def test_modo_livre_so_envia_para_janela_aberta(self):
		resp = self.client.post(
			reverse('mensagens-disparo-massa'),
			{
				'modo': 'livre',
				'conteudo': 'Ola pessoal',
				'pessoas': [self.pessoa_aberta.pk, self.pessoa_fechada.pk],
			},
		)
		self.assertEqual(resp.status_code, 302)
		self.assertEqual(self._saidas(self.pessoa_aberta).count(), 1)
		self.assertEqual(self._saidas(self.pessoa_fechada).count(), 0)

	def test_modo_template_envia_para_todos_mesmo_com_janela_fechada(self):
		resp = self.client.post(
			reverse('mensagens-disparo-massa'),
			{
				'modo': 'template',
				'content_sid': 'HXabc123',
				'pessoas': [self.pessoa_aberta.pk, self.pessoa_fechada.pk],
			},
		)
		self.assertEqual(resp.status_code, 302)
		for pessoa in (self.pessoa_aberta, self.pessoa_fechada):
			mensagem = self._saidas(pessoa).first()
			self.assertIsNotNone(mensagem)
			self.assertEqual(mensagem.metadata_envio['tipo_template'], 'marketing_massa')
			self.assertEqual(mensagem.metadata_envio['twilio_template']['content_sid'], 'HXabc123')

	def test_modo_template_personaliza_nome_por_pessoa(self):
		resp = self.client.post(
			reverse('mensagens-disparo-massa'),
			{
				'modo': 'template',
				'content_sid': 'HXabc123',
				'content_variables': '{"1": "{nome}"}',
				'pessoas': [self.pessoa_aberta.pk],
			},
		)
		self.assertEqual(resp.status_code, 302)
		mensagem = self._saidas(self.pessoa_aberta).first()
		self.assertIn('Ana Aberta', mensagem.metadata_envio['twilio_template']['content_variables'])

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_modo_template_exige_content_sid(self):
		resp = self.client.post(
			reverse('mensagens-disparo-massa'),
			{
				'modo': 'template',
				'content_sid': '',
				'pessoas': [self.pessoa_aberta.pk],
			},
		)
		self.assertEqual(resp.status_code, 200)  # re-renderiza com erro de validacao
		self.assertEqual(
			MensagemContato.objects.filter(direcao=MensagemContato.DirecaoChoices.SAIDA).count(),
			0,
		)

	def test_template_marketing_isento_da_janela_no_processador(self):
		mensagem = MensagemContato.objects.create(
			pessoa=self.pessoa_fechada,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='[Template] HXabc123',
			metadata_envio={
				'tipo_template': 'marketing_massa',
				'twilio_template': {'content_sid': 'HXabc123', 'content_variables': ''},
			},
		)
		resultado = processar_fila_mensagens(limit=5, dry_run=True)
		mensagem.refresh_from_db()
		self.assertEqual(resultado['falha'], 0)
		self.assertEqual(resultado['total_processado'], 1)


class JanelaAbertaFiltroTests(TestCase):
	"""Filtro de janela de 24h na lista de pessoas + contagem no dashboard."""

	def setUp(self):
		self.user = get_user_model().objects.create_user('equipe_janela_lista', password='x', is_staff=True)
		self.client.force_login(self.user)
		self.aberta = PrimeiroContato.objects.create(
			nome='Com Janela',
			telefone_whatsapp='31900007777',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			iniciou_interacao=True,
		)
		# Entrada recente -> janela aberta.
		MensagemContato.objects.create(
			pessoa=self.aberta,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='oi',
		)
		self.fechada = PrimeiroContato.objects.create(
			nome='Sem Janela',
			telefone_whatsapp='31900008888',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			iniciou_interacao=True,
		)
		# Entrada antiga (>24h) -> janela fechada.
		msg = MensagemContato.objects.create(
			pessoa=self.fechada,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='oi',
		)
		MensagemContato.objects.filter(pk=msg.pk).update(
			enfileirada_em=timezone.now() - timedelta(hours=30)
		)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_filtro_janela_aberta(self):
		resp = self.client.get(reverse('pessoas-lista'), {'janela': 'aberta'})
		nomes = [p.nome for p in resp.context['pessoas']]
		self.assertIn('Com Janela', nomes)
		self.assertNotIn('Sem Janela', nomes)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_filtro_janela_fechada(self):
		resp = self.client.get(reverse('pessoas-lista'), {'janela': 'fechada'})
		nomes = [p.nome for p in resp.context['pessoas']]
		self.assertIn('Sem Janela', nomes)
		self.assertNotIn('Com Janela', nomes)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_lista_sem_filtro_mostra_todas(self):
		resp = self.client.get(reverse('pessoas-lista'))
		nomes = [p.nome for p in resp.context['pessoas']]
		self.assertIn('Com Janela', nomes)
		self.assertIn('Sem Janela', nomes)

	def test_contador_janela_aberta(self):
		from apps.acolhimento.whatsapp_rules import contar_pessoas_janela_aberta
		self.assertEqual(contar_pessoas_janela_aberta(), 1)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_dashboard_expoe_total_janela_aberta(self):
		resp = self.client.get(reverse('dashboard'))
		self.assertEqual(resp.context['total_janela_aberta'], 1)


class ConfiguracaoTemplatesTests(TestCase):
	"""Tela de configuracao dos templates padrao da Twilio (somente superusuario)."""

	def setUp(self):
		self.super = get_user_model().objects.create_superuser('super_cfg', 'super_cfg@ex.com', 'x')
		self.staff = get_user_model().objects.create_user('staff_cfg', password='x', is_staff=True)
		self.url = reverse('configuracao-templates')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_superuser_acessa(self):
		self.client.force_login(self.super)
		resp = self.client.get(self.url)
		self.assertEqual(resp.status_code, 200)

	def test_staff_nao_superuser_bloqueado(self):
		request = RequestFactory().get(self.url)
		request.user = self.staff
		with self.assertRaises(PermissionDenied):
			ConfiguracaoTemplatesView.as_view()(request)

	def test_salva_sobrescreve_env(self):
		from apps.acolhimento import template_config
		self.client.force_login(self.super)
		resp = self.client.post(self.url, {
			'opt_in_sid': 'HXoptinNOVO',
			'opt_in_variables': '{"2": "abc"}',
			'opt_in_texto_evolution': 'Boas-vindas {nome}',
			'continuar_sid': 'HXcontinuarNOVO',
			'continuar_variables': '{}',
			'continuar_texto_evolution': 'Continuar {nome}',
		})
		self.assertEqual(resp.status_code, 302)
		# Primeiro contato, continuar, os dois avisos do gabinete, o aviso do rodizio e o
		# convite de questionario.
		self.assertEqual(TemplateWhatsapp.objects.count(), 6)
		self.assertEqual(template_config.opt_in_sid(), 'HXoptinNOVO')
		self.assertEqual(template_config.continuar_sid(), 'HXcontinuarNOVO')
		self.assertEqual(template_config.opt_in_texto_evolution(), 'Boas-vindas {nome}')
		self.assertEqual(template_config.continuar_texto_evolution(), 'Continuar {nome}')

	@override_settings(TWILIO_TEMPLATE_CONTINUAR_SID='HXvemdoenv')
	def test_fallback_env_quando_sem_config(self):
		from apps.acolhimento import template_config
		self.assertFalse(TemplateWhatsapp.objects.filter(tipo=TemplateWhatsapp.Tipo.CONTINUAR).exists())
		self.assertEqual(template_config.continuar_sid(), 'HXvemdoenv')

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_sid_invalido_rejeitado(self):
		self.client.force_login(self.super)
		resp = self.client.post(self.url, {
			'opt_in_sid': 'ZZinvalido',
			'opt_in_variables': '{}',
			'continuar_sid': '',
			'continuar_variables': '{}',
		})
		self.assertEqual(resp.status_code, 200)
		self.assertEqual(TemplateWhatsapp.objects.count(), 0)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_variables_json_invalido_rejeitado(self):
		self.client.force_login(self.super)
		resp = self.client.post(self.url, {
			'opt_in_sid': 'HXok',
			'opt_in_variables': 'nao-e-json',
			'continuar_sid': '',
			'continuar_variables': '{}',
		})
		self.assertEqual(resp.status_code, 200)
		self.assertEqual(TemplateWhatsapp.objects.count(), 0)

	@override_settings(
		STORAGES=SIMPLE_STATIC_STORAGES,
		TWILIO_TEMPLATE_OPT_IN_VARIABLES='{}}',
		TWILIO_TEMPLATE_CONTINUAR_VARIABLES='{}}',
	)
	def test_variables_quebrado_no_env_nao_trava_a_tela(self):
		"""JSON quebrado no .env nao pode impedir de salvar o texto da mensagem.

		Em producao o ambiente tinha `{}}`: os campos de variaveis vinham preenchidos
		com esse valor e reprovavam o formulario, entao nao dava para trocar a mensagem
		de boas-vindas — e um env var nao tem como ser corrigido pela interface.
		"""
		from apps.acolhimento import template_config
		self.assertEqual(template_config.opt_in_variables(), '{}')
		self.assertEqual(template_config.continuar_variables(), '{}')

		self.client.force_login(self.super)
		resp = self.client.post(self.url, {
			'opt_in_sid': template_config.opt_in_sid(),
			'opt_in_variables': template_config.opt_in_variables(),
			'opt_in_texto_evolution': 'Ola {nome}! Graca e Paz!',
			'continuar_sid': template_config.continuar_sid(),
			'continuar_variables': template_config.continuar_variables(),
			'continuar_texto_evolution': 'Continuar {nome}',
		})
		self.assertEqual(resp.status_code, 302)
		self.assertEqual(template_config.opt_in_texto_evolution(), 'Ola {nome}! Graca e Paz!')

	@override_settings(TWILIO_TEMPLATE_OPT_IN_VARIABLES='{"2": "abc"}')
	def test_variables_valido_no_env_e_preservado(self):
		from apps.acolhimento import template_config
		self.assertEqual(template_config.opt_in_variables(), '{"2": "abc"}')


class EvolutionGatewayTextoTests(TestCase):
	@override_settings(WHATSAPP_PROVIDER='evolution', EVOLUTION_TEXTO_OPTIN='')
	def test_gateway_usa_texto_configurado_no_banco(self):
		from apps.acolhimento import whatsapp_gateway

		pessoa = PrimeiroContato.objects.create(
			nome='Lia',
			telefone_whatsapp='31999990000',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)
		TemplateWhatsapp.objects.create(
			tipo=TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO,
			texto_evolution='Ola {nome}, seja bem-vinda!',
		)
		mensagem = MensagemContato.objects.create(
			pessoa=pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Template opt-in enfileirado',
			metadata_envio={'tipo_template': 'primeiro_contato_opt_in'},
		)

		with patch('apps.acolhimento.evolution_service.send_whatsapp_text') as send:
			send.return_value = {'sid': 'EV123', 'status': 'sent'}
			envelope = whatsapp_gateway.enviar(mensagem, '+5531999990000')

		# Com a variacao anti-bloqueio a saudacao/emoji podem mudar, mas o corpo
		# configurado no banco (com o nome substituido) deve ser preservado, e o
		# delay de "digitando..." deve ser repassado.
		self.assertEqual(send.call_count, 1)
		_, kwargs = send.call_args
		self.assertEqual(kwargs['to_phone'], '+5531999990000')
		self.assertIn('Lia, seja bem-vinda!', kwargs['text'])
		self.assertNotIn('{nome}', kwargs['text'])
		self.assertGreater(kwargs['delay_ms'], 0)
		self.assertEqual(envelope['provider'], 'evolution')
		self.assertEqual(envelope['referencia_externa'], 'EV123')


class EvolutionWebhookConfigTests(TestCase):
	@override_settings(
		EVOLUTION_INSTANCE='pibvp-prod',
		EVOLUTION_WEBHOOK_URL='https://acolhimento.simoesti.com.br/acolhimento/mensagens/webhook/evolution/',
		EVOLUTION_WEBHOOK_EVENTS=['MESSAGES_UPSERT', 'MESSAGES_UPDATE'],
		EVOLUTION_WEBHOOK_BY_EVENTS=False,
		EVOLUTION_WEBHOOK_BASE64=False,
		EVOLUTION_WEBHOOK_SECRET='segredo-test',
	)
	def test_configure_webhook_envia_payload_da_instancia(self):
		from apps.acolhimento import evolution_service

		with patch('apps.acolhimento.evolution_service._post') as post:
			post.return_value = (201, {'success': True})
			data = evolution_service.configure_webhook()

		post.assert_called_once_with(
			'/webhook/set/pibvp-prod',
			{
				'enabled': True,
				'url': 'https://acolhimento.simoesti.com.br/acolhimento/mensagens/webhook/evolution/',
				'webhookByEvents': False,
				'webhookBase64': False,
				'events': ['MESSAGES_UPSERT', 'MESSAGES_UPDATE'],
				'headers': {'X-Evolution-Webhook-Secret': 'segredo-test'},
			},
		)
		self.assertEqual(data, {'success': True})

	@override_settings(
		EVOLUTION_INSTANCE='pibvp-prod',
		EVOLUTION_WEBHOOK_URL='https://acolhimento.simoesti.com.br/acolhimento/mensagens/webhook/evolution/',
		EVOLUTION_WEBHOOK_EVENTS=['MESSAGES_UPSERT'],
		EVOLUTION_WEBHOOK_BY_EVENTS=False,
		EVOLUTION_WEBHOOK_BASE64=False,
		EVOLUTION_WEBHOOK_SECRET='',
	)
	def test_configure_webhook_tenta_payload_envelopado_em_build_legada(self):
		from apps.acolhimento import evolution_service

		erro = evolution_service.EvolutionWhatsAppError(
			'API de WhatsApp HTTP 400: {\'response\': {\'message\': [[\'instance requires property "webhook"\']]}}'
		)
		payload = {
			'enabled': True,
			'url': 'https://acolhimento.simoesti.com.br/acolhimento/mensagens/webhook/evolution/',
			'webhookByEvents': False,
			'webhookBase64': False,
			'events': ['MESSAGES_UPSERT'],
		}

		with patch('apps.acolhimento.evolution_service._post') as post:
			post.side_effect = [erro, (201, {'success': True})]
			data = evolution_service.configure_webhook()

		self.assertEqual(post.call_args_list[0].args, ('/webhook/set/pibvp-prod', payload))
		self.assertEqual(post.call_args_list[1].args, ('/webhook/set/pibvp-prod', {'webhook': payload}))
		self.assertEqual(data, {'success': True})

	@override_settings(EVOLUTION_WEBHOOK_SECRET='segredo-test')
	def test_webhook_rejeita_header_invalido(self):
		resp = self.client.post(
			reverse('mensagens-webhook-evolution'),
			data='{}',
			content_type='application/json',
		)

		self.assertEqual(resp.status_code, 403)

	@override_settings(EVOLUTION_WEBHOOK_SECRET='segredo-test')
	def test_webhook_aceita_header_configurado(self):
		resp = self.client.post(
			reverse('mensagens-webhook-evolution'),
			data='{}',
			content_type='application/json',
			HTTP_X_EVOLUTION_WEBHOOK_SECRET='segredo-test',
		)

		self.assertEqual(resp.status_code, 200)


class EvolutionEnderecamentoLidTests(TestCase):
	"""Migracao LID do WhatsApp: quem migrou so recebe pelo LID (telefone volta erro 463)."""

	def _pessoa(self, telefone='21971347985', lid=''):
		return PrimeiroContato.objects.create(
			nome='Jonatas Simoes',
			telefone_whatsapp=telefone,
			whatsapp_lid=lid,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.OUTRO,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.PARTICIPAR_DE_ALGO,
			origem_cadastro=PrimeiroContato.OrigemCadastroChoices.AUTO_CADASTRO,
			status=PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO,
		)

	def _entrada_lid(self, texto='oi'):
		"""Payload real de quem ja migrou: remoteJid e o LID, o telefone vem no remoteJidAlt."""
		return {
			'event': 'messages.upsert',
			'instance': 'pibvp-producao',
			'data': {
				'key': {
					'id': '3BB44343A9DB6D0DE6AE',
					'fromMe': False,
					'remoteJid': '48722243260432@lid',
					'remoteJidAlt': '5521971347985@s.whatsapp.net',
					'addressingMode': 'lid',
				},
				'pushName': 'Jonatas Simoes',
				'message': {'conversation': texto},
			},
		}

	def _postar(self, payload):
		return self.client.post(
			reverse('mensagens-webhook-evolution'),
			data=json.dumps(payload),
			content_type='application/json',
			HTTP_X_EVOLUTION_WEBHOOK_SECRET='segredo-test',
		)

	@override_settings(EVOLUTION_WEBHOOK_SECRET='segredo-test', DEBUG=False)
	def test_entrada_por_lid_reconhece_pessoa_pelo_telefone_alternativo(self):
		pessoa = self._pessoa()

		resp = self._postar(self._entrada_lid())

		self.assertEqual(resp.status_code, 200)
		# Sem tratar o LID, o '48722243260432' viraria telefone e criaria uma 2a pessoa.
		self.assertEqual(PrimeiroContato.objects.count(), 1)
		pessoa.refresh_from_db()
		self.assertEqual(pessoa.whatsapp_lid, '48722243260432@lid')

	@override_settings(EVOLUTION_WEBHOOK_SECRET='segredo-test', DEBUG=False)
	def test_entrada_por_lid_sem_telefone_nao_cria_pessoa_fantasma(self):
		payload = self._entrada_lid()
		payload['data']['key'].pop('remoteJidAlt')

		resp = self._postar(payload)

		self.assertEqual(resp.status_code, 200)
		self.assertEqual(PrimeiroContato.objects.count(), 0)

	@override_settings(EVOLUTION_WEBHOOK_SECRET='segredo-test', DEBUG=False)
	def test_entrada_por_lid_encontra_pessoa_pelo_lid_ja_aprendido(self):
		pessoa = self._pessoa(lid='48722243260432@lid')
		payload = self._entrada_lid()
		payload['data']['key'].pop('remoteJidAlt')

		resp = self._postar(payload)

		self.assertEqual(resp.status_code, 200)
		self.assertEqual(PrimeiroContato.objects.count(), 1)
		self.assertEqual(
			MensagemContato.objects.filter(
				pessoa=pessoa, direcao=MensagemContato.DirecaoChoices.ENTRADA
			).count(),
			1,
		)

	def test_envio_usa_o_lid_quando_conhecido(self):
		pessoa = self._pessoa(lid='48722243260432@lid')
		msg = MensagemContato.objects.create(
			pessoa=pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='ola',
		)
		capturado = {}

		def fake_send(*, to_phone, text, delay_ms=None, lid=''):
			capturado['lid'] = lid
			return {'sid': 'X', 'status': 'PENDING', 'to': to_phone, 'raw': {}}

		with override_settings(WHATSAPP_PROVIDER='evolution'):
			with patch('apps.acolhimento.evolution_service.send_whatsapp_text', side_effect=fake_send):
				whatsapp_gateway.enviar(msg, '+5521971347985')

		self.assertEqual(capturado['lid'], '48722243260432@lid')

	def test_payload_endereca_o_lid_em_vez_do_telefone(self):
		with patch('apps.acolhimento.evolution_service._post') as post:
			post.return_value = (201, {'key': {'id': 'ABC'}, 'status': 'PENDING'})
			resultado = evolution_service.send_whatsapp_text(
				to_phone='+5521971347985', text='ola', lid='48722243260432@lid'
			)

		self.assertEqual(post.call_args.args[1]['number'], '48722243260432@lid')
		self.assertEqual(resultado['enderecamento'], 'lid')

	def test_sem_lid_continua_enviando_pelo_telefone(self):
		with patch('apps.acolhimento.evolution_service._post') as post:
			post.return_value = (201, {'key': {'id': 'ABC'}, 'status': 'PENDING'})
			resultado = evolution_service.send_whatsapp_text(to_phone='+5521971347985', text='ola')

		self.assertEqual(post.call_args.args[1]['number'], '5521971347985')
		self.assertEqual(resultado['enderecamento'], 'telefone')


class WhatsAppSaudeTests(TestCase):
	"""Disjuntor: uma sequencia de falhas desliga o disparo automatico."""

	def _pessoa(self):
		return PrimeiroContato.objects.create(
			nome='Contato',
			telefone_whatsapp='21999990000',
			como_conheceu=PrimeiroContato.ComoConheceuChoices.OUTRO,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.PARTICIPAR_DE_ALGO,
			origem_cadastro=PrimeiroContato.OrigemCadastroChoices.AUTO_CADASTRO,
			status=PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO,
		)

	def _saidas(self, quantidade, status):
		pessoa = self._pessoa()
		for _ in range(quantidade):
			MensagemContato.objects.create(
				pessoa=pessoa,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				status_fila=status,
				conteudo='x',
			)

	def test_desliga_auto_apos_falhas_consecutivas(self):
		cfg = ConfiguracaoProcessamentoFila.carregar()
		cfg.auto_ativo = True
		cfg.save(update_fields=['auto_ativo'])
		self._saidas(whatsapp_saude.LIMITE_FALHAS_CONSECUTIVAS, MensagemContato.StatusFilaChoices.FALHA)

		self.assertTrue(whatsapp_saude.avaliar_e_pausar_envio())
		cfg.refresh_from_db()
		self.assertFalse(cfg.auto_ativo)
		# Segunda chamada nao repete o aviso: o disjuntor ja esta aberto.
		self.assertFalse(whatsapp_saude.avaliar_e_pausar_envio())

	def test_nao_desliga_se_houve_envio_bem_sucedido_no_meio(self):
		cfg = ConfiguracaoProcessamentoFila.carregar()
		cfg.auto_ativo = True
		cfg.save(update_fields=['auto_ativo'])
		self._saidas(whatsapp_saude.LIMITE_FALHAS_CONSECUTIVAS - 1, MensagemContato.StatusFilaChoices.FALHA)
		self._saidas(1, MensagemContato.StatusFilaChoices.ENVIADA)

		self.assertFalse(whatsapp_saude.avaliar_e_pausar_envio())
		cfg.refresh_from_db()
		self.assertTrue(cfg.auto_ativo)


class AtendimentoBotTests(TestCase):
	"""Bot de menu do atendimento automatico (WhatsApp)."""

	def _pessoa(self, telefone='11970002222'):
		return PrimeiroContato.objects.create(
			nome='Visitante Bot',
			telefone_whatsapp=telefone,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.OUTRO,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.PARTICIPAR_DE_ALGO,
			origem_cadastro=PrimeiroContato.OrigemCadastroChoices.AUTO_CADASTRO,
			status=PrimeiroContato.StatusAcolhimento.PRIMEIRO_CONTATO,
		)

	def _saidas(self, pessoa):
		return MensagemContato.objects.filter(
			pessoa=pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA
		)

	def test_encontrar_opcao_por_numero_e_palavra(self):
		opcoes = atendimento_bot.opcoes_ativas()
		self.assertEqual(len(opcoes), 2)  # semeadas pela migration 0020
		self.assertEqual(atendimento_bot.encontrar_opcao('1', opcoes), opcoes[0])
		self.assertEqual(atendimento_bot.encontrar_opcao('quero o horario', opcoes), opcoes[1])
		self.assertIsNone(atendimento_bot.encontrar_opcao('xyzabc', opcoes))

	def test_bot_desligado_nao_responde(self):
		cfg = ConfiguracaoAtendimentoBot.carregar()
		cfg.ativo = False
		cfg.save()
		pessoa = self._pessoa()
		self.assertFalse(atendimento_bot.processar_entrada(pessoa, 'oi'))
		self.assertEqual(self._saidas(pessoa).count(), 0)

	def test_bot_saudacao_na_primeira_mensagem(self):
		cfg = ConfiguracaoAtendimentoBot.carregar()
		cfg.ativo = True
		cfg.save()
		pessoa = self._pessoa()
		self.assertTrue(atendimento_bot.processar_entrada(pessoa, 'oi'))
		pessoa.refresh_from_db()
		self.assertEqual(self._saidas(pessoa).count(), 1)
		self.assertIn('Falar com alguem', self._saidas(pessoa).first().conteudo)
		self.assertEqual(pessoa.bot_etapa, PrimeiroContato.BotEtapaChoices.MENU)
		self.assertEqual(pessoa.status, PrimeiroContato.StatusAcolhimento.ROBO)

	def test_bot_transfere_para_humano(self):
		cfg = ConfiguracaoAtendimentoBot.carregar()
		cfg.ativo = True
		cfg.save()
		pessoa = self._pessoa()
		atendimento_bot.processar_entrada(pessoa, 'oi')   # saudacao + menu
		pessoa.refresh_from_db()
		atendimento_bot.processar_entrada(pessoa, '1')    # opcao 1 = Falar com alguem (transferir)
		pessoa.refresh_from_db()
		self.assertEqual(pessoa.status, PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO)
		self.assertEqual(pessoa.bot_etapa, PrimeiroContato.BotEtapaChoices.INATIVO)
		self.assertFalse(atendimento_bot.processar_entrada(pessoa, 'oi de novo'))

	def test_bot_nao_intervem_com_aprovado(self):
		# Senao o menu automatico iria para quem ja foi aprovado e o status voltaria a Visitante.
		cfg = ConfiguracaoAtendimentoBot.carregar()
		cfg.ativo = True
		cfg.save()
		pessoa = self._pessoa()
		pessoa.status = PrimeiroContato.StatusAcolhimento.APROVADO
		pessoa.save(update_fields=['status'])

		self.assertFalse(atendimento_bot.processar_entrada(pessoa, 'oi'))

		pessoa.refresh_from_db()
		self.assertEqual(pessoa.status, PrimeiroContato.StatusAcolhimento.APROVADO)
		self.assertEqual(self._saidas(pessoa).count(), 0)

	@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
	def test_pagina_config_superusuario_e_403(self):
		User = get_user_model()
		User.objects.create_user('bot_super', password='x', is_superuser=True, is_staff=True)
		User.objects.create_user('bot_comum', password='x')
		url = reverse('configuracao-atendimento')

		self.client.login(username='bot_super', password='x')
		self.assertEqual(self.client.get(url).status_code, 200)

		self.client.logout()
		self.client.login(username='bot_comum', password='x')
		self.assertEqual(self.client.get(url).status_code, 403)


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class ResponsavelAtualTests(TestCase):
	def setUp(self):
		User = get_user_model()
		self.staff = User.objects.create_user(username='staff_resp', password='x', is_staff=True, first_name='Ana')
		self.comum = User.objects.create_user(username='comum_resp', password='x', is_staff=False, first_name='Bia')
		# Responsavel so pode ser quem tem o perfil de mensagens (ou de pastor).
		self.comum.user_permissions.add(Permission.objects.get(codename='pode_conversar_pessoas'))
		self.pessoa = PrimeiroContato.objects.create(
			nome='Contato Um',
			telefone_whatsapp='31955550001',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)

	def test_staff_associa_responsavel(self):
		self.client.force_login(self.staff)
		resp = self.client.post(
			reverse('pessoas-responsavel', args=[self.pessoa.pk]),
			{'responsavel_atual': self.comum.pk},
		)
		self.assertEqual(resp.status_code, 302)
		self.pessoa.refresh_from_db()
		self.assertEqual(self.pessoa.responsavel_atual, self.comum)
		self.assertTrue(
			self.pessoa.interacoes.filter(descricao__icontains='Responsavel alterado').exists()
		)

	def test_staff_remove_responsavel(self):
		self.pessoa.responsavel_atual = self.comum
		self.pessoa.save(update_fields=['responsavel_atual'])
		self.client.force_login(self.staff)
		resp = self.client.post(
			reverse('pessoas-responsavel', args=[self.pessoa.pk]),
			{'responsavel_atual': ''},
		)
		self.assertEqual(resp.status_code, 302)
		self.pessoa.refresh_from_db()
		self.assertIsNone(self.pessoa.responsavel_atual)

	def test_usuario_comum_nao_pode_alterar_responsavel(self):
		self.client.force_login(self.comum)
		resp = self.client.post(
			reverse('pessoas-responsavel', args=[self.pessoa.pk]),
			{'responsavel_atual': self.comum.pk},
		)
		self.assertEqual(resp.status_code, 403)
		self.pessoa.refresh_from_db()
		self.assertIsNone(self.pessoa.responsavel_atual)

	def test_detalhe_mostra_form_apenas_para_staff(self):
		self.client.force_login(self.staff)
		resp = self.client.get(reverse('pessoas-detalhe', args=[self.pessoa.pk]))
		self.assertContains(resp, 'Responsavel atual')
		self.assertContains(resp, 'Associar / trocar responsavel')

		PrimeiroContato.objects.filter(pk=self.pessoa.pk).update(responsavel_atual=self.comum)
		self.client.force_login(self.comum)
		resp = self.client.get(reverse('pessoas-detalhe', args=[self.pessoa.pk]))
		self.assertContains(resp, 'Responsavel atual')
		self.assertNotContains(resp, 'Associar / trocar responsavel')

	def test_filtro_meus_contatos(self):
		PrimeiroContato.objects.create(
			nome='Minha Pessoa',
			telefone_whatsapp='31955550002',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			responsavel_atual=self.comum,
		)
		self.client.force_login(self.comum)
		resp = self.client.get(reverse('pessoas-lista'), {'meus': '1'})
		self.assertEqual(resp.status_code, 200)
		nomes = [p.nome for p in resp.context['pessoas']]
		self.assertIn('Minha Pessoa', nomes)
		self.assertNotIn('Contato Um', nomes)


class FilaConfiabilidadeTests(TestCase):
	"""Sprint 2: claim atomico da fila + recuperacao de execucoes presas."""

	def setUp(self):
		self.user = get_user_model().objects.create_user(username='fila', password='x', is_staff=True)
		self.pessoa = PrimeiroContato.objects.create(
			nome='Visitante',
			telefone_whatsapp='31955554444',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=PrimeiroContato.StatusAcolhimento.ROBO,
			iniciou_interacao=False,
		)

	def _msg_pendente(self, **extra):
		return MensagemContato.objects.create(
			pessoa=self.pessoa,
			criado_por=self.user,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='Ola',
			**extra,
		)

	def test_reivindicar_mensagem_pendente_assume_e_incrementa(self):
		from apps.acolhimento.fila_processor import _reivindicar_mensagem
		msg = self._msg_pendente()
		self.assertTrue(_reivindicar_mensagem(msg))
		msg.refresh_from_db()
		self.assertEqual(msg.status_fila, MensagemContato.StatusFilaChoices.PROCESSANDO)
		self.assertEqual(msg.tentativas_envio, 1)

	def test_reivindicar_mensagem_ja_assumida_retorna_false(self):
		from apps.acolhimento.fila_processor import _reivindicar_mensagem
		msg = self._msg_pendente()
		# Outro worker ja assumiu (PENDENTE -> PROCESSANDO) direto no banco.
		MensagemContato.objects.filter(pk=msg.pk).update(
			status_fila=MensagemContato.StatusFilaChoices.PROCESSANDO
		)
		self.assertFalse(_reivindicar_mensagem(msg))
		msg.refresh_from_db()
		self.assertEqual(msg.tentativas_envio, 0)

	def test_processador_envia_uma_vez_reivindicando_antes(self):
		# Mensagem de opt-in (nao bloqueada) chega ao envio; o gateway e mockado.
		msg = self._msg_pendente(metadata_envio={'tipo_template': 'primeiro_contato_opt_in'})
		envelope = {
			'provider': 'twilio',
			'status_fila': MensagemContato.StatusFilaChoices.ENVIADA,
			'enviada_em': timezone.now(),
			'referencia_externa': 'SMFAKE',
			'status_label': 'sent',
			'metadata_key': 'twilio',
			'metadata_value': {'sid': 'SMFAKE'},
		}
		with patch('apps.acolhimento.whatsapp_gateway.enviar', return_value=envelope) as mock_enviar:
			resultado = processar_fila_mensagens(limit=5)
		mock_enviar.assert_called_once()
		msg.refresh_from_db()
		self.assertEqual(resultado['sucesso'], 1)
		self.assertEqual(msg.status_fila, MensagemContato.StatusFilaChoices.ENVIADA)
		self.assertEqual(msg.tentativas_envio, 1)

	def test_processador_nao_envia_quando_perde_a_corrida(self):
		# Se o claim falhar (outro worker assumiu), nao chama o gateway.
		self._msg_pendente(metadata_envio={'tipo_template': 'primeiro_contato_opt_in'})
		with patch('apps.acolhimento.fila_processor._reivindicar_mensagem', return_value=False):
			with patch('apps.acolhimento.whatsapp_gateway.enviar') as mock_enviar:
				resultado = processar_fila_mensagens(limit=5)
		mock_enviar.assert_not_called()
		self.assertEqual(resultado['sucesso'], 0)

	def test_recuperar_execucoes_presas_marca_interrompida(self):
		from apps.acolhimento import fila_auto
		from apps.acolhimento.models import ExecucaoProcessamentoFila
		execucao = ExecucaoProcessamentoFila.objects.create(
			status=ExecucaoProcessamentoFila.StatusExecucaoChoices.EXECUTANDO,
			limite=10,
		)
		# Simula falta de progresso: atualizado_em antigo (auto_now impede via create).
		ExecucaoProcessamentoFila.objects.filter(pk=execucao.pk).update(
			atualizado_em=timezone.now() - timedelta(minutes=30)
		)
		recuperadas = fila_auto.recuperar_execucoes_presas(timeout_minutos=15)
		execucao.refresh_from_db()
		self.assertEqual(recuperadas, 1)
		self.assertEqual(execucao.status, ExecucaoProcessamentoFila.StatusExecucaoChoices.INTERROMPIDA)
		self.assertIsNotNone(execucao.finalizado_em)

	def test_recuperar_ignora_execucao_com_progresso_recente(self):
		from apps.acolhimento import fila_auto
		from apps.acolhimento.models import ExecucaoProcessamentoFila
		execucao = ExecucaoProcessamentoFila.objects.create(
			status=ExecucaoProcessamentoFila.StatusExecucaoChoices.EXECUTANDO,
			limite=10,
		)
		recuperadas = fila_auto.recuperar_execucoes_presas(timeout_minutos=15)
		execucao.refresh_from_db()
		self.assertEqual(recuperadas, 0)
		self.assertEqual(execucao.status, ExecucaoProcessamentoFila.StatusExecucaoChoices.EXECUTANDO)


def _pessoa(nome='Maria', telefone='31999990000', **extra):
	return PrimeiroContato.objects.create(
		nome=nome,
		telefone_whatsapp=telefone,
		primeira_vez=True,
		como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
		o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		**extra,
	)


class VariacaoMensagemTests(TestCase):
	"""Variacao automatica do texto (anti-bloqueio): sem duas mensagens byte a byte iguais."""

	def test_substitui_nome_e_remove_placeholder(self):
		texto = mensagem_variacao.variar_texto('Ola {nome}!', nome='Maria', seed=1, hora=10)
		self.assertIn('Maria', texto)
		self.assertNotIn('{nome}', texto)

	def test_sem_nome_usa_fallback(self):
		texto = mensagem_variacao.variar_texto('Ola {nome}!', nome='', seed=1, hora=10)
		self.assertIn('amigo(a)', texto)

	def test_deterministico_por_seed(self):
		base = 'Ola {nome}! Podemos conversar?'
		a = mensagem_variacao.variar_texto(base, nome='Ana', seed=42, hora=9)
		b = mensagem_variacao.variar_texto(base, nome='Ana', seed=42, hora=9)
		self.assertEqual(a, b)

	def test_seeds_diferentes_geram_variacoes(self):
		base = 'Ola {nome}! Podemos conversar?'
		variantes = {
			mensagem_variacao.variar_texto(base, nome='amigo(a)', seed=s, hora=9)
			for s in range(30)
		}
		self.assertGreater(len(variantes), 1)

	def test_saudacao_inicial_varia(self):
		saudacoes = {
			mensagem_variacao.variar_texto('Ola {nome}!', nome='Jo', seed=s, hora=9).split()[0]
			for s in range(30)
		}
		self.assertGreater(len(saudacoes), 1)


class EscalonamentoAgendamentoTests(TestCase):
	"""Staggering: o disparo em massa distribui `agendada_para` no tempo."""

	def setUp(self):
		self.pessoa = _pessoa(telefone='31999990001')
		cfg = ConfiguracaoProcessamentoFila.carregar()
		cfg.intervalo_min_seg = 120
		cfg.intervalo_max_seg = 120
		cfg.janela_envio_inicio = 0
		cfg.janela_envio_fim = 24
		cfg.save()

	def test_agendamento_crescente_e_espacado(self):
		msgs = [
			MensagemContato(
				pessoa=self.pessoa,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				conteudo=f'msg {i}',
			)
			for i in range(5)
		]
		fila_auto.escalonar_agendamento(msgs)
		tempos = [m.agendada_para for m in msgs]
		self.assertTrue(all(t is not None for t in tempos))
		for anterior, atual in zip(tempos, tempos[1:]):
			self.assertEqual((atual - anterior).total_seconds(), 120)


@override_settings(WHATSAPP_PROVIDER='evolution')
class FilaVencidasTests(TestCase):
	"""O processador so seleciona mensagens ja vencidas (agendada_para nulo ou <= agora)."""

	def setUp(self):
		self.pessoa = _pessoa(telefone='31988887777')

	def _msg(self, agendada_para):
		return MensagemContato.objects.create(
			pessoa=self.pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='oi',
			agendada_para=agendada_para,
		)

	def test_so_seleciona_vencidas(self):
		agora = timezone.now()
		self._msg(agora - timedelta(minutes=1))  # vencida
		self._msg(agora + timedelta(hours=2))    # futura (nao deve entrar)
		self._msg(None)                          # sem agendamento = imediata
		resultado = processar_fila_mensagens(dry_run=True)
		self.assertEqual(resultado['total_selecionado'], 2)


@override_settings(WHATSAPP_PROVIDER='evolution')
class TetoDiarioTests(TestCase):
	"""Teto diario interrompe a rodada ao atingir o limite (warm-up de numero novo)."""

	def setUp(self):
		self.pessoa = _pessoa(telefone='31977776666')
		cfg = ConfiguracaoProcessamentoFila.carregar()
		cfg.teto_diario = 1
		cfg.save()

	def test_para_ao_atingir_teto(self):
		for _ in range(3):
			MensagemContato.objects.create(
				pessoa=self.pessoa,
				canal=MensagemContato.CanalChoices.WHATSAPP,
				direcao=MensagemContato.DirecaoChoices.SAIDA,
				status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
				conteudo='oi',
			)
		envelope = {
			'provider': 'evolution',
			'status_fila': MensagemContato.StatusFilaChoices.ENVIADA,
			'enviada_em': timezone.now(),
			'referencia_externa': 'ref-1',
			'status_label': 'PENDING',
			'metadata_key': 'evolution',
			'metadata_value': {'sid': 'ref-1'},
		}
		with patch('apps.acolhimento.fila_processor.gateway.enviar', return_value=envelope):
			resultado = processar_fila_mensagens()
		self.assertEqual(resultado['sucesso'], 1)
		self.assertEqual(
			MensagemContato.objects.filter(status_fila=MensagemContato.StatusFilaChoices.ENVIADA).count(),
			1,
		)
		self.assertEqual(
			MensagemContato.objects.filter(status_fila=MensagemContato.StatusFilaChoices.PENDENTE).count(),
			2,
		)


class EvolutionDelayPayloadTests(TestCase):
	"""O envio pela Evolution inclui `delay` (mostra 'digitando...') quando informado."""

	def test_inclui_delay_no_payload(self):
		capturado = {}

		def fake_post(path, payload, timeout=None):
			capturado['payload'] = payload
			return 201, {'key': {'id': 'MSG123'}, 'status': 'PENDING'}

		with patch('apps.acolhimento.evolution_service._post', side_effect=fake_post):
			evolution_service.send_whatsapp_text(to_phone='5531999998888', text='oi', delay_ms=1500)
		self.assertEqual(capturado['payload'].get('delay'), 1500)
		self.assertIn('number', capturado['payload'])
		self.assertEqual(capturado['payload'].get('text'), 'oi')

	def test_sem_delay_quando_nulo(self):
		capturado = {}

		def fake_post(path, payload, timeout=None):
			capturado['payload'] = payload
			return 201, {'key': {'id': 'MSG123'}}

		with patch('apps.acolhimento.evolution_service._post', side_effect=fake_post):
			evolution_service.send_whatsapp_text(to_phone='5531999998888', text='oi', delay_ms=None)
		self.assertNotIn('delay', capturado['payload'])


@override_settings(WHATSAPP_PROVIDER='evolution')
class GatewayEvolutionEnvioTests(TestCase):
	"""Integracao: o envio opt-in varia o texto e repassa o delay de 'digitando...'."""

	def test_envio_opt_in_varia_texto_e_passa_delay(self):
		pessoa = _pessoa(nome='Bruna', telefone='31999991111')
		msg = MensagemContato.objects.create(
			pessoa=pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.SAIDA,
			status_fila=MensagemContato.StatusFilaChoices.PENDENTE,
			conteudo='x',
			metadata_envio={
				'tipo_template': 'primeiro_contato_opt_in',
				'evolution_texto': 'Ola {nome}! Podemos conversar?',
			},
		)
		capturado = {}

		def fake_send(*, to_phone, text, delay_ms=None, lid=''):
			capturado['text'] = text
			capturado['delay_ms'] = delay_ms
			capturado['lid'] = lid
			return {'sid': 'X', 'status': 'PENDING', 'to': to_phone, 'raw': {}}

		with patch('apps.acolhimento.evolution_service.send_whatsapp_text', side_effect=fake_send):
			envelope = whatsapp_gateway.enviar(msg, '5531999991111')
		self.assertIn('Bruna', capturado['text'])
		self.assertNotIn('{nome}', capturado['text'])
		self.assertGreater(capturado['delay_ms'], 0)
		self.assertEqual(envelope['status_fila'], MensagemContato.StatusFilaChoices.ENVIADA)


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class AguardandoRespostaTests(TestCase):
	"""Tela "Aguardando resposta": quem mandou mensagem e ainda espera a equipe."""

	def setUp(self):
		usuarios = get_user_model()
		self.equipe = usuarios.objects.create_user(
			'equipe_aguardando', password='x', is_staff=True, first_name='Ana', last_name='Souza',
		)
		self.voluntario = usuarios.objects.create_user('voluntario_aguardando', password='x')
		self.url = reverse('aguardando-resposta')
		self.agora = timezone.now()

	def _pessoa(self, nome, telefone, **extra):
		dados = {
			'primeira_vez': True,
			'como_conheceu': PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			'o_que_busca': PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			'status': PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO,
		}
		dados.update(extra)
		return PrimeiroContato.objects.create(nome=nome, telefone_whatsapp=telefone, **dados)

	def _cadastrada_ha(self, pessoa, dias):
		PrimeiroContato.objects.filter(pk=pessoa.pk).update(
			data_primeiro_contato=timezone.localdate() - timedelta(days=dias)
		)

	def _mensagem(self, pessoa, minutos_atras, direcao, **extra):
		mensagem = MensagemContato.objects.create(
			pessoa=pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=direcao,
			status_fila=extra.pop('status_fila', MensagemContato.StatusFilaChoices.ENVIADA),
			conteudo=extra.pop('conteudo', 'oi'),
			**extra,
		)
		# enfileirada_em e auto_now_add: ajusta depois para montar a linha do tempo.
		MensagemContato.objects.filter(pk=mensagem.pk).update(
			enfileirada_em=self.agora - timedelta(minutes=minutos_atras)
		)
		return mensagem

	def _entrada(self, pessoa, minutos_atras, conteudo='oi'):
		return self._mensagem(pessoa, minutos_atras, MensagemContato.DirecaoChoices.ENTRADA, conteudo=conteudo)

	def _resposta(self, pessoa, minutos_atras, **extra):
		extra.setdefault('criado_por', self.equipe)
		return self._mensagem(pessoa, minutos_atras, MensagemContato.DirecaoChoices.SAIDA, **extra)

	def _aguardando(self, **params):
		self.client.force_login(self.equipe)
		resp = self.client.get(self.url, params)
		self.assertEqual(resp.status_code, 200)
		return resp

	def _nomes(self, resp):
		return [pessoa.nome for pessoa in resp.context['pessoas']]

	def test_varias_mensagens_da_pessoa_aparecem_uma_vez(self):
		maria = self._pessoa('Maria', '31911110001')
		self._entrada(maria, 30, 'Oi')
		self._entrada(maria, 20, 'Tudo bem?')
		self._entrada(maria, 10, 'Qual o horario do culto?')

		resp = self._aguardando()

		self.assertEqual(self._nomes(resp), ['Maria'])
		pessoa = resp.context['pessoas'][0]
		self.assertEqual(pessoa.qtd_aguardando, 3)
		self.assertEqual(pessoa.ultima_mensagem, 'Qual o horario do culto?')
		self.assertContains(resp, '3 mensagens sem resposta')

	def test_sai_da_lista_quando_a_equipe_responde_e_volta_com_nova_mensagem(self):
		maria = self._pessoa('Maria', '31911110001')
		self._entrada(maria, 30, 'Oi')
		self._resposta(maria, 20)

		self.assertEqual(self._nomes(self._aguardando()), [])
		self.assertEqual(self._nomes(self._aguardando(aba='respondidas')), ['Maria'])

		self._entrada(maria, 5, 'Obrigada! E o endereco?')
		pessoa = self._aguardando().context['pessoas'][0]
		# So conta o que chegou depois da resposta.
		self.assertEqual(pessoa.qtd_aguardando, 1)
		self.assertEqual(pessoa.ultima_mensagem, 'Obrigada! E o endereco?')

	def test_robo_envios_em_lote_e_falha_nao_contam_como_resposta(self):
		maria = self._pessoa('Maria', '31911110001')
		self._entrada(maria, 30)
		self._resposta(maria, 25, criado_por=None, metadata_envio={'origem': 'bot_atendimento'})
		self._resposta(maria, 24, metadata_envio={'origem': ORIGEM_DISPARO_MASSA})
		self._resposta(maria, 23, metadata_envio={'tipo_template': 'marketing_massa'})
		self._resposta(maria, 22, metadata_envio={'tipo_template': TemplateWhatsapp.Tipo.PRIMEIRO_CONTATO})
		self._resposta(maria, 21, status_fila=MensagemContato.StatusFilaChoices.FALHA)

		self.assertEqual(self._nomes(self._aguardando()), ['Maria'])

		# Template de continuacao mandado por alguem da equipe vale como resposta.
		self._resposta(maria, 10, metadata_envio={'tipo_template': TemplateWhatsapp.Tipo.CONTINUAR})
		self.assertEqual(self._nomes(self._aguardando()), [])

	def test_mostra_responsavel_pessoa_nova_e_link_para_a_pessoa(self):
		nova = self._pessoa('Nova Pessoa', '31911110001', responsavel_atual=self.equipe)
		conhecida = self._pessoa('Pessoa Conhecida', '31911110002')
		self._cadastrada_ha(conhecida, DIAS_PESSOA_NOVA + 1)
		self._entrada(nova, 10)
		self._entrada(conhecida, 5)

		resp = self._aguardando()

		pessoas = {pessoa.nome: pessoa for pessoa in resp.context['pessoas']}
		self.assertTrue(pessoas['Nova Pessoa'].eh_nova)
		self.assertFalse(pessoas['Pessoa Conhecida'].eh_nova)
		self.assertContains(resp, '>Pessoa nova</span>', count=1)
		self.assertContains(resp, 'Responsável: <strong>Ana Souza</strong>')
		self.assertContains(resp, '<span>Sem responsável</span>')
		self.assertContains(resp, reverse('pessoas-detalhe', args=[nova.pk]))

	def test_filtros_e_atalhos(self):
		minha = self._pessoa('Minha', '31911110001', responsavel_atual=self.equipe)
		sem_dono = self._pessoa('Sem Dono', '31911110002')
		membro = self._pessoa(
			'Membro Antigo',
			'31911110003',
			status=PrimeiroContato.StatusAcolhimento.MEMBRO,
			responsavel_atual=self.voluntario,
		)
		self._cadastrada_ha(membro, 400)
		for minutos, pessoa in enumerate([minha, sem_dono, membro], start=1):
			self._entrada(pessoa, minutos)

		self.assertEqual(self._nomes(self._aguardando(responsavel='meus')), ['Minha'])
		self.assertEqual(self._nomes(self._aguardando(responsavel='sem')), ['Sem Dono'])
		self.assertEqual(self._nomes(self._aguardando(responsavel=str(self.voluntario.pk))), ['Membro Antigo'])
		self.assertEqual(self._nomes(self._aguardando(nova='sim')), ['Minha', 'Sem Dono'])
		self.assertEqual(self._nomes(self._aguardando(nova='nao')), ['Membro Antigo'])
		self.assertEqual(self._nomes(self._aguardando(status=PrimeiroContato.StatusAcolhimento.MEMBRO)), ['Membro Antigo'])
		self.assertEqual(self._nomes(self._aguardando(q='sem d')), ['Sem Dono'])
		self.assertEqual(self._nomes(self._aguardando(q='10003')), ['Membro Antigo'])

		# Os atalhos do topo retratam a fila inteira, mesmo com filtro aplicado.
		resumo = self._aguardando(responsavel='meus').context['resumo']
		self.assertEqual(resumo, {'total': 3, 'sem_responsavel': 1, 'novas': 2, 'meus': 1})

	def test_ordem_por_mensagem_recente_ou_por_tempo_de_espera(self):
		recente = self._pessoa('Recente', '31911110001')
		espera_longa = self._pessoa('Espera Longa', '31911110002')
		voltou = self._pessoa('Voltou a Escrever', '31911110003')
		self._entrada(recente, 60)
		self._entrada(espera_longa, 60 * 30)
		# Falou ha 5h, foi respondida e escreveu de novo ha 30 min: a espera conta dos 30 min.
		self._entrada(voltou, 300)
		self._resposta(voltou, 240)
		self._entrada(voltou, 30)

		resp = self._aguardando()
		self.assertEqual(self._nomes(resp), ['Voltou a Escrever', 'Recente', 'Espera Longa'])
		self.assertContains(resp, 'aguardando-card is-atrasada', count=1)

		self.assertEqual(
			self._nomes(self._aguardando(ordem='espera')),
			['Espera Longa', 'Recente', 'Voltou a Escrever'],
		)

	def test_aba_respondidas_mostra_quem_respondeu_nos_ultimos_dias(self):
		maria = self._pessoa('Maria', '31911110001')
		self._entrada(maria, 30)
		self._resposta(maria, 20)
		joao = self._pessoa('Joao', '31911110002')
		self._entrada(joao, 60 * 24 * 10)
		self._resposta(joao, 60 * 24 * 9)

		resp = self._aguardando(aba='respondidas')

		self.assertEqual(self._nomes(resp), ['Maria'])
		self.assertContains(resp, 'Respondida por <strong>Ana Souza</strong>')

	def test_todos_logados_veem_a_lista_mas_o_texto_so_com_permissao(self):
		maria = self._pessoa('Maria', '31911110001', responsavel_atual=self.voluntario)
		self._entrada(maria, 10, 'Mensagem pessoal da Maria')

		self.client.force_login(self.voluntario)
		resp = self.client.get(self.url)
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, reverse('pessoas-detalhe', args=[maria.pk]))
		self.assertNotContains(resp, 'Mensagem pessoal da Maria')
		self.assertNotContains(resp, reverse('pessoas-mensagens', args=[maria.pk]))

		resp = self._aguardando()
		self.assertContains(resp, 'Mensagem pessoal da Maria')
		self.assertContains(resp, reverse('pessoas-mensagens', args=[maria.pk]))

	def test_exige_login(self):
		resp = self.client.get(self.url)
		self.assertEqual(resp.status_code, 302)
		self.assertIn('/login/', resp['Location'])

	def test_acesso_fica_na_tela_de_pessoas_e_nao_no_menu(self):
		# Botao ao lado de "Relatorios" (que e so de admin), mas visivel para todos.
		self.client.force_login(self.voluntario)
		resp = self.client.get(reverse('pessoas-lista'))
		self.assertContains(resp, f'href="{self.url}"', count=1)
		self.assertNotContains(resp, reverse('pessoas-relatorios'))

		# Sem item proprio no menu: na tela, quem fica destacado e "Pessoas".
		conteudo = self._aguardando().content.decode()
		self.assertEqual(conteudo.count('class="nav-link active"'), 1)
		ativo = conteudo.index('class="nav-link active"')
		self.assertIn('Pessoas', conteudo[ativo:ativo + 80])

	def test_disparo_em_massa_livre_nao_conta_como_resposta(self):
		maria = self._pessoa('Maria', '31911110001', iniciou_interacao=True)
		self._entrada(maria, 10)
		self.client.force_login(self.equipe)

		resp = self.client.post(
			reverse('mensagens-disparo-massa'),
			{'modo': 'livre', 'conteudo': 'Culto hoje as 19h', 'pessoas': [maria.pk]},
		)

		self.assertEqual(resp.status_code, 302)
		saida = MensagemContato.objects.get(pessoa=maria, direcao=MensagemContato.DirecaoChoices.SAIDA)
		self.assertEqual(saida.metadata_envio.get('origem'), ORIGEM_DISPARO_MASSA)
		self.assertEqual(self._nomes(self._aguardando()), ['Maria'])

	def test_tempo_de_espera_curto_para_o_card(self):
		agora = timezone.now()
		self.assertEqual(tempo_espera(agora - timedelta(seconds=20), agora), 'agora')
		self.assertEqual(tempo_espera(agora - timedelta(minutes=5), agora), 'há 5\xa0minutos')
		self.assertEqual(tempo_espera(agora - timedelta(hours=26), agora), 'há 1\xa0dia')


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class FilaMensagensNaoLidasTests(TestCase):
	"""Fila de mensagens: filtro "Não lidas" e cards do topo funcionando como filtros."""

	def setUp(self):
		self.equipe = get_user_model().objects.create_user('equipe_fila_nao_lidas', password='x', is_staff=True)
		self.client.force_login(self.equipe)
		self.url = reverse('mensagens-fila')
		self.maria = self._pessoa('Maria', '31922220001')
		self.joao = self._pessoa('Joao', '31922220002')

		entrada = MensagemContato.DirecaoChoices.ENTRADA
		saida = MensagemContato.DirecaoChoices.SAIDA
		self.maria_nao_lida = self._mensagem(self.maria, entrada, 'Qual o horario do culto?')
		self.maria_falha = self._mensagem(
			self.maria, saida, 'Lembrete do culto', status_fila=MensagemContato.StatusFilaChoices.FALHA,
		)
		self._mensagem(self.maria, saida, 'Bem-vinda!')
		self.joao_nao_lida = self._mensagem(self.joao, entrada, 'Posso levar meu filho?')
		self.joao_lida = self._mensagem(self.joao, entrada, 'Obrigado!', visualizada_equipe_em=timezone.now())

	def _pessoa(self, nome, telefone):
		return PrimeiroContato.objects.create(
			nome=nome,
			telefone_whatsapp=telefone,
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)

	def _mensagem(self, pessoa, direcao, conteudo, **extra):
		extra.setdefault('status_fila', MensagemContato.StatusFilaChoices.ENVIADA)
		return MensagemContato.objects.create(
			pessoa=pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=direcao,
			conteudo=conteudo,
			**extra,
		)

	def _fila(self, **params):
		resp = self.client.get(self.url, params)
		self.assertEqual(resp.status_code, 200)
		return resp

	def _cards(self, resp):
		return {card['rotulo']: card for card in resp.context['fila_resumo_cards']}

	def test_filtro_mostra_so_recebidas_que_ninguem_da_equipe_abriu(self):
		resp = self._fila(resposta_status='nao_lidas')

		self.assertCountEqual(resp.context['mensagens'], [self.maria_nao_lida, self.joao_nao_lida])
		self.assertContains(resp, 'Não lida</span>', count=2)
		self.assertContains(resp, 'Abra a conversa da pessoa para marcá-las como lidas.')

	def test_card_nao_lidas_bate_com_o_contador_do_menu_e_aplica_o_filtro(self):
		resp = self._fila()

		card = self._cards(resp)['Não lidas']
		self.assertEqual(card['valor'], 2)
		self.assertEqual(resp.context['menu_retorno_pendente_count'], 2)
		self.assertFalse(card['ativo'])
		self.assertContains(resp, 'href="?resposta_status=nao_lidas"')

	def test_cards_viram_filtros_de_status_e_resposta(self):
		cards = self._cards(self._fila())

		self.assertEqual(cards['Pendentes']['query'], 'status=pendente')
		self.assertEqual(cards['Falhas']['query'], 'status=falha')
		self.assertEqual(cards['Canceladas']['query'], 'status=cancelada')
		self.assertEqual(cards['Sem resposta']['query'], 'resposta_status=sem_resposta')
		self.assertEqual(cards['Recebidas']['query'], 'resposta_status=recebidas')

	def test_card_mantem_a_busca_e_troca_so_a_situacao(self):
		resp = self._fila(q='Maria', status='falha', sort='pessoa', direcao='asc')

		self.assertEqual(list(resp.context['mensagens']), [self.maria_falha])
		cards = self._cards(resp)
		# A busca restringe a contagem; a situacao escolhida nao, para o numero do card
		# bater com o que aparece ao clicar nele.
		self.assertEqual(cards['Não lidas']['valor'], 1)
		self.assertEqual(cards['Recebidas']['valor'], 1)
		self.assertEqual(
			QueryDict(cards['Não lidas']['query']).dict(),
			{'q': 'Maria', 'sort': 'pessoa', 'direcao': 'asc', 'resposta_status': 'nao_lidas'},
		)
		# Clicar no card ja ativo remove so o filtro dele.
		self.assertTrue(cards['Falhas']['ativo'])
		self.assertEqual(QueryDict(cards['Falhas']['query']).dict(), {'q': 'Maria', 'sort': 'pessoa', 'direcao': 'asc'})
		self.assertContains(resp, 'aria-current="true"', count=1)

	def test_abrir_a_conversa_tira_a_mensagem_das_nao_lidas(self):
		self.client.get(reverse('pessoas-mensagens', args=[self.maria.pk]))

		resp = self._fila(resposta_status='nao_lidas')

		self.assertEqual(list(resp.context['mensagens']), [self.joao_nao_lida])
		self.assertEqual(self._cards(resp)['Não lidas']['valor'], 1)
		self.assertEqual(resp.context['menu_retorno_pendente_count'], 1)


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class DisparoQuestionarioMassaTests(TestCase):
	"""Disparo em massa no modo questionario: cada pessoa recebe o proprio link."""

	def setUp(self):
		self.equipe = get_user_model().objects.create_user('equipe_disparo_questionario', password='x', is_staff=True)
		self.client.force_login(self.equipe)
		self.url = reverse('mensagens-disparo-massa')
		self.cafe = Questionario.objects.create(titulo='Cafe com o Pastor', ativo=True)
		PerguntaQuestionario.objects.create(
			questionario=self.cafe, texto='Voce topa?', tipo='sim_nao', obrigatoria=True,
		)
		self.ana = self._pessoa('Ana Souza', '31933330001')
		self.bruno = self._pessoa('Bruno Lima', '31933330002')
		self.carla = self._pessoa('Carla Dias', '31933330003')

	def _pessoa(self, nome, telefone, status=PrimeiroContato.StatusAcolhimento.EM_ACOMPANHAMENTO, janela_aberta=True):
		"""Por padrao a pessoa ja deu opt-in e falou ha 1h: o convite (texto livre) passa
		nas travas da API oficial e os testes valem para qualquer provider."""
		pessoa = PrimeiroContato.objects.create(
			nome=nome,
			telefone_whatsapp=telefone,
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			status=status,
			iniciou_interacao=True,
		)
		quando = timezone.now() - timedelta(hours=1 if janela_aberta else 30)
		entrada = MensagemContato.objects.create(
			pessoa=pessoa,
			canal=MensagemContato.CanalChoices.WHATSAPP,
			direcao=MensagemContato.DirecaoChoices.ENTRADA,
			status_fila=MensagemContato.StatusFilaChoices.ENVIADA,
			conteudo='oi',
		)
		MensagemContato.objects.filter(pk=entrada.pk).update(enfileirada_em=quando)
		return pessoa

	def _disparar(self, pessoas, questionario=None, texto='Oi {nome}! Topa um cafe? {link}'):
		return self.client.post(
			self.url,
			{
				'modo': 'questionario',
				'questionario': (questionario or self.cafe).pk,
				'texto_convite': texto,
				'pessoas': [pessoa.pk for pessoa in pessoas],
			},
		)

	def _saida(self, pessoa):
		return MensagemContato.objects.get(pessoa=pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA)

	def _link(self, convite):
		return 'http://testserver' + reverse('responder-questionario', kwargs={'token': convite.token})

	def test_cada_pessoa_recebe_o_proprio_link(self):
		resp = self._disparar([self.ana, self.bruno])

		self.assertEqual(resp.status_code, 302)
		convite_ana = ConviteQuestionario.objects.get(pessoa=self.ana, questionario=self.cafe)
		convite_bruno = ConviteQuestionario.objects.get(pessoa=self.bruno, questionario=self.cafe)
		self.assertNotEqual(convite_ana.token, convite_bruno.token)
		self.assertEqual(self._saida(self.ana).conteudo, f'Oi Ana Souza! Topa um cafe? {self._link(convite_ana)}')
		self.assertEqual(self._saida(self.bruno).conteudo, f'Oi Bruno Lima! Topa um cafe? {self._link(convite_bruno)}')

		mensagem = self._saida(self.ana)
		self.assertEqual(mensagem.status_fila, MensagemContato.StatusFilaChoices.PENDENTE)
		self.assertEqual(mensagem.metadata_envio['origem'], ORIGEM_DISPARO_MASSA)
		self.assertEqual(mensagem.metadata_envio['convite_questionario_id'], convite_ana.pk)
		self.assertFalse(self.carla.mensagens.filter(direcao=MensagemContato.DirecaoChoices.SAIDA).exists())
		self.assertTrue(
			self.ana.interacoes.filter(
				tipo=InteracaoAcolhimento.TipoInteracao.TENTATIVA_CONTATO,
				descricao__icontains='Cafe com o Pastor',
			).exists()
		)

	def test_link_enviado_abre_o_questionario_da_pessoa(self):
		self._disparar([self.ana])
		convite = ConviteQuestionario.objects.get(pessoa=self.ana)

		self.client.logout()
		resp = self.client.get(reverse('responder-questionario', kwargs={'token': convite.token}))

		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Voce topa?')

	def test_reaproveita_link_pendente_e_deixa_de_fora_quem_ja_respondeu(self):
		pendente = ConviteQuestionario.objects.create(questionario=self.cafe, pessoa=self.ana)
		ConviteQuestionario.objects.create(
			questionario=self.cafe, pessoa=self.bruno, status=ConviteQuestionario.StatusConvite.RESPONDIDO,
		)

		resp = self._disparar([self.ana, self.bruno, self.carla])

		self.assertEqual(ConviteQuestionario.objects.filter(pessoa=self.ana).count(), 1)
		self.assertIn(self._link(pendente), self._saida(self.ana).conteudo)
		self.assertFalse(self.bruno.mensagens.filter(direcao=MensagemContato.DirecaoChoices.SAIDA).exists())
		self.assertEqual(ConviteQuestionario.objects.filter(pessoa=self.carla).count(), 1)
		avisos = [str(m) for m in get_messages(resp.wsgi_request)]
		self.assertIn('Ficaram de fora: 1 que ja responderam este questionario.', avisos)

	def test_questionario_de_membresia_so_vai_para_participantes(self):
		membresia = Questionario.objects.create(titulo='Membresia', ativo=True, padrao_membresia=True)
		PerguntaQuestionario.objects.create(questionario=membresia, texto='Batizado?', tipo='sim_nao')
		participante = self._pessoa('Davi Participante', '31933330004', PrimeiroContato.StatusAcolhimento.PARTICIPANTE)

		self._disparar([self.ana, participante], questionario=membresia)

		self.assertTrue(ConviteQuestionario.objects.filter(pessoa=participante, questionario=membresia).exists())
		self.assertFalse(ConviteQuestionario.objects.filter(pessoa=self.ana).exists())
		self.assertFalse(self.ana.mensagens.filter(direcao=MensagemContato.DirecaoChoices.SAIDA).exists())

	def test_convite_respeita_janela_de_24h_so_na_api_oficial(self):
		fechada = self._pessoa('Edu Fechada', '31933330005', janela_aberta=False)

		resp = self._disparar([self.ana, fechada])

		self.assertTrue(ConviteQuestionario.objects.filter(pessoa=self.ana).exists())
		if travas_api_oficial_ativas():
			self.assertFalse(ConviteQuestionario.objects.filter(pessoa=fechada).exists())
			avisos = [str(m) for m in get_messages(resp.wsgi_request)]
			self.assertTrue(any('Ficaram de fora: 1 com a janela de 24h fechada' in aviso for aviso in avisos), avisos)
		else:
			self.assertTrue(ConviteQuestionario.objects.filter(pessoa=fechada).exists())


@override_settings(WHATSAPP_PROVIDER='evolution')
class DisparoQuestionarioMassaEvolutionTests(DisparoQuestionarioMassaTests):
	"""Os mesmos cenarios no modo Evolution, em que as travas de opt-in/janela nao valem."""

	def test_mensagem_sem_link_nao_dispara(self):
		resp = self._disparar([self.ana], texto='Oi {nome}, topa um cafe?')

		self.assertEqual(resp.status_code, 200)
		self.assertFormError(resp.context['form'], 'texto_convite', 'Inclua {link} na mensagem: e ali que entra o link de cada pessoa.')
		self.assertFalse(ConviteQuestionario.objects.exists())
		self.assertFalse(MensagemContato.objects.filter(direcao=MensagemContato.DirecaoChoices.SAIDA).exists())

	def test_so_lista_questionarios_ativos_com_perguntas(self):
		Questionario.objects.create(titulo='Sem perguntas', ativo=True)
		inativo = Questionario.objects.create(titulo='Inativo', ativo=False)
		PerguntaQuestionario.objects.create(questionario=inativo, texto='?')

		resp = self.client.get(self.url)

		self.assertEqual(list(resp.context['form'].fields['questionario'].queryset), [self.cafe])



@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class GabinetePastoralTests(TestCase):
	"""Caixa Gabinete na ficha da pessoa: so administradores e pastores veem e registram."""

	def setUp(self):
		usuarios = get_user_model()
		self.admin = usuarios.objects.create_user('adm_gabinete', password='x', is_staff=True)
		self.pastor = usuarios.objects.create_user(
			'pastor_gabinete', password='x', first_name='Joao', last_name='Pastor',
		)
		self.pastor.user_permissions.add(Permission.objects.get(codename='pode_ver_gabinete'))
		# Mesmo quem conversa com as pessoas nao enxerga o gabinete.
		self.equipe = usuarios.objects.create_user('equipe_gabinete', password='x')
		self.equipe.user_permissions.add(Permission.objects.get(codename='pode_conversar_pessoas'))
		self.pessoa = PrimeiroContato.objects.create(
			responsavel_atual=self.equipe,
			nome='Marcos',
			telefone_whatsapp='31944440001',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
		)
		self.ficha = reverse('pessoas-detalhe', args=[self.pessoa.pk])
		self.url = reverse('pessoas-gabinete', args=[self.pessoa.pk])

	def _registrar(self, usuario, **dados):
		self.client.force_login(usuario)
		payload = {
			'gabinete-tipo': 'agendado',
			'gabinete-data': '2026-10-20',
			'gabinete-hora': '19:30',
			'gabinete-observacoes': 'Conversa sobre batismo.',
			'gabinete-pastor': self.pastor.pk,
		}
		payload.update(dados)
		return self.client.post(self.url, payload)

	def test_pastor_registra_gabinete_agendado(self):
		resp = self._registrar(self.pastor)

		self.assertRedirects(resp, f'{self.ficha}?aba=gabinete', fetch_redirect_response=False)
		registro = RegistroGabinete.objects.get(pessoa=self.pessoa)
		self.assertEqual(registro.tipo, RegistroGabinete.Tipo.AGENDADO)
		self.assertEqual(registro.data.isoformat(), '2026-10-20')
		self.assertEqual(registro.hora.strftime('%H:%M'), '19:30')
		self.assertEqual(registro.observacoes, 'Conversa sobre batismo.')
		self.assertEqual(registro.criado_por, self.pastor)

	def test_gabinete_nao_entra_na_timeline_geral(self):
		self._registrar(self.admin, **{'gabinete-tipo': 'realizado'})

		self.assertEqual(RegistroGabinete.objects.get().tipo, RegistroGabinete.Tipo.REALIZADO)
		self.assertFalse(self.pessoa.interacoes.exists())

	def test_admin_e_pastor_veem_a_caixa_e_o_historico(self):
		RegistroGabinete.objects.create(
			pessoa=self.pessoa,
			tipo=RegistroGabinete.Tipo.REALIZADO,
			observacoes='Oramos juntos.',
			criado_por=self.pastor,
		)
		for usuario in (self.admin, self.pastor):
			self.client.force_login(usuario)
			resp = self.client.get(self.ficha)
			self.assertContains(resp, 'id="painel-gabinete"')
			self.assertContains(resp, 'Gabinete realizado')
			self.assertContains(resp, 'Oramos juntos.')
			self.assertContains(resp, 'Registrado por Joao Pastor')

	def test_equipe_nao_ve_nem_registra_gabinete(self):
		RegistroGabinete.objects.create(
			pessoa=self.pessoa, tipo=RegistroGabinete.Tipo.REALIZADO, observacoes='Oramos juntos.',
		)
		self.client.force_login(self.equipe)
		resp = self.client.get(self.ficha)
		self.assertNotContains(resp, 'id="painel-gabinete"')
		self.assertNotContains(resp, 'id="aba-gabinete"')
		self.assertNotContains(resp, 'Oramos juntos.')
		self.assertNotIn('registros_gabinete', resp.context)

		resp = self._registrar(self.equipe)

		self.assertEqual(resp.status_code, 403)
		self.assertEqual(RegistroGabinete.objects.count(), 1)

	def test_tipo_invalido_nao_registra(self):
		self._registrar(self.pastor, **{'gabinete-tipo': 'qualquer'})
		self.assertFalse(RegistroGabinete.objects.exists())

	def test_campos_de_data_e_hora_vem_no_formato_que_o_navegador_aceita(self):
		# <input type="date"> so mostra AAAA-MM-DD; no <input type="time">, um valor com
		# segundos faz o navegador recusar qualquer horario digitado sem aqueles segundos.
		self.client.force_login(self.pastor)
		resp = self.client.get(self.ficha)
		conteudo = resp.content.decode()
		hoje = timezone.localdate().isoformat()
		self.assertIn(f'name="gabinete-data" value="{hoje}"', conteudo)
		self.assertIn(f'name="data_interacao" value="{hoje}"', conteudo)
		self.assertRegex(conteudo, r'name="gabinete-hora" value="\d{2}:\d{2}"')
		self.assertRegex(conteudo, r'name="hora_interacao" value="\d{2}:\d{2}"')



@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class FichaAbasTests(TestCase):
	"""Ficha da pessoa organizada em abas: a aba aberta vem do ?aba= e volta apos cada acao."""

	def setUp(self):
		usuarios = get_user_model()
		self.admin = usuarios.objects.create_user('adm_abas', password='x', is_staff=True)
		self.comum = usuarios.objects.create_user('comum_abas', password='x')
		self.pessoa = PrimeiroContato.objects.create(
			responsavel_atual=self.comum,
			nome='Lucia',
			telefone_whatsapp='31955550101',
			primeira_vez=True,
			como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
			o_que_busca=PrimeiroContato.OQueBuscaChoices.CONHECER_DEUS,
			cidade='Vila Velha',
		)
		self.ficha = reverse('pessoas-detalhe', args=[self.pessoa.pk])

	def _ficha(self, usuario, **params):
		self.client.force_login(usuario)
		resp = self.client.get(self.ficha, params)
		self.assertEqual(resp.status_code, 200)
		return resp, resp.content.decode()

	def _aberta(self, conteudo, aba):
		self.assertNotRegex(conteudo, rf'id="painel-{aba}"[^>]*\shidden')
		self.assertRegex(conteudo, rf'id="aba-{aba}"[^>]*aria-selected="true"')

	def _fechada(self, conteudo, aba):
		self.assertRegex(conteudo, rf'id="painel-{aba}"[^>]*\shidden')

	def test_abre_na_timeline_por_padrao(self):
		resp, conteudo = self._ficha(self.admin)
		self.assertEqual(resp.context['aba_ativa'], 'timeline')
		self._aberta(conteudo, 'timeline')
		for aba in ('dados', 'questionarios', 'gabinete'):
			self._fechada(conteudo, aba)

	def test_aba_vem_do_parametro_da_url(self):
		resp, conteudo = self._ficha(self.admin, aba='dados')
		self._aberta(conteudo, 'dados')
		self._fechada(conteudo, 'timeline')
		self.assertContains(resp, 'Vila Velha')

	def test_aba_invalida_ou_sem_permissao_cai_na_timeline(self):
		resp, _ = self._ficha(self.admin, aba='qualquer')
		self.assertEqual(resp.context['aba_ativa'], 'timeline')

		resp, conteudo = self._ficha(self.comum, aba='gabinete')
		self.assertEqual(resp.context['aba_ativa'], 'timeline')
		self.assertNotIn('painel-gabinete', conteudo)
		self.assertNotIn('painel-questionarios', conteudo)

	def test_acoes_voltam_para_a_aba_onde_aconteceram(self):
		self.client.force_login(self.admin)
		questionario = Questionario.objects.create(titulo='Cafe', ativo=True)
		PerguntaQuestionario.objects.create(questionario=questionario, texto='Vem?', tipo='sim_nao')

		resp = self.client.post(reverse('pessoas-gerar-convite', args=[self.pessoa.pk]), {'questionario': questionario.pk})
		self.assertEqual(resp['Location'], f'{self.ficha}?aba=questionarios')

		convite = ConviteQuestionario.objects.get(pessoa=self.pessoa)
		resp = self.client.post(reverse('convite-excluir', args=[convite.pk]))
		self.assertEqual(resp['Location'], f'{self.ficha}?aba=questionarios')

		resp = self.client.post(reverse('pessoas-responsavel', args=[self.pessoa.pk]), {'responsavel_atual': self.admin.pk})
		self.assertEqual(resp['Location'], f'{self.ficha}?aba=dados')

		# Status fica no cabecalho (visivel em todas as abas): volta para a ficha sem aba.
		resp = self.client.post(reverse('pessoas-status', args=[self.pessoa.pk]), {'status': 'membro'})
		self.assertEqual(resp['Location'], self.ficha)
