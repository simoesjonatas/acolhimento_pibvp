"""Permissoes, mixins e funcoes usadas por mais de uma tela do acolhimento."""
import logging

from django.contrib.auth.mixins import UserPassesTestMixin
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse

from apps.acolhimento.models import (
	ConviteQuestionario,
	InteracaoAcolhimento,
	OpcaoComoConheceu,
	PrimeiroContato,
	Questionario,
)


PERMISSAO_CONVERSAR_PESSOAS = 'acolhimento.pode_conversar_pessoas'


PERMISSAO_GABINETE = 'acolhimento.pode_ver_gabinete'


logger = logging.getLogger(__name__)


def pode_conversar_pessoas(user):
	return user.is_staff or user.is_superuser or user.has_perm(PERMISSAO_CONVERSAR_PESSOAS)


def pode_ver_questionario(user):
	return pode_conversar_pessoas(user)


def redirect_ficha(pessoa_pk, aba=None):
	"""Volta para a ficha da pessoa ja na aba onde a acao aconteceu."""
	url = reverse('pessoas-detalhe', kwargs={'pk': pessoa_pk})
	return redirect(f'{url}?aba={aba}' if aba else url)


def pode_ver_gabinete(user):
	"""Gabinete pastoral: so administradores e quem tem o perfil Pastor."""
	return user.is_staff or user.is_superuser or user.has_perm(PERMISSAO_GABINETE)


CONVITE_SO_PARTICIPANTE_ERROR = (
	'O questionario de membresia so pode ser gerado quando a pessoa esta no status Ingressante.'
)


def eh_questionario_membresia(questionario):
	membresia = Questionario.membresia()
	return membresia is not None and membresia.pk == questionario.pk


def motivo_bloqueio_convite(pessoa, questionario):
	"""Mensagem de bloqueio para gerar o link do questionario para a pessoa, ou None.

	So o questionario de membresia depende do status (ele nasce quando a pessoa vira
	Participante). Os demais podem ir para qualquer pessoa, ex.: o convite do cafe com o
	pastor para quem esta em acompanhamento.
	"""
	if pessoa.status != PrimeiroContato.StatusAcolhimento.PARTICIPANTE and eh_questionario_membresia(questionario):
		return CONVITE_SO_PARTICIPANTE_ERROR
	return None


def convite_membresia(pessoa, usuario):
	"""Garante o convite do questionario de membresia da pessoa.

	Retorna `(convite, criado)`. Reaproveita um convite pendente em vez de duplicar
	links e devolve `(None, False)` quando nao ha questionario de membresia ativo
	com perguntas.
	"""
	questionario = Questionario.membresia()
	if questionario is None or not questionario.perguntas.exists():
		return None, False

	convites = ConviteQuestionario.objects.filter(pessoa=pessoa, questionario=questionario)
	existente = (
		convites.filter(status=ConviteQuestionario.StatusConvite.PENDENTE).first()
		or convites.first()
	)
	if existente is not None:
		return existente, False

	with transaction.atomic():
		convite = ConviteQuestionario.objects.create(
			questionario=questionario,
			pessoa=pessoa,
			criado_por=usuario,
		)
		InteracaoAcolhimento.objects.create(
			pessoa=pessoa,
			tipo=InteracaoAcolhimento.TipoInteracao.OBSERVACAO,
			descricao=f'Link do questionario "{questionario.titulo}" gerado para preenchimento.',
		)
	return convite, True


class MensagensPermissaoMixin(UserPassesTestMixin):
	raise_exception = True

	def test_func(self):
		return self.request.user.is_staff or self.request.user.is_superuser


class AdminPermissaoMixin(UserPassesTestMixin):
	"""Restringe a view a administradores (staff/superuser).

	Sem `raise_exception`: usuario anonimo e redirecionado para o login e
	usuario logado sem permissao recebe 403.
	"""

	def test_func(self):
		user = self.request.user
		return user.is_staff or user.is_superuser


class SuperAdminPermissaoMixin(UserPassesTestMixin):
	"""Restringe a view a administradores superuser."""

	def test_func(self):
		return self.request.user.is_superuser


class ConversasPessoasPermissaoMixin(UserPassesTestMixin):
	raise_exception = True

	def test_func(self):
		return pode_conversar_pessoas(self.request.user)


class GabinetePermissaoMixin(UserPassesTestMixin):
	raise_exception = True

	def test_func(self):
		return pode_ver_gabinete(self.request.user)


def como_conheceu_filtro_choices():
	"""Opcoes de "Como conheceu" para filtros (inclui as desativadas: ha cadastros antigos)."""
	return list(OpcaoComoConheceu.objects.order_by('ordem', 'id').values_list('valor', 'rotulo'))
