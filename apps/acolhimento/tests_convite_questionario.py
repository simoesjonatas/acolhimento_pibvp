"""Link de questionario fora da janela de 24h: vai pelo template CONVITE_QUESTIONARIO."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.acolhimento import convite_whatsapp
from apps.acolhimento.fila_processor import processar_fila_mensagens
from apps.acolhimento.models import (
	ConviteQuestionario, MensagemContato, PerguntaQuestionario, PrimeiroContato, Questionario, TemplateWhatsapp,
)
from apps.acolhimento.tests import SIMPLE_STATIC_STORAGES
from apps.acolhimento.tests_meta import META_OK, _entrada, _pessoa

TIPO = TemplateWhatsapp.Tipo.CONVITE_QUESTIONARIO


def _configurar_template(nome='convite_questionario'):
	TemplateWhatsapp.objects.update_or_create(tipo=TIPO, defaults={'meta_nome': nome, 'meta_idioma': 'pt_BR'})


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES, **META_OK)
class ConviteQuestionarioTemplateTests(TestCase):
	def setUp(self):
		# O texto real do template viria da Meta: sem rede, fica o texto livre.
		patcher = patch('apps.acolhimento.template_config.texto_meta_template', return_value='')
		patcher.start()
		self.addCleanup(patcher.stop)
		self.admin = get_user_model().objects.create_user('adm_convite', password='x', is_staff=True)
		self.client.force_login(self.admin)
		self.questionario = Questionario.objects.create(titulo='Matrícula Novos Membros', ativo=True)
		PerguntaQuestionario.objects.create(questionario=self.questionario, texto='Batizado?', tipo='sim_nao')
		self.pessoa = _pessoa(
			nome='Marta', iniciou_interacao=True, status=PrimeiroContato.StatusAcolhimento.EM_GABINETE,
		)
		_entrada(self.pessoa, horas_atras=72)  # janela fechada
		self.convite = ConviteQuestionario.objects.create(questionario=self.questionario, pessoa=self.pessoa)

	def _enviar(self):
		return self.client.post(reverse('convite-enviar-whatsapp', args=[self.convite.pk]), follow=True)

	def _saida(self):
		return MensagemContato.objects.get(pessoa=self.pessoa, direcao=MensagemContato.DirecaoChoices.SAIDA)

	def test_janela_fechada_sem_template_explica_o_que_falta(self):
		resp = self._enviar()
		self.assertContains(resp, 'template')
		self.assertContains(resp, 'Convite de questionário')
		self.assertFalse(MensagemContato.objects.filter(direcao='saida').exists())

	def test_janela_fechada_com_template_enfileira_o_template(self):
		_configurar_template()
		resp = self._enviar()
		self.assertContains(resp, 'template da Meta')
		saida = self._saida()
		template = saida.metadata_envio['meta_template']
		self.assertEqual(saida.metadata_envio['tipo_template'], TIPO)
		self.assertEqual(template['nome'], 'convite_questionario')
		link = 'http://testserver' + reverse('responder-questionario', kwargs={'token': self.convite.token})
		self.assertEqual(template['parametros'], {'1': 'Marta', '2': 'Matrícula Novos Membros', '3': link})
		self.assertIn(link, saida.conteudo)

	def test_fila_envia_o_template_mesmo_com_a_janela_fechada(self):
		_configurar_template()
		self._enviar()
		with patch('apps.acolhimento.meta_service.send_template', return_value={'messages': [{'id': 'wamid.1'}]}) as send_template, \
				patch('apps.acolhimento.meta_service.send_text') as send_text:
			resultado = processar_fila_mensagens(ids=[self._saida().pk])
		self.assertEqual(resultado['sucesso'], 1)
		send_text.assert_not_called()
		self.assertEqual(send_template.call_args.kwargs['nome'], 'convite_questionario')

	def test_janela_aberta_continua_texto_livre(self):
		_configurar_template()
		_entrada(self.pessoa, horas_atras=1)
		self._enviar()
		saida = self._saida()
		self.assertNotIn('meta_template', saida.metadata_envio)
		self.assertIn('Matrícula Novos Membros', saida.conteudo)

	def test_quem_nunca_respondeu_recebe_pelo_template(self):
		# Cadastro presencial: chegou ao gabinete sem nunca escrever no WhatsApp.
		_configurar_template()
		PrimeiroContato.objects.filter(pk=self.pessoa.pk).update(iniciou_interacao=False)
		MensagemContato.objects.filter(pessoa=self.pessoa).delete()
		self.pessoa.refresh_from_db()
		self.assertIsNone(convite_whatsapp.motivo_bloqueio(self.pessoa))
		resp = self._enviar()
		self.assertContains(resp, 'template da Meta')
		self.assertEqual(self._saida().metadata_envio['tipo_template'], TIPO)

	def test_quem_nunca_respondeu_sem_template_explica(self):
		PrimeiroContato.objects.filter(pk=self.pessoa.pk).update(iniciou_interacao=False)
		resp = self._enviar()
		self.assertContains(resp, 'ainda não respondeu no WhatsApp')
		self.assertFalse(MensagemContato.objects.filter(direcao='saida').exists())

	def test_fila_envia_o_convite_para_quem_nunca_respondeu(self):
		_configurar_template()
		PrimeiroContato.objects.filter(pk=self.pessoa.pk).update(iniciou_interacao=False)
		self._enviar()
		with patch('apps.acolhimento.meta_service.send_template', return_value={'messages': [{'id': 'wamid.2'}]}) as send_template:
			resultado = processar_fila_mensagens(ids=[self._saida().pk])
		self.assertEqual(resultado['sucesso'], 1)
		send_template.assert_called_once()

	def test_disparo_em_massa_usa_template_para_quem_esta_fora_da_janela(self):
		_configurar_template()
		aberta = _pessoa(nome='Aberta', telefone='21900000009', iniciou_interacao=True,
			status=PrimeiroContato.StatusAcolhimento.EM_GABINETE)
		_entrada(aberta, horas_atras=1)

		tela = self.client.get(reverse('mensagens-disparo-massa'))
		sem_opt_in = _pessoa(nome='Nunca Respondeu', telefone='21900000010', iniciou_interacao=False,
			status=PrimeiroContato.StatusAcolhimento.EM_GABINETE)
		tela = self.client.get(reverse('mensagens-disparo-massa'))
		pode = {item['pessoa'].pk: item['pode_convite'] for item in tela.context['audiencia']}
		self.assertTrue(pode[self.pessoa.pk])
		self.assertTrue(pode[sem_opt_in.pk])
		self.assertContains(tela, 'var conviteTemplate = true;')

		resp = self.client.post(reverse('mensagens-disparo-massa'), {
			'modo': 'questionario', 'questionario': self.questionario.pk,
			'texto_convite': 'Oi {nome}! {link}', 'pessoas': [self.pessoa.pk, aberta.pk],
		})
		avisos = ' '.join(str(m) for m in get_messages(resp.wsgi_request))
		self.assertIn('1 com a janela de 24h fechada vao pelo template da Meta', avisos)
		fechada_msg = self._saida()
		self.assertEqual(fechada_msg.metadata_envio['tipo_template'], TIPO)
		self.assertEqual(fechada_msg.metadata_envio['origem'], 'disparo_massa')
		aberta_msg = MensagemContato.objects.get(pessoa=aberta, direcao='saida')
		self.assertNotIn('meta_template', aberta_msg.metadata_envio)

	def test_tela_de_templates_salva_o_convite(self):
		superuser = get_user_model().objects.create_superuser('su_convite', 'su@ex.com', 'x')
		self.client.force_login(superuser)
		with patch('apps.acolhimento.meta_service.list_templates', return_value=[]):
			tela = self.client.get(reverse('configuracao-templates'), {'aba': 'questionarios'})
		self.assertContains(tela, 'Convite de questionário')
		dados = {campo: tela.context['form'].initial.get(campo, '') for campo in tela.context['form'].fields}
		dados.update({'quest_meta_nome': 'convite_questionario', 'quest_meta_idioma': 'pt_BR', 'aba': 'questionarios'})
		resp = self.client.post(reverse('configuracao-templates'), dados)
		self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and resp.context['form'].errors)
		self.assertTrue(convite_whatsapp.template_configurado())
