"""Telefone unico garantido pelo banco (chave normalizada) e busca indexada."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.acolhimento.models import PrimeiroContato
from apps.acolhimento.phone_utils import chave_telefone, criar_ou_obter_pelo_telefone, find_pessoa_by_phone
from apps.acolhimento.tests import SIMPLE_STATIC_STORAGES, _dados_form
from apps.acolhimento.visibilidade import ids_por_telefone


def _pessoa(telefone, nome='Ana'):
	return PrimeiroContato.objects.create(
		nome=nome, telefone_whatsapp=telefone, primeira_vez=True,
		como_conheceu=PrimeiroContato.ComoConheceuChoices.INSTAGRAM,
	)


class ChaveTelefoneTests(TestCase):
	def test_variacoes_do_mesmo_numero_tem_a_mesma_chave(self):
		for numero in ('(21) 99540-2373', '21995402373', '5521995402373', '552195402373', '2195402373', '+55 21 9 9540-2373'):
			with self.subTest(numero=numero):
				self.assertEqual(chave_telefone(numero), '2195402373')

	def test_ddd_55_nao_e_confundido_com_o_ddi(self):
		self.assertEqual(chave_telefone('(55) 99999-1234'), '5599991234')

	def test_save_mantem_a_chave(self):
		pessoa = _pessoa('(21) 99540-2373')
		self.assertEqual(pessoa.telefone_chave, '2195402373')
		pessoa.telefone_whatsapp = '(31) 98888-7777'
		pessoa.save(update_fields=['telefone_whatsapp'])
		pessoa.refresh_from_db()
		self.assertEqual(pessoa.telefone_chave, '3188887777')


class UnicidadeTests(TestCase):
	def test_banco_recusa_o_mesmo_numero_em_outro_formato(self):
		_pessoa('21995402373')
		with self.assertRaises(IntegrityError), transaction.atomic():
			_pessoa('5521995402373', nome='Outra')

	def test_busca_acha_por_qualquer_formato(self):
		ana = _pessoa('(21) 99540-2373')
		self.assertEqual(find_pessoa_by_phone('552195402373'), ana)
		self.assertIsNone(find_pessoa_by_phone('552195402373', exclude_pk=ana.pk))
		self.assertEqual(ids_por_telefone('5521995402373'), [ana.pk])

	def test_webhook_simultaneo_usa_o_cadastro_que_ganhou_a_corrida(self):
		ana = _pessoa('21995402373')
		# Simula a outra mensagem: quando esta procurou, a pessoa ainda nao existia.
		with patch('apps.acolhimento.phone_utils.find_pessoa_by_phone', side_effect=[None, ana]):
			pessoa, criada = criar_ou_obter_pelo_telefone(
				'5521995402373', nome='Contato', telefone_whatsapp='21995402373', primeira_vez=True,
				como_conheceu=PrimeiroContato.ComoConheceuChoices.OUTRO,
			)
		self.assertFalse(criada)
		self.assertEqual(pessoa, ana)
		self.assertEqual(PrimeiroContato.objects.count(), 1)


@override_settings(STORAGES=SIMPLE_STATIC_STORAGES)
class CliqueDuploTests(TestCase):
	def test_segundo_envio_do_cadastro_mostra_erro_em_vez_de_quebrar(self):
		admin = get_user_model().objects.create_user('adm_tel', password='x', is_staff=True)
		self.client.force_login(admin)
		dados = _dados_form('21977776666', nome='Joana')
		self.client.post(reverse('pessoas-novo'), dados)
		# O segundo envio passa da validacao (como numa corrida) e o banco recusa.
		with patch('apps.acolhimento.forms.find_pessoa_by_phone', return_value=None):
			resp = self.client.post(reverse('pessoas-novo'), dados)
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'Este número de WhatsApp já está cadastrado.')
		self.assertEqual(PrimeiroContato.objects.count(), 1)
