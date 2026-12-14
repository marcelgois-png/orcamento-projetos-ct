"""Módulo de Gestão: visão geral, perfis e senhas/acesso.

As telas de Usuários e Setores continuam em core/views.py (gestao_usuario_* e
gestao_setor_*), agora dentro da casca deste módulo (templates/base_gestao.html).
"""
import functools

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.http import require_POST

from .acesso import (MSG_SEM_PERMISSAO, PERFIS_GESTAO_FIN, PERFIS_GESTAO_IRP,
                     acessa_gestao, gere_setores, pode_gerir_usuario, perfis_atribuiveis)
from .models import (PERFIL_POR_TIPO_COMPLETO, PERFIL_TIPO_CHOICES, TIPO_SETOR_CHOICES,
                     TIPOS_SETOR_SEM_RESPOSTA, PerfilUsuario, Setor)


def gestao_required(view_func):
    """Entrada no módulo de Gestão: Administrador, Assessor, Diretor e Gestor Financeiro."""
    @functools.wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if acessa_gestao(request.user):
            return view_func(request, *args, **kwargs)
        messages.error(request, 'Acesso restrito à gestão do sistema.')
        return redirect('selecionar_modulo')
    return wrapper


def setores_required(view_func):
    """Cadastro de setores: Administrador, Assessor e Diretor."""
    @functools.wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if gere_setores(request.user):
            return view_func(request, *args, **kwargs)
        messages.error(request, 'O cadastro de setores é feito pela Direção e pelo Assessor de Planejamento.')
        return redirect('gestao_sistema' if acessa_gestao(request.user) else 'selecionar_modulo')
    return wrapper


# O que cada perfil faz, para a tela de Perfis.
DESCRICAO_PERFIL = {
    'admin': ('Acesso total a todos os módulos.', ['IRP', 'Orçamento', 'Gestão'],
              ['Tudo o que os demais perfis fazem', 'Define senhas e atribui o perfil Administrador']),
    'gestor_irp': ('Cria e acompanha as IRPs e as licitações.', ['IRP', 'Gestão'],
                   ['Cria IRPs, itens e importações', 'Acompanha resultados e licitações',
                    'Cadastra setores e contas do módulo IRP']),
    'diretor_centro': ('Mesmas funções do Assessor e homologa os setores administrativos e as coordenações.',
                       ['IRP', 'Gestão'],
                       ['Tudo o que o Assessor faz', 'Homologa os setores ligados à Direção']),
    'aprovador_setor': ('Chefia de departamento, coordenação ou setor administrativo.', ['IRP'],
                        ['Homologa as intenções do seu setor e dos subsetores']),
    'respondente': ('Servidor que informa as necessidades do seu setor.', ['IRP'],
                    ['Responde às IRPs abertas pelo seu setor (ou pelos setores adicionais)']),
    'gestor_financeiro': ('Cuida da execução orçamentária.', ['Orçamento', 'Gestão'],
                          ['Registra recursos, despesas e transferências',
                           'Mantém os cadastros de listas do Orçamento', 'Cadastra contas financeiras']),
    'ordenador_despesa': ('Acompanha e autoriza a execução orçamentária.', ['Orçamento'],
                          ['Acessa recursos, despesas e transferências do Orçamento']),
}


def _situacao(u):
    if u.is_active:
        perfil = getattr(u, 'perfil', None) if hasattr(u, 'perfil') else None
        return 'primeiro' if (perfil and perfil.trocar_senha) else 'ativa'
    return 'aguardando' if u.last_login is None else 'desativada'


@gestao_required
def gestao_sistema(request):
    usuarios = User.objects.all()
    total = usuarios.count()
    ativas = usuarios.filter(is_active=True).count()
    primeiro_acesso = usuarios.filter(is_active=True, perfil__trocar_senha=True).count()
    aguardando = usuarios.filter(is_active=False, last_login__isnull=True).count()
    desativadas = usuarios.filter(is_active=False, last_login__isnull=False).count()

    contagem = dict(PerfilUsuario.objects.filter(usuario__is_active=True)
                    .values_list('perfil_tipo').annotate(n=Count('id')))
    por_perfil = [{'chave': k, 'rotulo': r, 'n': contagem.get(k, 0)} for k, r in PERFIL_TIPO_CHOICES]
    maior = max([p['n'] for p in por_perfil] + [1])
    for p in por_perfil:
        p['pct'] = round(100 * p['n'] / maior)

    # Pendências que travam o fluxo das IRPs
    sem_perfil = User.objects.filter(is_active=True).filter(
        Q(perfil__isnull=True) | Q(perfil__setor__isnull=True)).order_by('username')
    em_setor_inativo = (PerfilUsuario.objects.filter(usuario__is_active=True, setor__ativo=False)
                        .select_related('usuario', 'setor').order_by('nome_completo'))
    homologadores = PerfilUsuario.objects.filter(usuario__is_active=True, perfil_tipo='aprovador_setor')
    sem_chefia = (Setor.objects.filter(ativo=True, tipo='departamento')
                  .exclude(pk__in=homologadores.values('setor'))
                  .order_by('nome'))

    setores_por_tipo = dict(Setor.objects.filter(ativo=True).values_list('tipo').annotate(n=Count('id')))
    setores = [{'rotulo': r, 'n': setores_por_tipo.get(k, 0)} for k, r in TIPO_SETOR_CHOICES]

    return render(request, 'core/gestao/sistema_home.html', {
        'total': total, 'ativas': ativas, 'primeiro_acesso': primeiro_acesso, 'aguardando': aguardando, 'desativadas': desativadas,
        'total_setores': sum(setores_por_tipo.values()),
        'por_perfil': por_perfil, 'setores': setores,
        'sem_perfil': sem_perfil, 'em_setor_inativo': em_setor_inativo, 'sem_chefia': sem_chefia,
    })


@gestao_required
def gestao_perfis(request):
    contagem = dict(PerfilUsuario.objects.filter(usuario__is_active=True)
                    .values_list('perfil_tipo').annotate(n=Count('id')))
    quem_atribui = {}
    for k, _ in PERFIL_TIPO_CHOICES:
        quem = ['Administrador']
        if k in PERFIS_GESTAO_IRP:
            quem += ['Assessor de Planejamento', 'Diretor de Centro']
        if k in PERFIS_GESTAO_FIN:
            quem += ['Gestor Financeiro']
        quem_atribui[k] = quem
    perfis = []
    for k, rotulo in PERFIL_TIPO_CHOICES:
        desc, modulos, acoes = DESCRICAO_PERFIL.get(k, ('', [], []))
        perfis.append({'chave': k, 'rotulo': rotulo, 'desc': desc, 'modulos': modulos, 'acoes': acoes,
                       'n': contagem.get(k, 0), 'quem_atribui': quem_atribui[k]})
    matriz = [{'rotulo': r, 'celulas': [k in PERFIL_POR_TIPO_COMPLETO.get(t, []) for k, _ in PERFIL_TIPO_CHOICES],
               'responde': t not in TIPOS_SETOR_SEM_RESPOSTA}
              for t, r in TIPO_SETOR_CHOICES]
    return render(request, 'core/gestao/perfis.html', {
        'perfis': perfis, 'matriz': matriz, 'colunas': PERFIL_TIPO_CHOICES,
        'meus_perfis': perfis_atribuiveis(request.user),
    })


@gestao_required
def gestao_acesso(request):
    usuarios = (User.objects.select_related('perfil__setor')
                .order_by('is_active', 'perfil__nome_completo', 'username'))
    linhas = []
    for u in usuarios:
        perfil = getattr(u, 'perfil', None)
        linhas.append({
            'u': u, 'nome': (perfil.nome_completo if perfil else '') or u.username,
            'setor': perfil.setor if perfil else None,
            'perfil': perfil.get_perfil_tipo_display() if perfil else '—',
            'situacao': _situacao(u), 'pode': pode_gerir_usuario(request.user, u) and u.pk != request.user.pk,
        })
    cont = {s: sum(1 for l in linhas if l['situacao'] == s) for s in ('ativa', 'primeiro', 'aguardando', 'desativada')}
    return render(request, 'core/gestao/acesso.html', {'linhas': linhas, 'cont': cont})


@gestao_required
@require_POST
def gestao_enviar_link(request, pk):
    """Envia o link de ativação (conta nova) ou de redefinição de senha (conta ativa)."""
    alvo = get_object_or_404(User, pk=pk)
    if not pode_gerir_usuario(request.user, alvo):
        messages.error(request, MSG_SEM_PERMISSAO)
        return redirect('gestao_acesso')
    situacao = _situacao(alvo)
    if situacao == 'primeiro':
        situacao = 'ativa'
    if situacao == 'desativada':
        messages.error(request, 'A conta está desativada. Reative-a antes de enviar um link de senha.')
        return redirect('gestao_acesso')
    if not alvo.email:
        messages.error(request, f'"{alvo.username}" não tem e-mail cadastrado.')
        return redirect('gestao_acesso')

    uid = urlsafe_base64_encode(force_bytes(alvo.pk))
    token = default_token_generator.make_token(alvo)
    if situacao == 'aguardando':
        link = request.build_absolute_uri(f'/ativar-conta/{uid}/{token}/')
        assunto = 'Ative sua conta – Financeiro CT/UFPB'
        texto = ('Sua conta no sistema Financeiro CT/UFPB está pronta.\n'
                 'Para ativá-la e definir sua senha, use o link abaixo (válido por 24 horas):')
    else:
        link = request.build_absolute_uri(f'/recuperar-senha/confirmar/{uid}/{token}/')
        assunto = 'Redefinição de senha – Financeiro CT/UFPB'
        texto = ('A gestão do sistema enviou a você um link para definir uma nova senha.\n'
                 'Use o link abaixo (válido por 24 horas):')
    try:
        send_mail(assunto, f'Olá, {alvo.username},\n\n{texto}\n\n{link}\n\n'
                           'Atenciosamente,\nDireção do CT/UFPB', None, [alvo.email], fail_silently=False)
    except Exception as e:  # noqa: BLE001 — o erro do servidor de e-mail é mostrado à gestão
        messages.warning(request, f'Não foi possível enviar o e-mail para {alvo.email}: {e}')
        return redirect('gestao_acesso')
    tipo = 'de ativação' if situacao == 'aguardando' else 'de redefinição de senha'
    messages.success(request, f'Link {tipo} enviado para {alvo.email}.')
    return redirect('gestao_acesso')
