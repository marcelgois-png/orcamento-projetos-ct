"""Paginação das listas longas (despesas, transferências, recursos, usuários...)."""
from django.core.paginator import Paginator

POR_PAGINA = 100
OPCOES_POR_PAGINA = (50, 100, 200, 500)


def paginar(request, itens, por_pagina=POR_PAGINA):
    """Página pedida em ?pagina= (ou ?page=), com ?por_pagina= opcional.

    Filtros e ordenação continuam na querystring: o bloco
    templates/includes/paginacao.html troca só o número da página.
    """
    try:
        n = int(request.GET.get('por_pagina') or por_pagina)
    except (TypeError, ValueError):
        n = por_pagina
    if n not in OPCOES_POR_PAGINA:
        n = por_pagina
    paginador = Paginator(itens, n)
    return paginador.get_page(request.GET.get('pagina') or request.GET.get('page'))
