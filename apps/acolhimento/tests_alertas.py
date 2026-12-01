"""Alertas do sistema no WhatsApp dos administradores."""
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.acolhimento import alertas
from apps.acolhimento.models import AlertaSistema, ConfiguracaoProcessamentoFila, MensagemContato, PrimeiroContato, TemplateWhatsapp
from apps.acolhimento.tests import SIMPLE_STATIC_STORAGES
from apps.core.models import PerfilUsuario

TIPO = TemplateWhatsapp.Tipo.ALERTA_SISTEMA


def _admin(nome='adm', telefone='(21) 98888-7777', alertas_ligado=True, **extra):
	extra.setdefault('is_staff', True)
	user = get_user_model().objects.create_user(nome, password='x', **extra)
	PerfilUsuario.objects.create(usuario=user, telefone=telefone, recebe_alertas_sistema=alertas_ligado)
	return user


def _pessoa():
	return PrimeiroContato.objects.create(
		nome='Ana', telefone_whatsapp=f'2190000{PrimeiroContato.objects.count():04d}', primeira_vez=True,
		como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
	)


def _saida(status, *, erro='', minutos_atras=5, enfileirada_ha_min=None):
	msg = MensagemContato.objects.create(
		pessoa=_pessoa(), canal='whatsapp', direcao='saida', status_fila=status, conteudo='x', erro_ultimo_envio=erro,
	)
	quando = timezone.now() - timedelta(minutes=minutos_atras)
	campos = {'atualizado_em': quando}
	if enfileirada_ha_min is not None:
		campos['enfileirada_em'] = timezone.now() - timedelta(minutes=enfileirada_ha_min)
	MensagemContato.objects.filter(pk=msg.pk).update(**campos)
	return msg


class EnvioTests(TestCase):
	def setUp(self):
		for alvo in ('send_template', 'send_text'):
			patcher = patch(f'apps.acolhimento.meta_service.{alvo}', return_value={})
			setattr(self, alvo, patcher.start())
			self.addCleanup(patcher.stop)

	def test_so_administrador_com_alerta_e_telefone_recebe(self):
		ana = _admin('ana')
		_admin('sem_flag', alertas_ligado=False)
		_admin('sem_tel', telefone='')
		_admin('comum', is_staff=False)
		self.assertEqual(alertas.destinatarios(), [ana])

	def test_vai_pelo_template_quando_configurado(self):
		_admin('ana')
		TemplateWhatsapp.objects.create(tipo=TIPO, meta_nome='alerta_sistema', meta_idioma='pt_BR')
		alerta = alertas.alertar('backup', 'O backup falhou.\nVeja o log.', link='https://x/painel/')
		self.assertIn('ana: enviado', alerta.resultado)
		kwargs = self.send_template.call_args.kwargs
		self.assertEqual(kwargs['nome'], 'alerta_sistema')
		# Variavel de template da Meta nao aceita quebra de linha.
		self.assertEqual(kwargs['parametros'], {'1': 'O backup falhou. Veja o log.', '2': 'https://x/painel/'})
		self.send_text.assert_not_called()

	def test_sem_template_vai_texto_livre(self):
		_admin('ana')
		alertas.alertar('backup', 'O backup falhou.')
		self.assertIn('O backup falhou.', self.send_text.call_args.kwargs['text'])

	def test_mesmo_alerta_nao_repete_em_6h(self):
		_admin('ana')
		self.assertIsNotNone(alertas.alertar('backup', 'falhou'))
		self.assertIsNone(alertas.alertar('backup', 'falhou de novo'))
		self.assertIsNotNone(alertas.alertar('outro', 'outra coisa'))
		self.assertIsNotNone(alertas.alertar('backup', 'forcado', forcar=True))
		AlertaSistema.objects.update(criado_em=timezone.now() - timedelta(hours=7))
		self.assertIsNotNone(alertas.alertar('backup', 'depois de 7h'))

	def test_falha_no_envio_fica_registrada(self):
		_admin('ana')
		self.send_text.side_effect = RuntimeError('token vencido')
		alerta = alertas.alertar('backup', 'falhou')
		self.assertIn('ana: falhou (token vencido)', alerta.resultado)

	def test_comando_do_script_de_backup(self):
		_admin('ana')
		saida = StringIO()
		call_command('alertar_admin', 'backup', 'O backup falhou.', stdout=saida)
		self.assertIn('ana: enviado', saida.getvalue())
		self.assertTrue(AlertaSistema.objects.filter(chave='backup').exists())


class VerificacoesTests(TestCase):
	def setUp(self):
		patcher = patch.object(alertas, 'alertar', side_effect=lambda chave, mensagem, **kw: AlertaSistema(chave=chave, mensagem=mensagem))
		self.alertar = patcher.start()
		self.addCleanup(patcher.stop)

	def _auto(self, ligado):
		ConfiguracaoProcessamentoFila.objects.update_or_create(pk=1, defaults={'auto_ativo': ligado})

	def test_fila_parada_com_automatico_ligado_avisa(self):
		self._auto(True)
		_saida('pendente', enfileirada_ha_min=45)
		_saida('pendente', enfileirada_ha_min=5)  # recente: ainda nao conta
		alerta = alertas.verificar_fila()
		self.assertEqual(alerta.chave, 'fila_parada')
		self.assertIn('1 mensagem(ns)', alerta.mensagem)

	def test_fila_com_automatico_desligado_nao_avisa(self):
		self._auto(False)
		_saida('pendente', enfileirada_ha_min=45)
		self.assertIsNone(alertas.verificar_fila())

	def test_cinco_falhas_seguidas_avisam_com_o_ultimo_erro(self):
		self._auto(False)
		_saida('enviada', minutos_atras=60)
		for minutos in (5, 4, 3, 2, 1):
			_saida('falha', erro=f'Meta #190: token expirado ({minutos})', minutos_atras=minutos)
		alerta = alertas.verificar_falhas()
		self.assertEqual(alerta.chave, 'falhas_seguidas')
		self.assertIn('token expirado (1)', alerta.mensagem)
		self.assertIn('envio automatico esta desligado', alerta.mensagem)

	def test_um_sucesso_no_meio_nao_avisa(self):
		for minutos in (5, 4, 3, 2):
			_saida('falha', erro='erro', minutos_atras=minutos)
		_saida('enviada', minutos_atras=1)
		self.assertIsNone(alertas.verificar_falhas())

	def test_falhas_antigas_nao_avisam(self):
		for minutos in (300, 299, 298, 297, 296):
			_saida('falha', erro='erro', minutos_atras=minutos)
		self.assertIsNone(alertas.verificar_falhas())

	def test_so_numeros_sem_whatsapp_explica(self):
		for minutos in (5, 4, 3, 2, 1):
			_saida('falha', erro='Meta #131026: Message undeliverable', minutos_atras=minutos)
		self.assertIn('numeros que o WhatsApp nao entrega', alertas.verificar_falhas().mensagem)

	def test_comando_do_cron(self):
		self._auto(True)
		_saida('pendente', enfileirada_ha_min=45)
		saida = StringIO()
		call_command('verificar_saude', stdout=saida)
		self.assertIn('Alerta fila_parada', saida.getvalue())


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class TelasTests(TestCase):
	def setUp(self):
		self.su = get_user_model().objects.create_superuser('su_alerta', 'su@ex.com', 'x')
		self.client.force_login(self.su)

	def _dados_usuario(self, user, **extra):
		dados = {
			'username': user.username, 'first_name': 'Vol', 'last_name': '', 'email': '',
			'is_active': 'on', 'telefone': '(21) 98888-7777',
		}
		dados.update(extra)
		return dados

	def test_alerta_so_para_acesso_administrativo(self):
		vol = get_user_model().objects.create_user('vol', password='x')
		resp = self.client.post(reverse('usuarios-editar', args=[vol.pk]), self._dados_usuario(vol, recebe_alertas_sistema='on'))
		self.assertContains(resp, 'so para quem tem')
		resp = self.client.post(
			reverse('usuarios-editar', args=[vol.pk]),
			self._dados_usuario(vol, recebe_alertas_sistema='on', is_staff='on'),
		)
		self.assertEqual(resp.status_code, 302)
		self.assertTrue(PerfilUsuario.objects.get(usuario=vol).recebe_alertas_sistema)

	def test_alerta_exige_telefone(self):
		vol = get_user_model().objects.create_user('vol2', password='x', is_staff=True)
		resp = self.client.post(
			reverse('usuarios-editar', args=[vol.pk]),
			self._dados_usuario(vol, recebe_alertas_sistema='on', is_staff='on', telefone=''),
		)
		self.assertContains(resp, 'preencha o telefone')

	def test_tela_de_templates_tem_o_cartao_do_alerta(self):
		with patch('apps.acolhimento.meta_service.list_templates', return_value=[]):
			tela = self.client.get(reverse('configuracao-templates'), {'aba': 'alertas'})
		self.assertContains(tela, 'Alerta do sistema')
		dados = {campo: tela.context['form'].initial.get(campo, '') for campo in tela.context['form'].fields}
		dados['alerta_meta_nome'] = 'alerta_sistema'
		resp = self.client.post(reverse('configuracao-templates'), dados)
		self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and resp.context['form'].errors)
		self.assertEqual(TemplateWhatsapp.objects.get(tipo=TIPO).meta_nome, 'alerta_sistema')
