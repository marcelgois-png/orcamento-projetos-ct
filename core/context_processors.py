"""Variáveis de permissão usadas nos menus (core/acesso.py define as regras)."""
from .acesso import acessa_gestao, gere_setores


def gestao(request):
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        return {}
    return {'acessa_gestao': acessa_gestao(user), 'gere_setores': gere_setores(user)}
