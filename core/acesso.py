"""Regras do módulo de Gestão: quem entra, quem gere quem e quem atribui cada perfil.

- Administrador (ou superusuário): tudo.
- Assessor de Planejamento e Diretor de Centro: contas com perfis do módulo IRP
  (Assessor, Diretor, Chefia Setorial, Respondente) e setores.
- Gestor Financeiro: contas com perfis financeiros (Gestor Financeiro e
  Ordenador de Despesa).
"""
from .models import PERFIL_POR_TIPO_COMPLETO, PERFIL_TIPO_CHOICES

PERFIS_GESTAO_IRP = ('gestor_irp', 'diretor_centro', 'aprovador_setor', 'respondente')
PERFIS_GESTAO_FIN = ('gestor_financeiro', 'ordenador_despesa')


def perfil_tipo(user):
    try:
        return user.perfil.perfil_tipo
    except Exception:
        return None


def e_gestor_pleno(user):
    """Superusuário ou perfil Administrador: pode tudo na gestão de contas."""
    return bool(user and user.is_authenticated and (user.is_superuser or perfil_tipo(user) == 'admin'))


def acessa_gestao(user):
    """Quem entra no módulo de Gestão."""
    return bool(user and user.is_authenticated and (
        e_gestor_pleno(user) or perfil_tipo(user) in ('gestor_irp', 'diretor_centro', 'gestor_financeiro')))


def gere_setores(user):
    """Cadastro de setores: Administrador, Assessor e Diretor."""
    return bool(user and user.is_authenticated and (
        e_gestor_pleno(user) or perfil_tipo(user) in ('gestor_irp', 'diretor_centro')))


def perfis_atribuiveis(ator):
    """Perfis que `ator` pode dar a alguém, na ordem de PERFIL_TIPO_CHOICES."""
    if e_gestor_pleno(ator):
        permitidos = {k for k, _ in PERFIL_TIPO_CHOICES}
    else:
        pt = perfil_tipo(ator)
        permitidos = set()
        if pt in ('gestor_irp', 'diretor_centro'):
            permitidos |= set(PERFIS_GESTAO_IRP)
        if pt == 'gestor_financeiro':
            permitidos |= set(PERFIS_GESTAO_FIN)
    return [k for k, _ in PERFIL_TIPO_CHOICES if k in permitidos]


def perfil_por_tipo_para(ator):
    """Mapa tipo de setor → perfis que `ator` pode atribuir naquele tipo."""
    pode = set(perfis_atribuiveis(ator))
    return {tipo: [p for p in perfis if p in pode] for tipo, perfis in PERFIL_POR_TIPO_COMPLETO.items()}


def pode_gerir_usuario(ator, alvo):
    """Se `ator` pode editar, desativar ou apagar a conta `alvo`.

    - ninguém além de um superusuário mexe em um superusuário;
    - só o gestor pleno (superusuário ou Administrador) mexe em um Administrador.
    """
    if alvo.is_superuser and not ator.is_superuser:
        return False
    if perfil_tipo(alvo) == 'admin' and not e_gestor_pleno(ator):
        return False
    if e_gestor_pleno(ator) or alvo.pk == ator.pk:
        return True
    # Os demais gestores só cuidam das contas da sua área (IRP ou financeira).
    pt = perfil_tipo(alvo)
    return pt is None or pt in perfis_atribuiveis(ator)


def motivo_para_nao_apagar(ator, alvo):
    """Mensagem explicando por que `alvo` não pode ser apagado, ou None.

    Apagar uma conta apaga em cascata as respostas de IRP dela; por isso quem
    já enviou respostas só pode ser desativado.
    """
    if not pode_gerir_usuario(ator, alvo):
        return MSG_SEM_PERMISSAO
    if alvo.respostas.filter(respondida_em__isnull=False).exists():
        nome = getattr(getattr(alvo, 'perfil', None), 'nome_completo', None) or alvo.username
        return (f'"{nome}" já enviou respostas de IRP. Apagar a conta apagaria essas respostas; '
                f'desative a conta em vez de apagá-la.')
    return None


MSG_SEM_PERMISSAO = ('Você não pode alterar esta conta: ela é de administrador, de superusuário '
                     'ou de outra área (IRP ou financeira). Peça a um administrador.')
