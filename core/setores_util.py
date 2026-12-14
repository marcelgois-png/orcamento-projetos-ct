"""Utilitários para manutenção do cadastro de setores."""
from django.db import IntegrityError, transaction


def transferir_vinculos(antigo, novo):
    """Move para `novo` tudo o que aponta para `antigo`: subsetores, usuários
    (setor principal e adicionais), respostas de IRP, homologações e, se o app
    de orçamento estiver instalado, recursos e despesas.

    Registros que colidiriam com uma restrição de unicidade já existente no
    setor novo ficam no antigo e são contados em `conflitos`.
    Retorna um dicionário com as contagens por tipo de vínculo.
    """
    from core.models import HomologacaoSetor, PerfilUsuario, Resposta, Setor

    contagem = {}

    def mover(rotulo, qs, campo):
        movidos = conflitos = 0
        for obj in qs:
            setattr(obj, campo, novo)
            try:
                with transaction.atomic():
                    obj.save(update_fields=[campo])
                movidos += 1
            except IntegrityError:
                conflitos += 1
        contagem[rotulo] = {'movidos': movidos, 'conflitos': conflitos}

    mover('subsetores', Setor.objects.filter(pai=antigo).exclude(pk=novo.pk), 'pai')
    mover('usuarios', PerfilUsuario.objects.filter(setor=antigo), 'setor')
    mover('respostas', Resposta.objects.filter(setor=antigo), 'setor')
    mover('homologacoes', HomologacaoSetor.objects.filter(setor_raiz=antigo), 'setor_raiz')

    adicionais = 0
    for perfil in PerfilUsuario.objects.filter(setores_adicionais=antigo):
        perfil.setores_adicionais.remove(antigo)
        if perfil.setor_id != novo.pk:
            perfil.setores_adicionais.add(novo)
        adicionais += 1
    contagem['setores_adicionais'] = {'movidos': adicionais, 'conflitos': 0}

    try:
        from orcamento.models import Despesa, RecursoOrcamentario
    except ImportError:  # app de orçamento ausente
        return contagem
    mover('recursos', RecursoOrcamentario.objects.filter(setor=antigo), 'setor')
    mover('despesas', Despesa.objects.filter(setor=antigo), 'setor')
    return contagem


def resumo_vinculos(contagem):
    partes = []
    for rotulo, c in contagem.items():
        if c['movidos'] or c['conflitos']:
            txt = f"{c['movidos']} {rotulo.replace('_', ' ')}"
            if c['conflitos']:
                txt += f" ({c['conflitos']} em conflito, mantidos no setor antigo)"
            partes.append(txt)
    return ', '.join(partes) or 'nenhum vínculo'
