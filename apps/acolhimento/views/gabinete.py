"""Gabinete pastoral: registro na ficha e agenda da semana."""
from datetime import date

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import get_object_or_404
from django.views import View
from django.views.generic import TemplateView

from apps.acolhimento.visibilidade import pessoas_visiveis
from apps.acolhimento import gabinete_agenda, gabinete_avisos
from apps.acolhimento.forms import RegistroGabineteForm
from apps.acolhimento.models import RegistroGabinete

from apps.acolhimento.views.comum import GabinetePermissaoMixin, redirect_ficha


class RegistroGabineteCreateView(LoginRequiredMixin, GabinetePermissaoMixin, View):
	"""Registra um gabinete (agendado/realizado) na ficha. Fica fora da timeline geral."""

	def post(self, request, pk):
		pessoa = get_object_or_404(pessoas_visiveis(request.user), pk=pk)
		form = RegistroGabineteForm(request.POST, usuario=request.user)
		if form.is_valid():
			registro = form.save(commit=False)
			registro.pessoa = pessoa
			registro.criado_por = request.user
			registro.save()
			messages.success(request, f'{registro.get_tipo_display()} registrado.')
			if registro.tipo == RegistroGabinete.Tipo.AGENDADO:
				gabinete_avisos.avisar_agendamento(registro, request.user)
				for aviso in (registro.aviso_pessoa, registro.aviso_pastor):
					if aviso:
						messages.info(request, aviso)
		else:
			erros = '; '.join(erro for lista in form.errors.values() for erro in lista)
			messages.error(request, f'Nao foi possivel registrar o gabinete. {erros}'.strip())
		return redirect_ficha(pessoa.pk, 'gabinete')


class GabineteAgendaView(LoginRequiredMixin, GabinetePermissaoMixin, TemplateView):
	"""Agenda da semana do gabinete: por dia e horario, com a situacao de cada agendamento."""

	template_name = 'gabinete_agenda.html'

	def get_context_data(self, **kwargs):
		from apps.core.forms import eh_pastor

		context = super().get_context_data(**kwargs)
		user = self.request.user
		try:
			referencia = date.fromisoformat((self.request.GET.get('semana') or '').strip())
		except ValueError:
			referencia = None
		# Pastor ve primeiro os proprios gabinetes; quem administra ve todos.
		padrao = 'meus' if eh_pastor(user) and not (user.is_staff or user.is_superuser) else 'todos'
		quem = (self.request.GET.get('quem') or padrao).strip()
		quem = quem if quem in ('meus', 'todos') else padrao
		context['agenda'] = gabinete_agenda.semana(
			user, referencia, so_do_pastor=user if quem == 'meus' else None,
		)
		context['quem'] = quem
		return context
