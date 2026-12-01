from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import Permission
from django.db import models

from apps.core.models import (
    PerfilUsuario,
    QrCodeDinamico,
    recebe_novos_contatos,
    salvar_telefone_do_usuario,
    telefone_do_usuario,
    telefone_validator,
)


User = get_user_model()
PERMISSAO_CONVERSAR_PESSOAS = 'acolhimento.pode_conversar_pessoas'


def get_conversar_pessoas_permission():
    return Permission.objects.filter(
        codename='pode_conversar_pessoas',
        content_type__app_label='acolhimento',
        content_type__model='primeirocontato',
    ).first()


def get_gabinete_permission():
    return Permission.objects.filter(
        codename='pode_ver_gabinete',
        content_type__app_label='acolhimento',
        content_type__model='registrogabinete',
    ).first()


def eh_pastor(user):
    """Perfil Pastor = a permissao do gabinete dada ao proprio usuario.

    Nao usa has_perm de proposito: o superusuario tem todas as permissoes e
    apareceria como pastor sem ter sido marcado.
    """
    return user.user_permissions.filter(
        codename='pode_ver_gabinete',
        content_type__app_label='acolhimento',
    ).exists()


class LoginForm(AuthenticationForm):
    """Formulario de login que aceita usuario ou e-mail e evita capitalizacao."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['username'].label = 'Usuário ou e-mail'
        self.fields['username'].widget.attrs.update({
            'autofocus': True,
            'autocapitalize': 'none',
            'autocomplete': 'username',
            'spellcheck': 'false',
        })


class UsernameMinusculoMixin:
    """Normaliza o username para minusculo (a unicidade e checada ja em minusculo)."""

    def clean_username(self):
        return (self.cleaned_data.get('username') or '').strip().lower()


class TelefoneUsuarioFormMixin:
    """Campo Telefone dos formularios de usuario.

    Fica no PerfilUsuario (o User do Django nao tem telefone): o form le e grava la.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['telefone'] = forms.CharField(
            label='Telefone',
            required=False,
            max_length=20,
            validators=[telefone_validator],
            help_text='Com DDD. Ex.: (31) 99999-9999',
            widget=forms.TextInput(attrs={
                'placeholder': '(31) 99999-9999',
                'inputmode': 'tel',
                'autocomplete': 'tel',
            }),
        )
        instance = getattr(self, 'instance', None)
        if instance is not None and instance.pk:
            self.fields['telefone'].initial = telefone_do_usuario(instance)

    def salvar_telefone(self, user):
        salvar_telefone_do_usuario(user, self.cleaned_data.get('telefone', ''))


class UsuarioPermissoesFormMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        permission_field = forms.BooleanField(
            label='Mensagens das pessoas',
            required=False,
        )
        pastor_field = forms.BooleanField(label='Pastor', required=False)
        rodizio_field = forms.BooleanField(label='Recebe novos contatos (rodizio)', required=False)
        alertas_field = forms.BooleanField(label='Recebe alertas do sistema', required=False)
        fields = self.fields.__class__()
        for field_name, field in self.fields.items():
            fields[field_name] = field
            if field_name == 'is_active':
                fields['pode_conversar_pessoas'] = permission_field
                fields['perfil_pastor'] = pastor_field
                fields['recebe_novos_contatos'] = rodizio_field
                fields['recebe_alertas_sistema'] = alertas_field
        self.fields = fields

        instance = getattr(self, 'instance', None)
        if instance and instance.pk:
            self.fields['pode_conversar_pessoas'].initial = instance.has_perm(PERMISSAO_CONVERSAR_PESSOAS)
            self.fields['perfil_pastor'].initial = eh_pastor(instance)
            self.fields['recebe_novos_contatos'].initial = recebe_novos_contatos(instance)
            self.fields['recebe_alertas_sistema'].initial = PerfilUsuario.objects.filter(
                usuario=instance, recebe_alertas_sistema=True,
            ).exists()

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('recebe_novos_contatos') and not (
            cleaned_data.get('pode_conversar_pessoas')
            or cleaned_data.get('perfil_pastor')
            or cleaned_data.get('is_staff')
            or getattr(self.instance, 'is_superuser', False)
        ):
            self.add_error(
                'recebe_novos_contatos',
                'Para entrar no rodizio, marque tambem "Mensagens das pessoas": quem recebe precisa conversar com a pessoa.',
            )
        if cleaned_data.get('recebe_alertas_sistema'):
            if not (cleaned_data.get('is_staff') or getattr(self.instance, 'is_superuser', False)):
                self.add_error(
                    'recebe_alertas_sistema',
                    'Os alertas do sistema sao so para quem tem "Acesso administrativo".',
                )
            elif 'telefone' in self.fields and not (cleaned_data.get('telefone') or '').strip():
                self.add_error(
                    'recebe_alertas_sistema',
                    'Para receber os alertas no WhatsApp, preencha o telefone do usuario.',
                )
        return cleaned_data

    def salvar_rodizio(self, user):
        PerfilUsuario.objects.update_or_create(
            usuario=user, defaults={
                'recebe_novos_contatos': bool(self.cleaned_data.get('recebe_novos_contatos')),
                'recebe_alertas_sistema': bool(self.cleaned_data.get('recebe_alertas_sistema')),
            },
        )

    def salvar_permissao_conversas(self, user):
        permission = get_conversar_pessoas_permission()
        if not permission:
            return

        if self.cleaned_data.get('pode_conversar_pessoas'):
            user.user_permissions.add(permission)
        else:
            user.user_permissions.remove(permission)

    def salvar_perfil_pastor(self, user):
        permission = get_gabinete_permission()
        if not permission:
            return

        if self.cleaned_data.get('perfil_pastor'):
            user.user_permissions.add(permission)
        else:
            user.user_permissions.remove(permission)


class UsuarioCreateForm(TelefoneUsuarioFormMixin, UsuarioPermissoesFormMixin, UsernameMinusculoMixin, forms.ModelForm):
    password1 = forms.CharField(label='Senha', widget=forms.PasswordInput)
    password2 = forms.CharField(label='Confirmar senha', widget=forms.PasswordInput)

    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'is_active', 'is_staff']

    def clean(self):
        cleaned_data = super().clean()
        password1 = cleaned_data.get('password1')
        password2 = cleaned_data.get('password2')

        if password1 and password2 and password1 != password2:
            self.add_error('password2', 'As senhas nao conferem.')

        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password1'])
        if commit:
            user.save()
            self.salvar_permissao_conversas(user)
            self.salvar_perfil_pastor(user)
            self.salvar_telefone(user)
            self.salvar_rodizio(user)
        return user


class UsuarioUpdateForm(TelefoneUsuarioFormMixin, UsuarioPermissoesFormMixin, UsernameMinusculoMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'is_active', 'is_staff']

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            self.salvar_permissao_conversas(user)
            self.salvar_perfil_pastor(user)
            self.salvar_telefone(user)
            self.salvar_rodizio(user)
        return user


class PerfilForm(TelefoneUsuarioFormMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email']

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            self.salvar_telefone(user)
        return user


def _campo_link_https(campo_modelo, **kwargs):
    """Link digitado sem esquema (ex.: pibvp.org.br) vira https:// (padrao do Django 6)."""
    if isinstance(campo_modelo, models.URLField):
        kwargs.setdefault('assume_scheme', 'https')
    return campo_modelo.formfield(**kwargs)


class QrCodeDinamicoForm(forms.ModelForm):
    """Cadastro/edicao de um QR Code dinamico (link fixo, destino reconfiguravel)."""

    class Meta:
        model = QrCodeDinamico
        formfield_callback = _campo_link_https
        fields = ['nome', 'destino', 'ativo', 'descricao']
        widgets = {
            'nome': forms.TextInput(attrs={
                'placeholder': 'Ex.: Cartaz da entrada',
                'autofocus': True,
            }),
            'destino': forms.URLInput(attrs={
                'placeholder': 'https://...',
                'autocapitalize': 'none',
                'spellcheck': 'false',
            }),
            'descricao': forms.Textarea(attrs={
                'rows': 3,
                'placeholder': 'Anotacoes internas (opcional).',
            }),
        }

    def clean_destino(self):
        return (self.cleaned_data.get('destino') or '').strip()
