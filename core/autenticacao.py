"""Login pelo SIAPE, senha inicial (SIAPE + primeiro nome) e troca obrigatória no 1º acesso.

Contas criadas a partir do inventário de servidores (comando importar_inventario)
entram com o SIAPE como usuário e a senha inicial SIAPE + primeiro nome
(ex.: 1630306Marcel). Enquanto `perfil.trocar_senha` estiver marcado, a senha
inicial é aceita sem diferenciar maiúsculas e acentos, e o middleware leva a
pessoa direto para a troca de senha antes de qualquer outra tela.
"""
import unicodedata

from django import forms
from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm
from django.contrib.auth.models import User
from django.core.cache import cache
from django.shortcuts import redirect

TENTATIVAS_MAX = 8
JANELA_SEG = 15 * 60


def normalizar(texto):
    texto = unicodedata.normalize('NFKD', str(texto or ''))
    return ''.join(c for c in texto if not unicodedata.combining(c)).replace(' ', '').lower()


def primeiro_nome(nome):
    partes = str(nome or '').split()
    return partes[0] if partes else ''


def senha_inicial(matricula, nome):
    return f'{str(matricula).strip()}{primeiro_nome(nome)}'


class MatriculaBackend(ModelBackend):
    """Aceita o SIAPE no lugar do usuário e, no primeiro acesso, a senha inicial
    sem exigir maiúsculas ou acentos exatos."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        if not username or password is None:
            return None
        username = username.strip()
        user = User.objects.filter(username__iexact=username).first()
        if user is None and username.isdigit():
            user = User.objects.filter(perfil__matricula=username).first()
        if user is None or not self.user_can_authenticate(user):
            return None
        if user.check_password(password):
            return user
        perfil = getattr(user, 'perfil', None)
        if (perfil and perfil.trocar_senha and perfil.matricula
                and normalizar(password) == normalizar(senha_inicial(perfil.matricula, perfil.nome_completo))):
            return user
        return None


class LoginForm(AuthenticationForm):
    """Login com limite de tentativas por usuário e por endereço IP."""

    error_messages = {
        **AuthenticationForm.error_messages,
        'invalid_login': 'Usuário (ou SIAPE) ou senha incorretos. Confira e tente de novo.',
    }

    def _chaves(self):
        usuario = normalizar(self.data.get('username', ''))[:60]
        ip = (self.request.META.get('REMOTE_ADDR', '') if self.request else '')
        return [f'login-falhas:u:{usuario}', f'login-falhas:ip:{ip}']

    def clean(self):
        chaves = self._chaves()
        if any((cache.get(k) or 0) >= TENTATIVAS_MAX for k in chaves[:1]) or \
                (cache.get(chaves[1]) or 0) >= TENTATIVAS_MAX * 4:
            raise forms.ValidationError(
                'Muitas tentativas sem sucesso. Aguarde 15 minutos e tente de novo, '
                'ou use "Esqueci minha senha".', code='bloqueado')
        try:
            return super().clean()
        except forms.ValidationError:
            for k in chaves:
                cache.set(k, (cache.get(k) or 0) + 1, JANELA_SEG)
            raise


class TrocaSenhaView(auth_views.PasswordChangeView):
    template_name = 'registration/password_change.html'
    success_url = '/senha/ok/'

    def _primeiro_acesso(self):
        perfil = getattr(self.request.user, 'perfil', None) if hasattr(self.request.user, 'perfil') else None
        return bool(perfil and perfil.trocar_senha)

    def get_form_class(self):
        # No primeiro acesso a pessoa já provou a senha inicial no login: não pede de novo.
        return SetPasswordForm if self._primeiro_acesso() else super().get_form_class()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['primeiro_acesso'] = self._primeiro_acesso()
        return ctx

    def form_valid(self, form):
        resposta = super().form_valid(form)
        perfil = getattr(self.request.user, 'perfil', None)
        if perfil and perfil.trocar_senha:
            perfil.trocar_senha = False
            perfil.save(update_fields=['trocar_senha'])
            messages.success(self.request, 'Senha criada. Bem-vindo ao sistema!')
            return redirect('selecionar_modulo')
        return resposta


LIVRES = ('/senha/', '/logout/', '/static/', '/media/', '/healthz')


class TrocaSenhaObrigatoriaMiddleware:
    """Enquanto a senha inicial não for trocada, só a tela de troca e o logout abrem."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and not request.path.startswith(LIVRES):
            perfil = getattr(user, 'perfil', None) if hasattr(user, 'perfil') else None
            if perfil is not None and perfil.trocar_senha:
                return redirect('password_change')
        return self.get_response(request)
