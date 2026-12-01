"""Lembrete do gabinete na vespera e agenda da semana dos pastores."""
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.acolhimento import gabinete_agenda, gabinete_avisos
from apps.acolhimento.models import MensagemContato, RegistroGabinete, TemplateWhatsapp
from apps.acolhimento.tests_gabinete_bot import _abrir_janela, _usuario
from apps.acolhimento.tests_meta import META_OK, SIMPLE_STATIC_STORAGES, _pessoa

TIPO = TemplateWhatsapp.Tipo.GABINETE_LEMBRETE


def _agendar(pessoa, pastor, *, em_horas, criado_ha_horas=72, tipo=RegistroGabinete.Tipo.AGENDADO):
	inicio = timezone.localtime() + timedelta(hours=em_horas)
	registro = RegistroGabinete.objects.create(
		pessoa=pessoa, tipo=tipo, pastor=pastor, data=inicio.date(), hora=inicio.time().replace(second=0, microsecond=0),
	)
	RegistroGabinete.objects.filter(pk=registro.pk).update(criado_em=timezone.now() - timedelta(hours=criado_ha_horas))
	registro.refresh_from_db()
	return registro


@override_settings(**META_OK)
class LembreteTests(TestCase):
	def setUp(self):
		patcher = patch('apps.acolhimento.template_config.texto_meta_template', return_value='')
		patcher.start()
		self.addCleanup(patcher.stop)
		self.pastor = _usuario('pastor_jose', 'pode_ver_gabinete', first_name='José', last_name='Pastor')
		self.pessoa = _pessoa(nome='Marta', iniciou_interacao=True)

	def _saida(self):
		return MensagemContato.objects.get(pessoa=self.pessoa, direcao='saida')

	def test_janela_aberta_manda_texto_livre_e_marca_o_registro(self):
		_abrir_janela(self.pessoa)
		registro = _agendar(self.pessoa, self.pastor, em_horas=20)
		resultados = gabinete_avisos.lembrar_gabinetes()
		self.assertEqual([r.pk for r, _ in resultados], [registro.pk])
		saida = self._saida()
		self.assertIn('lembrar do seu horário com José Pastor amanhã', saida.conteudo)
		self.assertNotIn('meta_template', saida.metadata_envio)
		registro.refresh_from_db()
		self.assertIsNotNone(registro.lembrete_em)
		self.assertEqual(registro.lembrete_resultado, 'Lembrete enfileirado para a pessoa.')
		# Rodar de novo nao repete.
		self.assertEqual(gabinete_avisos.lembrar_gabinetes(), [])

	def test_janela_fechada_vai_pelo_template(self):
		TemplateWhatsapp.objects.create(tipo=TIPO, meta_nome='gabinete_lembrete', meta_idioma='pt_BR')
		registro = _agendar(self.pessoa, self.pastor, em_horas=10)
		gabinete_avisos.lembrar_gabinetes()
		template = self._saida().metadata_envio['meta_template']
		self.assertEqual(template['nome'], 'gabinete_lembrete')
		self.assertEqual(template['parametros']['1'], 'Marta')
		self.assertEqual(template['parametros']['2'], 'José Pastor')
		self.assertEqual(template['parametros']['3'], registro.data.strftime('%d/%m/%Y'))

	def test_janela_fechada_sem_template_explica(self):
		registro = _agendar(self.pessoa, self.pastor, em_horas=10)
		gabinete_avisos.lembrar_gabinetes()
		self.assertFalse(MensagemContato.objects.filter(direcao='saida').exists())
		registro.refresh_from_db()
		self.assertIn('template "Lembrete do gabinete" não está configurado', registro.lembrete_resultado)

	def test_fora_das_proximas_24h_ainda_nao(self):
		_abrir_janela(self.pessoa)
		_agendar(self.pessoa, self.pastor, em_horas=30)
		_agendar(_pessoa(nome='Passou', telefone='21900000003'), self.pastor, em_horas=-2)
		self.assertEqual(gabinete_avisos.lembrar_gabinetes(), [])

	def test_agendado_com_menos_de_24h_nao_recebe(self):
		_abrir_janela(self.pessoa)
		registro = _agendar(self.pessoa, self.pastor, em_horas=5, criado_ha_horas=1)
		gabinete_avisos.lembrar_gabinetes()
		self.assertFalse(MensagemContato.objects.filter(direcao='saida').exists())
		registro.refresh_from_db()
		self.assertIn('menos de 24h', registro.lembrete_resultado)

	def test_remarcado_ou_realizado_nao_recebe(self):
		_abrir_janela(self.pessoa)
		antigo = _agendar(self.pessoa, self.pastor, em_horas=5, criado_ha_horas=72)
		_agendar(self.pessoa, self.pastor, em_horas=100, criado_ha_horas=48)  # remarcou para depois
		gabinete_avisos.lembrar_gabinetes()
		self.assertFalse(MensagemContato.objects.filter(direcao='saida').exists())
		antigo.refresh_from_db()
		self.assertIn('registro de gabinete mais novo', antigo.lembrete_resultado)

	def test_comando_do_cron(self):
		_abrir_janela(self.pessoa)
		_agendar(self.pessoa, self.pastor, em_horas=20)
		saida = StringIO()
		call_command('lembrar_gabinetes', stdout=saida)
		self.assertIn('Lembrete enfileirado', saida.getvalue())


@override_settings(**META_OK, STORAGES=SIMPLE_STATIC_STORAGES)
class AgendaTests(TestCase):
	def setUp(self):
		indicador = patch('apps.acolhimento.meta_service.get_phone_number_info', return_value={})
		indicador.start()
		self.addCleanup(indicador.stop)
		self.jose = _usuario('pastor_jose', 'pode_ver_gabinete', first_name='José')
		self.paulo = _usuario('pastor_paulo', 'pode_ver_gabinete', first_name='Paulo')
		self.segunda = gabinete_agenda.inicio_da_semana(timezone.localdate())

	def _registro(self, nome, pastor, dia, hora='19:30', tipo=RegistroGabinete.Tipo.AGENDADO, telefone=None):
		pessoa = _pessoa(nome=nome, telefone=telefone or f'2190000{RegistroGabinete.objects.count() + 10:04d}')
		return RegistroGabinete.objects.create(
			pessoa=pessoa, pastor=pastor, tipo=tipo, data=self.segunda + timedelta(days=dia),
			hora=datetime.strptime(hora, '%H:%M').time(),
		)

	def test_pastor_ve_os_proprios_por_padrao_e_pode_ver_todos(self):
		self._registro('Ana', self.jose, 0)
		self._registro('Bia', self.paulo, 2)
		self._registro('Fora', self.jose, 8)  # semana que vem
		self.client.force_login(self.jose)
		resp = self.client.get(reverse('gabinete-agenda'))
		self.assertContains(resp, 'Ana')
		self.assertNotContains(resp, 'Bia')
		self.assertNotContains(resp, 'Fora')
		resp = self.client.get(reverse('gabinete-agenda'), {'quem': 'todos'})
		self.assertContains(resp, 'Bia')
		proxima = (self.segunda + timedelta(days=7)).isoformat()
		self.assertContains(self.client.get(reverse('gabinete-agenda'), {'semana': proxima}), 'Fora')

	def test_situacao_realizado_e_remarcado(self):
		feito = self._registro('Ana', self.jose, 0, telefone='21900000001')
		RegistroGabinete.objects.create(pessoa=feito.pessoa, pastor=self.jose, tipo=RegistroGabinete.Tipo.REALIZADO, data=feito.data, hora=feito.hora)
		antigo = self._registro('Bia', self.jose, 1, telefone='21900000002')
		RegistroGabinete.objects.create(pessoa=antigo.pessoa, pastor=self.jose, tipo=RegistroGabinete.Tipo.AGENDADO, data=antigo.data + timedelta(days=2), hora=antigo.hora)
		agenda = gabinete_agenda.semana(self.jose, self.segunda)
		situacoes = {item['registro'].pessoa.nome: item['situacao'] for dia in agenda['dias'] for item in dia['itens'] if item['registro'].pk in (feito.pk, antigo.pk)}
		self.assertEqual(situacoes, {'Ana': 'realizado', 'Bia': 'remarcado'})

	def test_so_pastor_e_administrador_acessam(self):
		voluntario = _usuario('vol', 'pode_conversar_pessoas')
		self.client.force_login(voluntario)
		self.assertEqual(self.client.get(reverse('gabinete-agenda')).status_code, 403)
		admin = _usuario('adm', is_staff=True)
		self.client.force_login(admin)
		self.assertEqual(self.client.get(reverse('gabinete-agenda')).status_code, 200)
