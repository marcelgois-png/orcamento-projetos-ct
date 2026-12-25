import io
import csv
import hashlib
import re
import unicodedata
from decimal import Decimal, InvalidOperation
import json
from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Sum, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from core.models import HomologacaoSetorItem, Pregao, PregaoItem, Setor
from core.paginacao import paginar
from core.rubricas import rubrica_normalizada
from core.views import gestor_financeiro_pleno_required, gestor_financeiro_required

from .models import (
    RecursoOrcamentario, Transferencia, Despesa,
    Pdi, PdiPerspectiva, PdiObjetivoEstrategico, PdiIndicador,
    NaturezaRecurso, Rubrica, OrigemRecurso, SituacaoDespesa,
    RegistroPrecoVigente, RegistroPrecoItem,
)
from .forms import (
    RecursoOrcamentarioForm, TransferenciaForm, DespesaForm,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _anos_disponiveis():
    """Retorna anos de 2020 ao corrente, mais quaisquer anos já cadastrados fora do range."""
    from datetime import date
    ano_atual = date.today().year
    fixos = set(range(2020, ano_atual + 1))
    existentes = set(
        RecursoOrcamentario.objects.values_list('ano_fiscal', flat=True).distinct()
    )
    return sorted(fixos | existentes)


def _setor_catalog_label(setor):
    if not setor:
        return ''
    base = f'{setor.sigla} — {setor.nome}' if setor.sigla else setor.nome
    return f'{base} ({setor.codigo})' if setor.codigo else base


def _filtros_dashboard(request):
    """Lê os filtros da querystring. Valores malformados (ex.: ?ano=abc, ?setor=x)
    são descartados — equivalem a "sem filtro" — em vez de gerar erro 500."""
    anos = []
    for valor in request.GET.getlist('ano'):
        valor = str(valor).strip()
        if valor.isdigit() and len(valor) == 4 and valor not in anos:
            anos.append(valor)
    setor = str(request.GET.get('setor', '')).strip()
    return {
        'ano':      anos,
        'natureza': request.GET.get('natureza', '').strip(),
        'rubrica':  request.GET.get('rubrica', '').strip(),
        'origem':   request.GET.get('origem', '').strip(),
        'setor':    setor if setor.isdigit() else '',
    }


def _aplicar_filtros_recursos(qs, filtros):
    if filtros['ano']:
        qs = qs.filter(ano_fiscal__in=filtros['ano'])
    if filtros['natureza']:
        qs = qs.filter(natureza__iexact=filtros['natureza'])
    if filtros['rubrica']:
        qs = qs.filter(rubrica=filtros['rubrica'])
    if filtros['origem']:
        qs = qs.filter(origem_recurso=filtros['origem'])
    if filtros['setor']:
        qs = qs.filter(setor__pk=filtros['setor'])
    return qs


def _aplicar_filtros_despesa(qs, filtros):
    from django.db.models import Q
    if filtros['ano']:
        qs = qs.filter(data_despesa__year__in=filtros['ano'])
    if filtros['natureza']:
        qs = qs.filter(natureza__iexact=filtros['natureza'])
    if filtros['rubrica']:
        qs = qs.filter(rubrica=filtros['rubrica'])
    if filtros['origem']:
        qs = qs.filter(recurso__origem_recurso=filtros['origem'])
    if filtros['setor']:
        qs = qs.filter(
            Q(setor__pk=filtros['setor']) | Q(recurso__setor__pk=filtros['setor'])
        )
    return qs


def _dashboard_natureza_key(natureza):
    valor = str(natureza or '').strip().lower()
    if 'capital' in valor:
        return 'capital'
    if 'custeio' in valor:
        return 'custeio'
    return valor


def _dashboard_setor_label(setor):
    if not setor:
        return 'Sem setor'
    return setor.sigla or setor.nome or 'Sem setor'


def _saldos_recursos(recursos):
    ids = [r.pk for r in recursos]
    zero = Decimal('0')
    if not ids:
        return {}

    entradas = {
        row['destino_id']: row['total'] or zero
        for row in Transferencia.objects.filter(status='realizada', destino_id__in=ids)
        .values('destino_id')
        .annotate(total=Sum('valor'))
    }
    saidas = {
        row['origem_id']: row['total'] or zero
        for row in Transferencia.objects.filter(status='realizada', origem_id__in=ids)
        .values('origem_id')
        .annotate(total=Sum('valor'))
    }
    situacoes_sem_impacto = SituacaoDespesa.chaves_sem_impacto()
    despesas = {
        row['recurso_id']: row['total'] or zero
        for row in Despesa.objects.exclude(situacao__in=situacoes_sem_impacto)
        .filter(recurso_id__in=ids)
        .values('recurso_id')
        .annotate(total=Sum('valor_comprometido'))
    }

    saldos = {}
    for recurso in recursos:
        saldos[recurso.pk] = (
            (recurso.valor_orcamentario or zero)
            + entradas.get(recurso.pk, zero)
            - saidas.get(recurso.pk, zero)
            - despesas.get(recurso.pk, zero)
        )
    return saldos


def _totais_recursos(recursos):
    """Totais de um conjunto de recursos, coerentes com RecursoOrcamentario.saldo_atual:

    - orcado = dotações + transferências recebidas − enviadas (as transferências entre
      dois recursos do próprio conjunto se anulam);
    - comprometido = despesas vinculadas a esses recursos, exceto situações sem impacto;
    - saldo = soma dos saldos = orcado − comprometido."""
    zero = Decimal('0')
    ids = [r.pk for r in recursos]
    saldos = _saldos_recursos(recursos)
    if not ids:
        return {'orcado': zero, 'comprometido': zero, 'saldo': zero, 'saldos': saldos}
    entradas = (Transferencia.objects.filter(status='realizada', destino_id__in=ids)
                .exclude(origem_id__in=ids).aggregate(t=Sum('valor'))['t'] or zero)
    saidas = (Transferencia.objects.filter(status='realizada', origem_id__in=ids)
              .exclude(destino_id__in=ids).aggregate(t=Sum('valor'))['t'] or zero)
    orcado = sum((r.valor_orcamentario or zero for r in recursos), zero) + entradas - saidas
    comprometido = (Despesa.objects.exclude(situacao__in=SituacaoDespesa.chaves_sem_impacto())
                    .filter(recurso_id__in=ids).aggregate(t=Sum('valor_comprometido'))['t'] or zero)
    return {'orcado': orcado, 'comprometido': comprometido,
            'saldo': sum(saldos.values(), zero), 'saldos': saldos}


# ── Dashboard público ─────────────────────────────────────────────────────────

def orcamento_dashboard(request):
    filtros = _filtros_dashboard(request)
    anos_selecionados = filtros['ano']

    recursos_qs = _aplicar_filtros_recursos(
        RecursoOrcamentario.objects.select_related('setor'),
        filtros
    )
    recursos_lista = list(recursos_qs)
    rec_ids = [r.pk for r in recursos_lista]
    sem_impacto = SituacaoDespesa.chaves_sem_impacto()

    # Despesas consideradas = as que deduzem do saldo dos recursos filtrados (mesma
    # regra de RecursoOrcamentario.saldo_atual). Assim saldo = orçado − comprometido.
    despesas_qs = (
        Despesa.objects.exclude(situacao__in=sem_impacto)
        .filter(recurso_id__in=rec_ids)
        .select_related('setor', 'recurso', 'recurso__setor')
    )
    # Despesas sem recurso vinculado não deduzem de saldo algum: informadas à parte.
    despesas_sem_recurso = _aplicar_filtros_despesa(
        Despesa.objects.exclude(situacao__in=sem_impacto).filter(recurso__isnull=True), filtros
    )
    total_sem_recurso = despesas_sem_recurso.aggregate(t=Sum('valor_comprometido'))['t'] or Decimal('0')

    totais = _totais_recursos(recursos_lista)
    saldos_recursos = totais['saldos']
    total_orcado = totais['orcado']
    total_comprometido = totais['comprometido']
    saldo = totais['saldo']
    pct_execucao = (float(total_comprometido) / float(total_orcado) * 100) if total_orcado else 0

    def _fmt_brl(v):
        """Formata float como R$ 1.234.567,89 (pt-BR)."""
        import locale as _locale
        # Formata manualmente para garantir pt-BR independente da config do servidor
        v = float(v)
        neg = v < 0
        s = f'{abs(v):,.2f}'          # 1,234,567.89
        s = s.replace(',', 'X').replace('.', ',').replace('X', '.')  # 1.234.567,89
        return ('-' if neg else '') + 'R$ ' + s

    kpi = {
        'total_orcado': float(total_orcado),
        'total_comprometido': float(total_comprometido),
        'saldo': float(saldo),
        'pct_execucao': round(pct_execucao, 1),
        'total_orcado_fmt': _fmt_brl(total_orcado),
        'total_comprometido_fmt': _fmt_brl(total_comprometido),
        'saldo_fmt': _fmt_brl(saldo),
        'total_sem_recurso': float(total_sem_recurso),
        'total_sem_recurso_fmt': _fmt_brl(total_sem_recurso),
    }

    # — Gráfico 1: Natureza por ano —
    anos_area = sorted({r.ano_fiscal for r in recursos_lista})
    natureza_map = {
        'custeio': defaultdict(Decimal),
        'capital': defaultdict(Decimal),
    }
    for recurso in recursos_lista:
        chave = _dashboard_natureza_key(recurso.natureza)
        if chave in natureza_map:
            natureza_map[chave][recurso.ano_fiscal] += saldos_recursos.get(recurso.pk, Decimal('0'))

    dados_area = json.dumps({
        'anos':    anos_area,
        'custeio': [float(natureza_map['custeio'].get(a, Decimal('0'))) for a in anos_area],
        'capital': [float(natureza_map['capital'].get(a, Decimal('0'))) for a in anos_area],
    })

    # — Gráfico 2: Setor —
    rec_setor = defaultdict(Decimal)
    for recurso in recursos_lista:
        rec_setor[_dashboard_setor_label(recurso.setor)] += saldos_recursos.get(recurso.pk, Decimal('0'))

    comp_setor = defaultdict(Decimal)
    # Agrupa pelo setor do RECURSO (o mesmo do "disponível"), para as barras somarem igual aos KPIs.
    for row in despesas_qs.values('recurso__setor__sigla', 'recurso__setor__nome').annotate(total=Sum('valor_comprometido')):
        label = row['recurso__setor__sigla'] or row['recurso__setor__nome'] or 'Sem setor'
        comp_setor[label] += row['total'] or Decimal('0')

    setor_labels = sorted(
        set(rec_setor) | set(comp_setor),
        key=lambda label: rec_setor.get(label, Decimal('0')) + comp_setor.get(label, Decimal('0')),
        reverse=True,
    )[:15]
    # Calcular disponível por setor
    dados_setor = json.dumps({
        'labels':      setor_labels,
        'comprometido':[float(comp_setor.get(label, Decimal('0'))) for label in setor_labels],
        'disponivel':  [float(rec_setor.get(label, Decimal('0'))) for label in setor_labels],
    })

    # — Gráfico 3: Rubrica —
    rec_rubrica = defaultdict(Decimal)
    for recurso in recursos_lista:
        rec_rubrica[recurso.rubrica or 'Sem rubrica'] += saldos_recursos.get(recurso.pk, Decimal('0'))

    comp_rubrica = defaultdict(Decimal)
    for row in despesas_qs.values('recurso__rubrica').annotate(total=Sum('valor_comprometido')):
        label = row['recurso__rubrica'] or 'Sem rubrica'
        comp_rubrica[label] += row['total'] or Decimal('0')

    rubrica_labels = sorted(
        set(rec_rubrica) | set(comp_rubrica),
        key=lambda label: rec_rubrica.get(label, Decimal('0')) + comp_rubrica.get(label, Decimal('0')),
        reverse=True,
    )
    dados_rubrica = json.dumps({
        'labels':      rubrica_labels,
        'comprometido':[float(comp_rubrica.get(label, Decimal('0'))) for label in rubrica_labels],
        'disponivel':  [float(rec_rubrica.get(label, Decimal('0'))) for label in rubrica_labels],
    })

    # — Gráfico PDI: execução por Perspectiva / Objetivo Estratégico —
    pdi_perspectiva_map = {}
    sem_vinculo_pdi = Decimal('0')

    # Uma leitura leve (só os campos usados), sem montar cada despesa com setor e recurso
    linhas_pdi = despesas_qs.order_by().values(
        'valor_comprometido', 'pdi_vinculos', 'perspectiva_pdi_id', 'perspectiva_pdi__nome',
        'objetivo_pdi_id', 'objetivo_pdi__nome')
    for despesa in linhas_pdi:
        valor = despesa['valor_comprometido'] or Decimal('0')
        vinculos = despesa['pdi_vinculos'] or []

        if vinculos:
            share = valor / Decimal(len(vinculos))
            for link in vinculos:
                p_id = link.get('perspectiva_id')
                p_nome = link.get('perspectiva_nome') or 'Sem perspectiva'
                o_id = link.get('objetivo_id')
                o_nome = link.get('objetivo_nome') or 'Sem objetivo'
                if p_id:
                    if p_id not in pdi_perspectiva_map:
                        pdi_perspectiva_map[p_id] = {'nome': p_nome, 'total': Decimal('0'), 'objetivos': {}}
                    pdi_perspectiva_map[p_id]['total'] += share
                    if o_id:
                        obj_map = pdi_perspectiva_map[p_id]['objetivos']
                        if o_id not in obj_map:
                            obj_map[o_id] = {'nome': o_nome, 'total': Decimal('0')}
                        obj_map[o_id]['total'] += share
                else:
                    sem_vinculo_pdi += share
        elif despesa['perspectiva_pdi_id']:
            p_id = despesa['perspectiva_pdi_id']
            if p_id not in pdi_perspectiva_map:
                pdi_perspectiva_map[p_id] = {'nome': despesa['perspectiva_pdi__nome'],
                                             'total': Decimal('0'), 'objetivos': {}}
            pdi_perspectiva_map[p_id]['total'] += valor
            o_id = despesa['objetivo_pdi_id']
            if o_id:
                obj_map = pdi_perspectiva_map[p_id]['objetivos']
                if o_id not in obj_map:
                    obj_map[o_id] = {'nome': despesa['objetivo_pdi__nome'], 'total': Decimal('0')}
                obj_map[o_id]['total'] += valor
        else:
            sem_vinculo_pdi += valor

    pdi_perspectivas_sorted = sorted(pdi_perspectiva_map.items(), key=lambda x: -float(x[1]['total']))
    dados_pdi = json.dumps({
        'perspectivas': [
            {
                'id': p_id,
                'nome': p['nome'],
                'total': float(p['total']),
                'objetivos': sorted(
                    [{'id': o_id, 'nome': o['nome'], 'total': float(o['total'])} for o_id, o in p['objetivos'].items()],
                    key=lambda x: -x['total'],
                ),
            }
            for p_id, p in pdi_perspectivas_sorted
        ],
        'sem_vinculo': float(sem_vinculo_pdi),
    })

    # — Tabela cruzada: Origem × Ano —
    tc_anos = sorted({r.ano_fiscal for r in recursos_lista})
    tc_map = defaultdict(lambda: defaultdict(float))
    for recurso in recursos_lista:
        tc_map[recurso.origem_recurso or 'Sem origem'][recurso.ano_fiscal] += float(
            saldos_recursos.get(recurso.pk, Decimal('0'))
        )

    tc_linhas = []
    for orig, ano_vals in sorted(tc_map.items()):
        valores = [ano_vals.get(a, 0) for a in tc_anos]
        tc_linhas.append({'origem': orig, 'valores': valores, 'total': sum(valores)})

    tc_totais = [sum(l['valores'][i] for l in tc_linhas) for i in range(len(tc_anos))]
    tabela_cruzada = {
        'anos':       tc_anos,
        'linhas':     tc_linhas,
        'totais':     tc_totais,
        'grand_total': sum(tc_totais),
    }

    # — Tabela bens —
    tabela_recursos = [
        {
            'ano': recurso.ano_fiscal,
            'setor': _dashboard_setor_label(recurso.setor),
            'origem': recurso.origem_recurso,
            'natureza': recurso.natureza,
            'rubrica': recurso.rubrica,
            'orcado': recurso.valor_orcamentario,
            'saldo': saldos_recursos.get(recurso.pk, Decimal('0')),
        }
        for recurso in sorted(
            recursos_lista,
            key=lambda r: (r.ano_fiscal, _dashboard_setor_label(r.setor), r.origem_recurso, r.natureza, r.rubrica),
        )
    ]

    tabela_bens = list(
        despesas_qs.order_by('-valor_comprometido')
        .values('discriminacao', 'nota_empenho', 'quantidade', 'valor_comprometido')[:200]
    )

    # — Opções de filtro —
    origens_disp = list(
        RecursoOrcamentario.objects.values_list('origem_recurso', flat=True).distinct().order_by('origem_recurso')
    )
    naturezas_cadastradas = [
        n.nome
        for n in NaturezaRecurso.objects.filter(ativo=True).order_by('ordem', 'nome')
    ]
    naturezas_usadas = {
        str(n).strip()
        for n in RecursoOrcamentario.objects.exclude(natureza='')
        .values_list('natureza', flat=True)
        if str(n).strip()
    } | {
        str(n).strip()
        for n in Despesa.objects.exclude(natureza='')
        .values_list('natureza', flat=True)
        if str(n).strip()
    }
    naturezas_disp = sorted(
        set(naturezas_cadastradas) | naturezas_usadas,
        key=lambda n: (_dashboard_natureza_key(n), n),
    )
    rubricas_cadastradas = [
        str(r)
        for r in Rubrica.objects.filter(ativo=True).order_by('ordem', 'codigo')
    ]
    rubricas_usadas = set(
        RecursoOrcamentario.objects.exclude(rubrica='')
        .values_list('rubrica', flat=True)
    ) | set(
        Despesa.objects.exclude(rubrica='')
        .values_list('rubrica', flat=True)
    )
    rubricas_disp = [(r, r) for r in sorted(set(rubricas_cadastradas) | rubricas_usadas)]
    setores_disp = (
        Setor.objects
        .filter(ativo=True, recursos_orcamentarios__isnull=False)
        .distinct()
        .order_by('sigla')
    )

    ctx = {
        'kpi':             kpi,
        'dados_area':      dados_area,
        'dados_setor':     dados_setor,
        'dados_rubrica':   dados_rubrica,
        'dados_pdi':       dados_pdi,
        'tabela_cruzada':  tabela_cruzada,
        'tabela_recursos': tabela_recursos,
        'tabela_bens':     tabela_bens,
        'total_orcado_json': json.dumps(float(total_orcado)),
        'total_comprometido_json': json.dumps(float(total_comprometido)),
        'filtros':         filtros,
        'anos_selecionados':  [str(a) for a in anos_selecionados],
        'anos_disponiveis':   _anos_disponiveis(),
        'naturezas':          naturezas_disp,
        'rubricas':           rubricas_disp,
        'origens':            origens_disp,
        'setores':            setores_disp,
    }
    return render(request, 'orcamento/dashboard.html', ctx)


# ── Painel interno ────────────────────────────────────────────────────────────

@gestor_financeiro_required
def orcamento_home(request):
    """Visão geral do módulo: orçamento do ano, execução por setor e o que pede atenção."""
    zero = Decimal('0')
    ano_atual = timezone.now().year
    anos = set(RecursoOrcamentario.objects.values_list('ano_fiscal', flat=True))
    ano = ano_atual if (ano_atual in anos or not anos) else max(anos)
    recursos = list(RecursoOrcamentario.objects.filter(ano_fiscal=ano).select_related('setor'))
    # Mesma regra do painel público e de saldo_atual (inclui transferências de/para outros anos).
    totais = _totais_recursos(recursos)
    total_orcado = totais['orcado']
    total_comprometido = totais['comprometido']
    pct_execucao = float(total_comprometido) / float(total_orcado) * 100 if total_orcado else 0

    # Execução por setor: comprometido por recurso + saldo; orçado = saldo + comprometido
    sem_impacto = SituacaoDespesa.chaves_sem_impacto()
    comp_rec = {
        row['recurso_id']: row['t'] or zero
        for row in Despesa.objects.exclude(situacao__in=sem_impacto)
        .filter(recurso__in=recursos).values('recurso_id').annotate(t=Sum('valor_comprometido'))
    }
    por_setor = {}
    for r in recursos:
        chave = r.setor_id
        linha = por_setor.setdefault(chave, {
            'setor': r.setor, 'orcado': zero, 'comprometido': zero, 'saldo': zero, 'recursos': 0})
        saldo = totais['saldos'].get(r.pk, zero)
        comp = comp_rec.get(r.pk, zero)
        linha['saldo'] += saldo
        linha['comprometido'] += comp
        linha['orcado'] += saldo + comp
        linha['recursos'] += 1
    setores = sorted(por_setor.values(), key=lambda x: -x['orcado'])
    for linha in setores:
        linha['pct'] = round(float(linha['comprometido']) / float(linha['orcado']) * 100) if linha['orcado'] else 0
        linha['pct_barra'] = max(0, min(linha['pct'], 100))

    negativos = [r for r in recursos if totais['saldos'].get(r.pk, zero) < 0]
    for r in negativos:
        r.saldo_calc = totais['saldos'][r.pk]

    # Despesas do ano por situação
    situacoes = {s.chave: s for s in SituacaoDespesa.objects.all()}
    por_situacao = list(
        Despesa.objects.filter(recurso__in=recursos).values('situacao')
        .annotate(n=Count('id'), t=Sum('valor_comprometido')).order_by('-t'))
    maior = max([x['t'] or zero for x in por_situacao] or [zero]) or 1
    for x in por_situacao:
        sit = situacoes.get(x['situacao'])
        x['rotulo'] = sit.nome if sit else x['situacao']
        x['sem_impacto'] = x['situacao'] in sem_impacto
        x['pct'] = round(float(x['t'] or 0) / float(maior) * 100)

    ultimas_despesas = Despesa.objects.select_related('setor').order_by('-criada_em')[:8]
    ultimas_transferencias = (Transferencia.objects.select_related('origem__setor', 'destino__setor')
                              .order_by('-data', '-pk')[:5])

    ctx = {
        'ano': ano,
        'total_orcado': total_orcado,
        'total_comprometido': total_comprometido,
        'saldo_disponivel': totais['saldo'],
        'pct_execucao': pct_execucao,
        'pct_barra': max(0, min(pct_execucao, 100)),
        'qt_recursos': len(recursos),
        'setores': setores,
        'negativos': negativos,
        'por_situacao': por_situacao,
        'ultimas_despesas': ultimas_despesas,
        'ultimas_transferencias': ultimas_transferencias,
    }
    return render(request, 'orcamento/home.html', ctx)


# ── Recursos Orçamentários ────────────────────────────────────────────────────

@gestor_financeiro_required
def recurso_list(request):
    SORT_MAP = {
        'ano':      'ano_fiscal',
        'setor':    'setor__sigla',
        'origem':   'origem_recurso',
        'natureza': 'natureza',
        'rubrica':  'rubrica',
        'orcado':   'valor_orcamentario',
        'saldo':    None,
    }
    COLUNAS = [
        ('ano',      'Ano',      'px-3'),
        ('setor',    'Setor',    ''),
        ('origem',   'Origem',   ''),
        ('natureza', 'Natureza', ''),
        ('rubrica',  'Rubrica',  ''),
        ('orcado',   'Orçado',   'text-end'),
        ('saldo',    'Saldo',    'text-end'),
    ]

    sort = request.GET.get('sort', 'ano')
    dir_ = request.GET.get('dir', 'desc')
    if sort not in SORT_MAP:
        sort = 'ano'

    # Filtros multi-select
    sel_anos      = request.GET.getlist('ano')
    sel_setores   = request.GET.getlist('setor')
    sel_origens   = request.GET.getlist('origem')
    sel_naturezas = request.GET.getlist('natureza')
    sel_rubricas  = request.GET.getlist('rubrica')

    # Dataset completo para cascade (antes dos filtros)
    all_qs = RecursoOrcamentario.objects.select_related('setor').all()
    all_records_json = json.dumps([
        {
            'ano':      str(r.ano_fiscal),
            'setor':    str(r.setor_id) if r.setor_id else '',
            'origem':   r.origem_recurso,
            'natureza': r.natureza,
            'rubrica':  r.rubrica,
        }
        for r in all_qs
    ])

    # Queryset filtrado
    qs = all_qs
    if sel_anos:      qs = qs.filter(ano_fiscal__in=sel_anos)
    if sel_setores:
        setor_ids = [s for s in sel_setores if str(s).isdigit()]
        setor_siglas = [s for s in sel_setores if not str(s).isdigit()]
        setor_filter = Q()
        if setor_ids:
            setor_filter |= Q(setor_id__in=setor_ids)
        if setor_siglas:
            setor_filter |= Q(setor__sigla__in=setor_siglas)
        qs = qs.filter(setor_filter)
    if sel_origens:   qs = qs.filter(origem_recurso__in=sel_origens)
    if sel_naturezas: qs = qs.filter(natureza__in=sel_naturezas)
    if sel_rubricas:  qs = qs.filter(rubrica__in=sel_rubricas)

    # Ordenação
    orm_field = SORT_MAP[sort]
    if orm_field:
        qs = qs.order_by(f'-{orm_field}' if dir_ == 'desc' else orm_field)
    else:
        qs = qs.order_by('-ano_fiscal', 'setor__sigla')

    total_orcado_bruto = qs.aggregate(t=Sum('valor_orcamentario'))['t'] or 0
    recursos = RecursoOrcamentario.precarregar_saldos(qs)
    total_saldo = sum(r.saldo_atual for r in recursos)
    # Ajuste por transferências (entradas - saídas) dentro do conjunto filtrado
    _rec_ids = [r.pk for r in recursos]
    _entradas = Transferencia.objects.filter(status='realizada', destino_id__in=_rec_ids).aggregate(t=Sum('valor'))['t'] or 0
    _saidas = Transferencia.objects.filter(status='realizada', origem_id__in=_rec_ids).aggregate(t=Sum('valor'))['t'] or 0
    total_orcado = total_orcado_bruto + _entradas - _saidas
    if sort == 'saldo':
        recursos.sort(key=lambda r: r.saldo_atual, reverse=(dir_ == 'desc'))

    # ── Linhas virtuais de transferências (débito/crédito) ───────────────────
    from types import SimpleNamespace
    def _rec_passa(rec):
        if sel_anos and str(rec.ano_fiscal) not in sel_anos:
            return False
        if sel_setores:
            ids = [s for s in sel_setores if str(s).isdigit()]
            sig = [s for s in sel_setores if not str(s).isdigit()]
            ok = (ids and rec.setor_id and rec.setor_id in [int(i) for i in ids]) \
                 or (sig and rec.setor and rec.setor.sigla in sig)
            if not ok:
                return False
        if sel_origens and rec.origem_recurso not in sel_origens:
            return False
        if sel_naturezas and rec.natureza not in sel_naturezas:
            return False
        if sel_rubricas and str(rec.rubrica) not in sel_rubricas:
            return False
        return True

    def _linha_transf(rec, valor, tipo, t):
        return SimpleNamespace(
            pk=rec.pk,
            ano_fiscal=rec.ano_fiscal,
            setor=rec.setor,
            origem_recurso=rec.origem_recurso,
            natureza=rec.natureza,
            rubrica=rec.rubrica,
            valor_orcamentario=valor,
            saldo_atual=None,
            is_transferencia=True,
            transf_tipo=tipo,
            transf_id=t.pk,
            transf_data=t.data,
        )

    transf_qs = (Transferencia.objects
                 .select_related('origem__setor', 'destino__setor')
                 .filter(status='realizada'))
    linhas_transf = []
    for t in transf_qs:
        if _rec_passa(t.origem):
            linhas_transf.append(_linha_transf(t.origem, -t.valor, 'debito', t))
        if _rec_passa(t.destino):
            linhas_transf.append(_linha_transf(t.destino, t.valor, 'credito', t))
    linhas_transf.sort(key=lambda r: (r.ano_fiscal, r.transf_data or 0), reverse=True)


    # Mapeamento estático Natureza ↔ Rubrica (para cascade mesmo sem registros)
    rubrica_qs = Rubrica.objects.filter(ativo=True).select_related('natureza').order_by('ordem', 'codigo')
    rubrica_map = {}        # natureza_nome -> [rubrica_str, ...]
    natureza_de_rubrica = {}  # rubrica_str -> natureza_nome
    for rb in rubrica_qs:
        nat = rb.natureza.nome if rb.natureza else ''
        rb_str = str(rb)
        rubrica_map.setdefault(nat, []).append(rb_str)
        natureza_de_rubrica[rb_str] = nat

    # Recursos e, depois deles, as linhas de transferência, divididos em páginas
    pagina = paginar(request, recursos + linhas_transf)
    ctx = {
        'recursos':               [r for r in pagina if not getattr(r, 'is_transferencia', False)],
        'linhas_transf':          [r for r in pagina if getattr(r, 'is_transferencia', False)],
        'page_obj':               pagina,
        'all_records_json':       all_records_json,
        'rubrica_map_json':       json.dumps(rubrica_map),
        'natureza_de_rubrica_json': json.dumps(natureza_de_rubrica),
        'anos_opts':              _anos_disponiveis(),
        'setores_opts':           Setor.objects.filter(ativo=True).order_by('sigla', 'codigo'),
        'origens_opts':           OrigemRecurso.objects.filter(ativo=True).order_by('ordem', 'nome'),
        'naturezas_opts':         NaturezaRecurso.objects.filter(ativo=True).order_by('ordem', 'nome'),
        'rubricas_opts':          list(rubrica_qs),
        'sel_anos':          sel_anos,
        'sel_setores':       sel_setores,
        'sel_origens':       sel_origens,
        'sel_naturezas':     sel_naturezas,
        'sel_rubricas':      sel_rubricas,
        'total_orcado':      total_orcado,
        'total_saldo':       total_saldo,
        'sort':              sort,
        'dir':               dir_,
        'colunas':           COLUNAS,
        'filtros_ativos':    any([sel_anos, sel_setores, sel_origens, sel_naturezas, sel_rubricas]),
    }
    return render(request, 'orcamento/recurso_list.html', ctx)


@gestor_financeiro_required
def recurso_template_xlsx(request):
    """Gera e devolve a planilha modelo para importação de recursos orçamentários."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    setores = list(Setor.objects.filter(ativo=True).order_by('sigla', 'codigo'))
    origens = list(OrigemRecurso.objects.filter(ativo=True).order_by('ordem', 'nome'))
    naturezas = list(NaturezaRecurso.objects.filter(ativo=True).order_by('ordem', 'nome'))
    rubricas_qs = list(Rubrica.objects.filter(ativo=True).select_related('natureza').order_by('ordem', 'codigo'))

    setor_labels = [_setor_catalog_label(s) for s in setores]
    origem_labels = [o.nome for o in origens]
    natureza_labels = [n.nome for n in naturezas]
    rubrica_labels = [str(r) for r in rubricas_qs]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Recursos Orçamentários'

    headers = [
        'ANO FISCAL', 'SETOR', 'ORIGEM DO RECURSO',
        'NATUREZA', 'RUBRICA', 'VALOR ORÇAMENTÁRIO', 'OBSERVAÇÕES',
    ]
    col_widths = [12, 42, 35, 18, 42, 22, 40]

    header_fill = PatternFill('solid', fgColor='C6543C')
    header_font = Font(bold=True, color='FFFFFF', name='Calibri', size=11)
    thin = Side(style='thin', color='AAAAAA')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = border
        ws.column_dimensions[cell.column_letter].width = width

    ws.row_dimensions[1].height = 22

    # Linha de exemplo
    exemplo_natureza = natureza_labels[0] if natureza_labels else ''
    exemplo_rubrica = next(
        (str(r) for r in rubricas_qs if r.natureza and r.natureza.nome == exemplo_natureza),
        rubrica_labels[0] if rubrica_labels else '',
    )
    example = [
        timezone.now().year,
        setor_labels[0] if setor_labels else '',
        origem_labels[0] if origem_labels else '',
        exemplo_natureza,
        exemplo_rubrica,
        '50000,00',
        '',
    ]
    ex_font = Font(name='Calibri', size=10, italic=True, color='555555')
    for col_idx, value in enumerate(example, 1):
        cell = ws.cell(row=2, column=col_idx, value=value)
        cell.font = ex_font
        cell.border = border

    # Aba de referência: valores válidos
    ws_ref = wb.create_sheet('Referência')
    ref_data = [
        ('SETOR', setor_labels, 42),
        ('ORIGEM DO RECURSO', origem_labels, 35),
        ('NATUREZA', natureza_labels, 18),
        ('RUBRICA', rubrica_labels, 42),
    ]
    for col_idx, (title, values, width) in enumerate(ref_data, 1):
        cell = ws_ref.cell(row=1, column=col_idx, value=title)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
        cell.border = border
        ws_ref.column_dimensions[cell.column_letter].width = width
        for row_idx, value in enumerate(values, 2):
            ref_cell = ws_ref.cell(row=row_idx, column=col_idx, value=value)
            ref_cell.border = border

    def add_list_validation(col_letter, ref_col, values_count, label):
        if values_count <= 0:
            return
        formula = f"'Referência'!${ref_col}$2:${ref_col}${values_count + 1}"
        dv = DataValidation(type='list', formula1=formula, allow_blank=False)
        dv.errorTitle = f'{label} inválido'
        dv.error = f'Escolha um valor cadastrado na aba Referência para {label}.'
        dv.promptTitle = label
        dv.prompt = 'Selecione um valor da lista.'
        dv.showErrorMessage = True
        dv.showInputMessage = True
        ws.add_data_validation(dv)
        dv.add(f'{col_letter}2:{col_letter}501')

    add_list_validation('B', 'A', len(setor_labels), 'SETOR')
    add_list_validation('C', 'B', len(origem_labels), 'ORIGEM DO RECURSO')
    add_list_validation('D', 'C', len(natureza_labels), 'NATUREZA')
    add_list_validation('E', 'D', len(rubrica_labels), 'RUBRICA')

    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = 'A1:G1'
    ws_ref.freeze_panes = 'A2'

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_recursos_orcamentarios.xlsx"'
    wb.save(response)
    return response


# ── Helpers de importação ─────────────────────────────────────────────────────

def _orc_norm(s):
    if s is None:
        return ''
    s = str(s).strip().upper()
    nfkd = unicodedata.normalize('NFKD', s)
    return ''.join(c for c in nfkd if not unicodedata.combining(c))


_RE_MILHAR_PONTO = re.compile(r'^[+-]?[1-9]\d{0,2}(\.\d{3})+$')
_RE_MILHAR_VIRGULA = re.compile(r'^[+-]?[1-9]\d{0,2}(,\d{3}){2,}$')


def _orc_parse_decimal(val, ponto_milhar=True):
    """Converte um valor de planilha em Decimal (ou None se inválido).

    Células numéricas (int/float/Decimal) passam sem conversão de texto. Textos
    seguem o padrão brasileiro: "50.000" → 50000, "50.000,00" → 50000.00,
    "1.234,56" → 1234.56, "50,5" → 50.5; "1234.56" (ponto decimal, sem milhar)
    continua 1234.56.

    ponto_milhar=False trata um ponto isolado sempre como decimal — usado para os
    valores vindos do formulário (JavaScript), que nunca têm separador de milhar."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        d = Decimal(repr(val))
        return d if d.is_finite() else None

    s = str(val).replace('R$', '').replace('\xa0', '').replace(' ', '').strip()
    if not s:
        return None
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'):
            s = s.replace('.', '').replace(',', '.')   # 1.234,56
        else:
            s = s.replace(',', '')                     # 1,234.56 (formato americano)
    elif ',' in s:
        if _RE_MILHAR_VIRGULA.match(s):
            s = s.replace(',', '')                     # 1,234,567
        elif s.count(',') == 1:
            s = s.replace(',', '.')                    # 50,5
        else:
            return None
    elif '.' in s:
        if ponto_milhar and _RE_MILHAR_PONTO.match(s):
            s = s.replace('.', '')                     # 50.000 / 1.234.567
        elif s.count('.') > 1:
            return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _orc_rows_from_xlsx(arquivo):
    import openpyxl
    wb = openpyxl.load_workbook(filename=io.BytesIO(arquivo.read()), data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [_orc_norm(h) for h in rows[0]]
    result = []
    for row in rows[1:]:
        if all(v is None for v in row):
            continue
        result.append(dict(zip(headers, row)))
    return result


def _orc_rows_from_csv(arquivo):
    decoded = arquivo.read().decode('utf-8-sig')
    reader = csv.DictReader(decoded.splitlines(), delimiter=';')
    return [{_orc_norm(k): v for k, v in row.items()} for row in reader]


def _aviso_linhas_repetidas(primeira_linha, repetidas, rotulo, acao='apenas a primeira foi considerada'):
    """Monta o aviso de linhas repetidas numa mesma planilha.
    primeira_linha: {chave: nº da 1ª linha}; repetidas: {chave: [nºs das demais linhas]}."""
    if not repetidas:
        return ''
    grupos = []
    for chave, linhas in repetidas.items():
        todas = [primeira_linha[chave]] + linhas
        grupos.append('linhas ' + ', '.join(str(n) for n in todas))
    total = sum(len(v) for v in repetidas.values())
    mostrar = '; '.join(grupos[:10]) + ('; …' if len(grupos) > 10 else '')
    return (f'A planilha tem {total} linha(s) repetida(s) do mesmo {rotulo} — {acao}. '
            f'Confira: {mostrar}.')


def _resolver_setor(raw):
    """Resolve setor por rótulo do catálogo, código SIPAC ou sigla."""
    if not raw:
        return None
    texto = str(raw).strip()
    texto_norm = _orc_norm(texto)

    codigo = ''
    if texto.endswith(')') and '(' in texto:
        codigo = texto.rsplit('(', 1)[1].rstrip(')').strip()

    candidatos = Setor.objects.filter(ativo=True)
    if codigo:
        setor = candidatos.filter(codigo__iexact=codigo).first()
        if setor:
            return setor

    setor = candidatos.filter(codigo__iexact=texto).first()
    if setor:
        return setor

    setor = candidatos.filter(sigla__iexact=texto).first()
    if setor:
        return setor

    for sep in (' — ', ' - '):
        if sep in texto:
            sigla = texto.split(sep, 1)[0].strip()
            setor = candidatos.filter(sigla__iexact=sigla).first()
            if setor:
                return setor

    for setor in candidatos:
        if texto_norm in {
            _orc_norm(_setor_catalog_label(setor)),
            _orc_norm(setor.nome),
            _orc_norm(setor.sigla),
            _orc_norm(setor.codigo),
        }:
            return setor
    return None


def _resolver_origem(raw):
    """Resolve origem do recurso a partir do cadastro ativo."""
    if not raw:
        return ''
    raw_norm = _orc_norm(str(raw))
    for origem in OrigemRecurso.objects.filter(ativo=True):
        nome_norm = _orc_norm(origem.nome)
        if raw_norm == nome_norm or raw_norm in nome_norm or nome_norm in raw_norm:
            return origem.nome
    return ''


def _resolver_rubrica(raw):
    """Resolve o valor da rubrica a partir do texto da planilha.
    Retorna o label completo 'CODIGO - Nome' conforme cadastrado, ou string vazia."""
    if not raw:
        return ''
    raw_norm = _orc_norm(str(raw))
    # Código numérico extraído do início (ex: "339030")
    code_raw = str(raw).strip().split(' ')[0].strip()
    raw_tem_nome = any(ch.isalpha() for ch in raw_norm)
    matches_codigo = []

    for r in Rubrica.objects.filter(ativo=True):
        label = str(r)           # "339030 - Material de Consumo"
        label_norm = _orc_norm(label)
        if raw_norm == label_norm:
            return label
        if raw_tem_nome and (raw_norm in label_norm or label_norm in raw_norm):
            return label
        if code_raw == r.codigo:
            matches_codigo.append(label)
    if len(matches_codigo) == 1:
        return matches_codigo[0]
    return ''


def _resolver_natureza(raw):
    """Resolve o valor da natureza a partir do texto da planilha.
    Retorna o nome conforme cadastrado em NaturezaRecurso."""
    if not raw:
        return ''
    raw_norm = _orc_norm(str(raw))
    for n in NaturezaRecurso.objects.filter(ativo=True):
        if raw_norm == _orc_norm(n.nome):
            return n.nome
        if raw_norm in _orc_norm(n.nome) or _orc_norm(n.nome) in raw_norm:
            return n.nome
    return ''


@gestor_financeiro_required
def recurso_importar(request):
    """Importa recursos orçamentários via planilha Excel ou CSV."""
    if request.method == 'POST':
        arquivo = request.FILES.get('arquivo')
        if not arquivo:
            messages.error(request, 'Nenhum arquivo enviado.')
            return redirect('recurso_importar')

        nome = arquivo.name.lower()
        try:
            if nome.endswith('.xlsx'):
                linhas = _orc_rows_from_xlsx(arquivo)
            else:
                linhas = _orc_rows_from_csv(arquivo)
        except Exception as e:
            messages.error(request, f'Erro ao ler arquivo: {e}')
            return redirect('recurso_importar')

        criados = atualizados = inalterados = 0
        erros = []
        primeira_linha = {}
        repetidas = defaultdict(list)
        rubrica_natureza_por_label = {
            str(r): (r.natureza.nome if r.natureza else '')
            for r in Rubrica.objects.filter(ativo=True).select_related('natureza')
        }

        from django.db import transaction
        with transaction.atomic():
            for i, row in enumerate(linhas, 2):  # linha 2 = após cabeçalho
                try:
                    ano_raw = row.get(_orc_norm('ANO FISCAL')) or row.get(_orc_norm('ANO'))
                    try:
                        ano = int(str(ano_raw).strip())
                    except (ValueError, TypeError):
                        erros.append(f'Linha {i}: ANO FISCAL inválido ("{ano_raw}").')
                        continue

                    origem_raw = (
                        row.get(_orc_norm('ORIGEM DO RECURSO')) or
                        row.get(_orc_norm('ORIGEM')) or ''
                    )
                    origem = _resolver_origem(origem_raw)
                    if not origem:
                        erros.append(f'Linha {i}: ORIGEM DO RECURSO inválida ou não cadastrada ("{origem_raw}").')
                        continue

                    natureza = _resolver_natureza(
                        row.get(_orc_norm('NATUREZA')) or
                        row.get(_orc_norm('NATUREZA DO RECURSO'))
                    )
                    rubrica = _resolver_rubrica(
                        row.get(_orc_norm('RUBRICA'))
                    )
                    if not natureza:
                        erros.append(f'Linha {i}: NATUREZA inválida ou não cadastrada.')
                        continue
                    if not rubrica:
                        erros.append(f'Linha {i}: RUBRICA inválida ou não cadastrada.')
                        continue
                    rubrica_natureza = rubrica_natureza_por_label.get(rubrica, '')
                    if rubrica_natureza and rubrica_natureza != natureza:
                        erros.append(
                            f'Linha {i}: RUBRICA "{rubrica}" pertence à natureza '
                            f'"{rubrica_natureza}", não "{natureza}".'
                        )
                        continue
                    valor = _orc_parse_decimal(
                        row.get(_orc_norm('VALOR ORCAMENTARIO')) or
                        row.get(_orc_norm('VALOR'))
                    )
                    if valor is None or valor <= 0:
                        erros.append(f'Linha {i}: VALOR ORÇAMENTÁRIO inválido.')
                        continue

                    observacoes = str(
                        row.get(_orc_norm('OBSERVACOES')) or
                        row.get(_orc_norm('OBS')) or ''
                    ).strip()

                    setor_raw = (
                        row.get(_orc_norm('SETOR (SIGLA)')) or
                        row.get(_orc_norm('SETOR')) or ''
                    )
                    setor = _resolver_setor(setor_raw)
                    if not setor:
                        erros.append(f'Linha {i}: SETOR inválido ou não cadastrado ("{setor_raw}").')
                        continue

                    # Linhas repetidas (mesmo ano/setor/origem/natureza/rubrica) não se
                    # sobrescrevem em silêncio: vale a primeira e as demais são avisadas.
                    chave = (ano, setor.pk, origem, natureza, rubrica)
                    if chave in primeira_linha:
                        repetidas[chave].append(i)
                        continue
                    primeira_linha[chave] = i

                    existente = RecursoOrcamentario.objects.filter(
                        ano_fiscal=ano, setor=setor, origem_recurso=origem,
                        natureza=natureza, rubrica=rubrica,
                    ).first()
                    if existente is None:
                        RecursoOrcamentario.objects.create(
                            ano_fiscal=ano, setor=setor, origem_recurso=origem,
                            natureza=natureza, rubrica=rubrica,
                            valor_orcamentario=valor, observacoes=observacoes,
                            criado_por=request.user,
                        )
                        criados += 1
                    elif existente.valor_orcamentario == valor and existente.observacoes == observacoes:
                        inalterados += 1
                    else:
                        existente.valor_orcamentario = valor
                        existente.observacoes = observacoes
                        existente.save(update_fields=['valor_orcamentario', 'observacoes'])
                        atualizados += 1
                except Exception as e:
                    erros.append(f'Linha {i}: {e}')

        resumo = (f'Importação de recursos: {criados} criado(s), {atualizados} atualizado(s), '
                  f'{inalterados} já existente(s) sem alteração.')
        if erros:
            messages.warning(request, f'{resumo} {len(erros)} erro(s): ' + ' | '.join(erros[:5]))
        else:
            messages.success(request, resumo)
        aviso_rep = _aviso_linhas_repetidas(primeira_linha, repetidas, 'recurso')
        if aviso_rep:
            messages.warning(request, aviso_rep)
        return redirect('recurso_list')

    return render(request, 'orcamento/recurso_importar.html')


def _rubrica_map_ctx():
    """Contexto com mapeamento Natureza↔Rubrica para cascade no formulário."""
    rubrica_map = {}
    natureza_de_rubrica = {}
    for rb in Rubrica.objects.filter(ativo=True).select_related('natureza').order_by('ordem', 'codigo'):
        nat = rb.natureza.nome if rb.natureza else ''
        rb_str = str(rb)
        rubrica_map.setdefault(nat, []).append(rb_str)
        natureza_de_rubrica[rb_str] = nat
    return {
        'rubrica_map_json':          json.dumps(rubrica_map),
        'natureza_de_rubrica_json':  json.dumps(natureza_de_rubrica),
    }


@gestor_financeiro_required
def recurso_create(request):
    form = RecursoOrcamentarioForm(request.POST or None)
    if form.is_valid():
        r = form.save(commit=False)
        r.criado_por = request.user
        r.save()
        messages.success(request, 'Recurso orçamentário criado.')
        return redirect('recurso_list')
    ctx = {'form': form, **_rubrica_map_ctx()}
    return render(request, 'orcamento/recurso_form.html', ctx)


@gestor_financeiro_required
def recurso_edit(request, pk):
    obj = get_object_or_404(RecursoOrcamentario, pk=pk)
    form = RecursoOrcamentarioForm(request.POST or None, instance=obj)
    if form.is_valid():
        form.save()
        messages.success(request, 'Recurso atualizado.')
        return redirect('recurso_list')
    ctx = {'form': form, 'object': obj, **_rubrica_map_ctx()}
    return render(request, 'orcamento/recurso_form.html', ctx)


@gestor_financeiro_required
def recurso_delete(request, pk):
    obj = get_object_or_404(RecursoOrcamentario, pk=pk)
    if request.method == 'POST':
        if obj.despesas.exists():
            messages.error(request, 'Não é possível excluir: há despesas vinculadas a este recurso.')
            return redirect('recurso_list')
        if obj.transferencias_saida.exists() or obj.transferencias_entrada.exists():
            messages.error(request, 'Não é possível excluir: há transferências vinculadas a este recurso '
                                    '(excluí-lo apagaria as transferências e alteraria o saldo de outros setores).')
            return redirect('recurso_list')
        obj.delete()
        messages.success(request, 'Recurso excluído.')
        return redirect('recurso_list')
    return render(request, 'orcamento/recurso_confirm_delete.html', {'object': obj})


@gestor_financeiro_required
def recurso_excluir_lote(request):
    if request.method != 'POST':
        return redirect('recurso_list')
    pks = request.POST.getlist('pks')
    if not pks:
        messages.warning(request, 'Nenhum recurso selecionado.')
        return redirect('recurso_list')
    qs = RecursoOrcamentario.objects.filter(pk__in=pks)
    com_despesas = qs.filter(despesas__isnull=False).distinct()
    if com_despesas.exists():
        nomes = ', '.join(str(r) for r in com_despesas[:5])
        messages.error(request, f'Não foi possível excluir {com_despesas.count()} recurso(s) com despesas vinculadas: {nomes}.')
        qs = qs.exclude(pk__in=com_despesas.values('pk'))
    com_transf = qs.filter(Q(transferencias_saida__isnull=False) | Q(transferencias_entrada__isnull=False)).distinct()
    if com_transf.exists():
        nomes = ', '.join(str(r) for r in com_transf[:5])
        messages.error(request, f'Não foi possível excluir {com_transf.count()} recurso(s) com transferências vinculadas: {nomes}.')
        qs = qs.exclude(pk__in=com_transf.values('pk'))
    excluidos = qs.count()
    qs.delete()
    if excluidos:
        messages.success(request, f'{excluidos} recurso(s) excluído(s) com sucesso.')
    return redirect('recurso_list')


# ── Transferências ────────────────────────────────────────────────────────────

@gestor_financeiro_required
def transferencia_list(request):
    qs = Transferencia.objects.select_related(
        'origem__setor', 'destino__setor', 'criada_por'
    )
    status = request.GET.get('status', '')
    if status:
        qs = qs.filter(status=status)

    # Ordenação por coluna
    ORDEM_MAP = {
        'data':              'data',
        '-data':             '-data',
        'valor':             'valor',
        '-valor':            '-valor',
        'origem_setor':      'origem__setor__sigla',
        '-origem_setor':     '-origem__setor__sigla',
        'destino_setor':     'destino__setor__sigla',
        '-destino_setor':    '-destino__setor__sigla',
        'status':            'status',
        '-status':           '-status',
        'criada_por':        'criada_por__first_name',
        '-criada_por':       '-criada_por__first_name',
        'criada_em':         'criada_em',
        '-criada_em':        '-criada_em',
    }
    ordem_param = request.GET.get('ordem', '-criada_em')
    ordem_db = ORDEM_MAP.get(ordem_param, '-criada_em')
    qs = qs.order_by(ordem_db)

    pagina = paginar(request, qs)
    return render(request, 'orcamento/transferencia_list.html', {
        'transferencias': pagina,
        'page_obj': pagina,
        'ordem': ordem_param,
    })


@gestor_financeiro_required
def transferencia_detail(request, pk):
    t = get_object_or_404(Transferencia, pk=pk)
    return render(request, 'orcamento/transferencia_detail.html', {'transferencia': t})


@gestor_financeiro_required
def transferencia_edit(request, pk):
    t = get_object_or_404(Transferencia, pk=pk)
    if t.status == 'cancelada':
        messages.error(request, 'Transferências canceladas não podem ser editadas.')
        return redirect('transferencia_list')

    ano_atual = timezone.now().year

    if request.method == 'POST':
        post_data = _resolver_destino(request.POST, request.user, ano_atual)
        form = TransferenciaForm(post_data, request.FILES or None, instance=t)
    else:
        form = TransferenciaForm(instance=t)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Transferência atualizada.')
        return redirect('transferencia_list')

    ctx = _contexto_transferencia(timezone.now().year)
    ctx['form']   = form
    ctx['object'] = t
    return render(request, 'orcamento/transferencia_form.html', ctx)


@gestor_financeiro_required
def transferencia_cancelar(request, pk):
    t = get_object_or_404(Transferencia, pk=pk)
    if request.method == 'POST':
        with transaction.atomic():
            # Trava a transferência e o destino para que o saldo verificado não mude
            # entre a checagem e o cancelamento.
            t = get_object_or_404(Transferencia.objects.select_for_update(), pk=pk)
            RecursoOrcamentario.objects.select_for_update().filter(pk=t.destino_id).first()
            if t.status == 'cancelada':
                messages.warning(request, 'Transferência já está cancelada.')
            else:
                erro = t.erro_saldo_destino()
                if erro:
                    messages.error(request, f'Não é possível cancelar a transferência. {erro}')
                    return redirect('transferencia_detail', pk=t.pk)
                t.status = 'cancelada'
                t.save()
                messages.success(request, 'Transferência cancelada.')
        return redirect('transferencia_list')
    bloqueio = t.erro_saldo_destino() if t.status == 'realizada' else None
    return render(request, 'orcamento/transferencia_cancelar_confirm.html',
                  {'transferencia': t, 'bloqueio': bloqueio})


def _contexto_transferencia(ano_atual):
    """Monta o contexto comum às views de criação/edição de transferência."""
    from datetime import date

    recursos = (
        RecursoOrcamentario.objects
        .select_related('setor')
        .filter(ano_fiscal=ano_atual)
        .order_by('setor__sigla', 'origem_recurso', 'natureza', 'rubrica')
    )
    recursos_json = json.dumps([
        {
            'id': r.pk,
            'ano_fiscal': str(r.ano_fiscal),
            'setor': str(r.setor_id) if r.setor_id else '',
            'setor_label': _setor_catalog_label(r.setor),
            'origem_recurso': r.origem_recurso,
            'natureza': r.natureza,
            'rubrica': r.rubrica,
            'saldo_atual': float(r.saldo_atual),
        }
        for r in RecursoOrcamentario.precarregar_saldos(recursos)
    ])

    # Todos os setores activos → DESTINO pode receber em qualquer setor
    setores_json = json.dumps([
        {
            'id': str(s.pk),
            'sigla': s.sigla,
            'nome': s.nome,
            'codigo': s.codigo,
            'label': _setor_catalog_label(s),
        }
        for s in Setor.objects.filter(ativo=True).order_by('sigla', 'codigo')
    ])

    # Todas as origens de recurso do catálogo
    origens_json = json.dumps([
        o.nome
        for o in OrigemRecurso.objects.filter(ativo=True).order_by('ordem', 'nome')
    ])

    naturezas_json = json.dumps([
        n.nome
        for n in NaturezaRecurso.objects.filter(ativo=True).order_by('ordem', 'nome')
    ])

    rubrica_map_transf = {}
    todas_rubricas = []
    for rb in Rubrica.objects.filter(ativo=True).select_related('natureza').order_by('ordem', 'codigo'):
        rb_str = str(rb)
        todas_rubricas.append(rb_str)
        if rb.natureza:
            nat_key = rb.natureza.nome
            rubrica_map_transf.setdefault(nat_key, []).append(rb_str)
            rubrica_map_transf.setdefault(nat_key.lower(), []).append(rb_str)

    campos_painel = [
        ('setor',          'Setor'),
        ('origem_recurso', 'Origem do Recurso'),
        ('natureza',       'Natureza'),
        ('rubrica',        'Rubrica'),
    ]

    return {
        'recursos_json':          recursos_json,
        'setores_json':           setores_json,
        'origens_json':           origens_json,
        'naturezas_json':         naturezas_json,
        'campos_painel':          campos_painel,
        'today_str':              date.today().isoformat(),
        'ano_atual':              ano_atual,
        'rubrica_map_transf_json': json.dumps(rubrica_map_transf),
        'todas_rubricas_json':    json.dumps(todas_rubricas),
    }


def _resolver_destino(post_data, user, ano_atual):
    """
    Recebe o QueryDict do POST, tenta obter ou criar o RecursoOrcamentario
    de destino a partir dos campos individuais enviados pelo formulário.
    Retorna o post_data modificado com 'destino' preenchido, ou o original
    se não for possível resolver.
    """
    setor_ref = post_data.get('destino_setor', '').strip()
    natureza  = post_data.get('destino_natureza', '').strip()
    rubrica   = post_data.get('destino_rubrica', '').strip()

    origem_pk = post_data.get('origem', '').strip()
    origem = ''
    if origem_pk:
        try:
            origem = RecursoOrcamentario.objects.get(pk=origem_pk).origem_recurso
        except RecursoOrcamentario.DoesNotExist:
            origem = post_data.get('destino_origem_recurso', '').strip()
    else:
        origem = post_data.get('destino_origem_recurso', '').strip()

    if not (setor_ref and origem and natureza and rubrica):
        return post_data  # campos insuficientes — o form vai reclamar normalmente

    try:
        if setor_ref.isdigit():
            setor = Setor.objects.get(pk=setor_ref)
        else:
            setor = Setor.objects.get(sigla=setor_ref)
    except Setor.DoesNotExist:
        return post_data

    destino, _ = RecursoOrcamentario.objects.get_or_create(
        ano_fiscal=ano_atual,
        setor=setor,
        origem_recurso=origem,
        natureza=natureza,
        rubrica=rubrica,
        defaults={
            'valor_orcamentario': Decimal('0.00'),
            'criado_por': user,
        },
    )
    data = post_data.copy()
    data['destino'] = str(destino.pk)
    return data


@gestor_financeiro_required
def transferencia_create(request):
    ano_atual = timezone.now().year

    if request.method == 'POST':
        post_data = _resolver_destino(request.POST, request.user, ano_atual)
        form = TransferenciaForm(post_data, request.FILES or None)
    else:
        form = TransferenciaForm()

    if request.method == 'POST' and form.is_valid():
        t = form.save(commit=False)
        t.criada_por = request.user
        t.status = 'realizada'
        t.save()
        messages.success(request, 'Transferência registrada e efetivada.')
        return redirect('transferencia_list')

    ctx = _contexto_transferencia(ano_atual)
    ctx['form'] = form
    return render(request, 'orcamento/transferencia_form.html', ctx)

# ── Despesas ──────────────────────────────────────────────────────────────────

@gestor_financeiro_required
def despesa_list(request):
    qs = Despesa.objects.select_related('setor', 'recurso').order_by('-data_despesa')
    q        = request.GET.get('q', '')
    situacao = request.GET.get('situacao', '')
    natureza = request.GET.get('natureza', '')
    ano      = request.GET.get('ano', '')

    if q:
        qs = qs.filter(Q(discriminacao__icontains=q) | Q(nota_empenho__icontains=q))
    if situacao:
        qs = qs.filter(situacao=situacao)
    if natureza:
        qs = qs.filter(natureza=natureza)
    if ano:
        qs = qs.filter(data_despesa__year=ano)

    total_comprometido = qs.exclude(
        situacao__in=SituacaoDespesa.chaves_sem_impacto()
    ).aggregate(t=Sum('valor_comprometido'))['t'] or 0

    pagina = paginar(request, qs)
    ctx = {
        'despesas':          pagina,
        'page_obj':          pagina,
        'total_comprometido': total_comprometido,
        'situacoes':         SituacaoDespesa.objects.all(),
        # .order_by() limpa o ordering padrão (-data_despesa) do Meta: sem isso o
        # DISTINCT considera a data completa e o mesmo ano aparece repetido no filtro.
        'anos': sorted(
            Despesa.objects.order_by().values_list('data_despesa__year', flat=True).distinct()
        ),
    }
    return render(request, 'orcamento/despesa_list.html', ctx)


def _resolver_situacao(raw):
    """Resolve a chave da situação da despesa a partir do texto da planilha.
    Vazio assume 'empenhada'. Retorna a chave, ou None se não reconhecida."""
    if raw is None or not str(raw).strip():
        return 'empenhada'
    raw_norm = _orc_norm(str(raw))
    for s in SituacaoDespesa.objects.all():
        if raw_norm in {_orc_norm(s.nome), _orc_norm(s.chave)}:
            return s.chave
    return None


@gestor_financeiro_required
def despesa_importar(request):
    """Importa despesas (execução orçamentária) via planilha Excel ou CSV.

    Colunas: Data, Discriminação, Setor, Origem do Recurso, Rubrica,
    Nota Empenho, Qtde, Comprometido, Situação. Pensado para inserir
    rapidamente a execução de anos anteriores. Cada despesa é vinculada ao
    recurso correspondente (ano da data + setor + origem + natureza + rubrica),
    de modo que deduz do saldo do recurso."""
    if request.method == 'POST':
        arquivo = request.FILES.get('arquivo')
        if not arquivo:
            messages.error(request, 'Nenhum arquivo enviado.')
            return redirect('despesa_importar')

        nome = arquivo.name.lower()
        try:
            if nome.endswith('.xlsx'):
                linhas = _orc_rows_from_xlsx(arquivo)
            else:
                linhas = _orc_rows_from_csv(arquivo)
        except Exception as e:
            messages.error(request, f'Erro ao ler arquivo: {e}')
            return redirect('despesa_importar')

        rubrica_natureza_por_label = {
            str(r): (r.natureza.nome if r.natureza else '')
            for r in Rubrica.objects.filter(ativo=True).select_related('natureza')
        }

        count = ignoradas = atualizadas = 0
        erros = []
        preexistentes = {}
        ocorrencias = defaultdict(int)
        primeira_linha = {}
        repetidas = defaultdict(list)
        from django.db import transaction
        with transaction.atomic():
            for i, row in enumerate(linhas, 2):  # linha 2 = após cabeçalho
                try:
                    data_despesa = _registro_parse_date(row.get(_orc_norm('DATA')))
                    if not data_despesa:
                        erros.append(f'Linha {i}: DATA inválida ou ausente.')
                        continue

                    discriminacao = str(
                        row.get(_orc_norm('DISCRIMINACAO')) or
                        row.get(_orc_norm('DISCRIMINACAO DO ITEM')) or ''
                    ).strip()
                    if not discriminacao:
                        erros.append(f'Linha {i}: DISCRIMINAÇÃO obrigatória.')
                        continue

                    setor = _resolver_setor(row.get(_orc_norm('SETOR')))
                    if not setor:
                        erros.append(
                            f'Linha {i}: SETOR inválido ou não cadastrado '
                            f'("{row.get(_orc_norm("SETOR"))}").'
                        )
                        continue

                    rubrica = _resolver_rubrica(row.get(_orc_norm('RUBRICA')))
                    if not rubrica:
                        erros.append(
                            f'Linha {i}: RUBRICA inválida ou não cadastrada '
                            f'("{row.get(_orc_norm("RUBRICA"))}").'
                        )
                        continue
                    natureza = rubrica_natureza_por_label.get(rubrica, '')

                    # Vincula a despesa ao recurso orçamentário (para deduzir do saldo).
                    # Recurso = ano (da data) + setor + origem + natureza + rubrica.
                    ano = data_despesa.year
                    origem = _resolver_origem(
                        row.get(_orc_norm('ORIGEM DO RECURSO')) or row.get(_orc_norm('ORIGEM'))
                    )
                    rec_qs = RecursoOrcamentario.objects.filter(
                        ano_fiscal=ano, setor=setor, natureza=natureza, rubrica=rubrica,
                    )
                    if origem:
                        rec_qs = rec_qs.filter(origem_recurso=origem)
                    recursos_match = list(rec_qs[:2])
                    if not recursos_match:
                        erros.append(
                            f'Linha {i}: nenhum recurso orçamentário encontrado para '
                            f'{ano} / {setor} / {origem or "(origem não informada)"} / {natureza} / {rubrica}. '
                            f'Cadastre o orçamento correspondente antes.'
                        )
                        continue
                    if len(recursos_match) > 1:
                        erros.append(
                            f'Linha {i}: mais de um recurso corresponde a '
                            f'{ano} / {setor} / {natureza} / {rubrica}. '
                            f'Informe a coluna ORIGEM DO RECURSO para desambiguar.'
                        )
                        continue
                    recurso = recursos_match[0]

                    qtde = _orc_parse_decimal(row.get(_orc_norm('QTDE'))) or Decimal('1')
                    if qtde <= 0:
                        qtde = Decimal('1')
                    comprometido = _orc_parse_decimal(row.get(_orc_norm('COMPROMETIDO')))
                    if comprometido is None or comprometido < 0:
                        erros.append(f'Linha {i}: COMPROMETIDO inválido.')
                        continue
                    # Mesma precisão do banco (evita falsa diferença ao reimportar).
                    qtde = qtde.quantize(Decimal('0.001'))
                    comprometido = comprometido.quantize(Decimal('0.01'))
                    valor_unitario = (comprometido / qtde).quantize(Decimal('0.01'))

                    situacao = _resolver_situacao(row.get(_orc_norm('SITUACAO')))
                    if not situacao:
                        erros.append(
                            f'Linha {i}: SITUAÇÃO não reconhecida '
                            f'("{row.get(_orc_norm("SITUACAO"))}").'
                        )
                        continue

                    nota_empenho = str(
                        row.get(_orc_norm('NOTA EMPENHO')) or
                        row.get(_orc_norm('NOTA DE EMPENHO')) or ''
                    ).strip()

                    # Idempotência: a mesma despesa (recurso + data + NE + discriminação +
                    # qtde + valor) já gravada não é criada de novo ao reimportar a planilha.
                    # Linhas idênticas dentro da mesma planilha são casadas uma a uma com
                    # as já existentes (a 2ª ocorrência casa com a 2ª despesa igual, etc.).
                    chave = (recurso.pk, data_despesa, nota_empenho, discriminacao,
                             qtde.normalize(), comprometido.normalize())
                    if chave not in preexistentes:
                        preexistentes[chave] = list(Despesa.objects.filter(
                            recurso=recurso, data_despesa=data_despesa, nota_empenho=nota_empenho,
                            discriminacao=discriminacao, quantidade=qtde,
                            valor_comprometido=comprometido,
                        ).order_by('pk'))
                        primeira_linha[chave] = i
                    else:
                        repetidas[chave].append(i)
                    ocorrencia = ocorrencias[chave]
                    ocorrencias[chave] += 1

                    if ocorrencia < len(preexistentes[chave]):
                        existente = preexistentes[chave][ocorrencia]
                        if existente.situacao != situacao:
                            existente.situacao = situacao
                            existente.save(update_fields=['situacao', 'atualizada_em'])
                            atualizadas += 1
                        else:
                            ignoradas += 1
                        continue

                    Despesa.objects.create(
                        data_despesa=data_despesa,
                        discriminacao=discriminacao,
                        recurso=recurso,
                        setor=recurso.setor,
                        rubrica=recurso.rubrica,
                        natureza=recurso.natureza,
                        nota_empenho=nota_empenho,
                        quantidade=qtde,
                        valor_unitario=valor_unitario,
                        valor_comprometido=comprometido,
                        situacao=situacao,
                        criada_por=request.user,
                    )
                    count += 1
                except Exception as e:
                    erros.append(f'Linha {i}: {e}')

        resumo = f'{count} despesa(s) importada(s).'
        if ignoradas:
            resumo += f' {ignoradas} linha(s) ignorada(s) por já estarem cadastradas (importação anterior).'
        if atualizadas:
            resumo += f' {atualizadas} despesa(s) já cadastrada(s) tiveram a situação atualizada.'
        if erros:
            messages.warning(request, f'{resumo} {len(erros)} erro(s): ' + ' | '.join(erros[:5]))
        else:
            messages.success(request, resumo)
        aviso_rep = _aviso_linhas_repetidas(
            primeira_linha, repetidas, 'despesa (mesma data, recurso, NE, discriminação, qtde e valor)',
            acao='foram tratadas como despesas distintas; confira se não é lançamento em duplicidade',
        )
        if aviso_rep:
            messages.warning(request, aviso_rep)
        return redirect('despesa_list')

    return render(request, 'orcamento/despesa_importar.html')


@gestor_financeiro_required
def despesa_template_xlsx(request):
    """Gera e devolve a planilha modelo para importação de despesas."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    setores = list(Setor.objects.filter(ativo=True).order_by('sigla', 'codigo'))
    origens = list(OrigemRecurso.objects.filter(ativo=True).order_by('ordem', 'nome'))
    rubricas_qs = list(Rubrica.objects.filter(ativo=True).order_by('ordem', 'codigo'))
    situacoes = list(SituacaoDespesa.objects.filter(ativo=True).order_by('ordem', 'nome'))

    setor_labels = [_setor_catalog_label(s) for s in setores]
    origem_labels = [o.nome for o in origens]
    rubrica_labels = [str(r) for r in rubricas_qs]
    situacao_labels = [s.nome for s in situacoes]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Despesas'

    headers = [
        'DATA', 'DISCRIMINAÇÃO', 'SETOR', 'ORIGEM DO RECURSO', 'RUBRICA',
        'NOTA EMPENHO', 'QTDE', 'COMPROMETIDO', 'SITUAÇÃO',
    ]
    col_widths = [14, 50, 30, 28, 40, 18, 10, 16, 16]

    header_fill = PatternFill('solid', fgColor='C6543C')
    header_font = Font(bold=True, color='FFFFFF', name='Calibri', size=11)
    thin = Side(style='thin', color='AAAAAA')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = border
        ws.column_dimensions[cell.column_letter].width = width
    ws.row_dimensions[1].height = 22

    # Linha de exemplo
    example = [
        f'15/04/{timezone.now().year}',
        'Aparelho de ar-condicionado split 12000 BTUs',
        setor_labels[0] if setor_labels else '',
        origem_labels[0] if origem_labels else '',
        next((l for l in rubrica_labels if l.startswith('449052')), rubrica_labels[0] if rubrica_labels else ''),
        f'{timezone.now().year}NE000980',
        1,
        '1900,00',
        situacao_labels[0] if situacao_labels else 'Empenhada',
    ]
    ex_font = Font(name='Calibri', size=10, italic=True, color='555555')
    for col_idx, value in enumerate(example, 1):
        cell = ws.cell(row=2, column=col_idx, value=value)
        cell.font = ex_font
        cell.border = border

    # Aba de referência
    ws_ref = wb.create_sheet('Referência')
    ref_data = [
        ('SETOR', setor_labels, 30),
        ('ORIGEM DO RECURSO', origem_labels, 28),
        ('RUBRICA', rubrica_labels, 40),
        ('SITUAÇÃO', situacao_labels, 18),
    ]
    for col_idx, (title, values, width) in enumerate(ref_data, 1):
        cell = ws_ref.cell(row=1, column=col_idx, value=title)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
        cell.border = border
        ws_ref.column_dimensions[cell.column_letter].width = width
        for row_idx, value in enumerate(values, 2):
            ref_cell = ws_ref.cell(row=row_idx, column=col_idx, value=value)
            ref_cell.border = border

    def add_list_validation(col_letter, ref_col, values_count, label):
        if values_count <= 0:
            return
        formula = f"'Referência'!${ref_col}$2:${ref_col}${values_count + 1}"
        dv = DataValidation(type='list', formula1=formula, allow_blank=True)
        dv.errorTitle = f'{label} inválido'
        dv.error = f'Escolha um valor cadastrado na aba Referência para {label}.'
        dv.showErrorMessage = True
        ws.add_data_validation(dv)
        dv.add(f'{col_letter}2:{col_letter}501')

    add_list_validation('C', 'A', len(setor_labels), 'SETOR')
    add_list_validation('D', 'B', len(origem_labels), 'ORIGEM DO RECURSO')
    add_list_validation('E', 'C', len(rubrica_labels), 'RUBRICA')
    add_list_validation('I', 'D', len(situacao_labels), 'SITUAÇÃO')

    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = 'A1:I1'
    ws_ref.freeze_panes = 'A2'

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_despesas.xlsx"'
    wb.save(response)
    return response


def _is_rubrica_material(rubrica_str):
    s = (rubrica_str or '').lower()
    return 'consumo' in s or 'permanente' in s


def _contexto_despesa(ano_atual):
    def build_rubrica_meta():
        meta = {}
        for rb in Rubrica.objects.filter(ativo=True).select_related('natureza'):
            label = str(rb)
            natureza_key = _orc_norm(rb.natureza.nome if rb.natureza else '').lower()
            for alias in {label, rb.codigo, rb.nome}:
                key = _orc_norm(alias)
                if key:
                    meta[key] = {
                        'label': label,
                        'codigo': rb.codigo,
                        'natureza_key': natureza_key,
                    }
        return meta

    rubrica_meta = build_rubrica_meta()

    def rubrica_info(value):
        label = rubrica_normalizada(value)
        info = rubrica_meta.get(_orc_norm(label))
        if info:
            return info
        codigo = label.split(' - ', 1)[0].strip() if label else ''
        return {'label': label, 'codigo': codigo, 'natureza_key': ''}

    """Monta o contexto de recursos orçamentários para o formulário de despesa."""
    # Todos os anos: permite lançar despesas de exercícios anteriores. O ano é
    # escolhido na cascata do formulário (campo Ano Fiscal), evitando ambiguidade
    # entre recursos de mesma combinação setor/origem/natureza/rubrica em anos distintos.
    recursos = (
        RecursoOrcamentario.objects
        .select_related('setor')
        .order_by('-ano_fiscal', 'setor__sigla', 'origem_recurso', 'natureza', 'rubrica')
    )
    recursos_json = json.dumps([
        {
            'id': r.pk,
            'ano_fiscal': r.ano_fiscal,
            'setor': str(r.setor_id) if r.setor_id else '',
            'setor_label': _setor_catalog_label(r.setor),
            'origem_recurso': r.origem_recurso,
            'natureza': r.natureza,
            'natureza_key': _orc_norm(r.natureza).lower(),
            'rubrica': r.rubrica,
            'rubrica_norm': _orc_norm(rubrica_info(r.rubrica)['label']),
            'rubrica_codigo': rubrica_info(r.rubrica)['codigo'],
            'is_material': _is_rubrica_material(r.rubrica),
            'saldo_atual': float(r.saldo_atual),
        }
        for r in RecursoOrcamentario.precarregar_saldos(recursos)
    ])
    itens = (
        RegistroPrecoItem.objects
        .select_related('registro', 'registro__pregao')
        .order_by('registro__numero_pregao', 'numero_item')
    )
    licitacao_itens = []
    for item in itens:
        rub_info = rubrica_info(item.rubrica)
        situacao = item.situacao_vigencia
        licitacao_itens.append({
            'id': item.pk,
            'pregao': item.registro.numero_pregao,
            'origem': item.registro.get_origem_display(),
            'origem_key': item.registro.origem,
            'item': item.numero_item,
            'material_licitado': item.material_licitado,
            'material': item.material,
            'rubrica': rub_info['label'] or item.rubrica,
            'rubrica_norm': _orc_norm(rub_info['label'] or item.rubrica),
            'rubrica_codigo': rub_info['codigo'],
            'natureza_key': rub_info['natureza_key'],
            'unidade': item.unidade,
            'valor': float(item.valor or 0),
            'saldo_unidade': item.saldo_unidade,
            'validade': item.validade_efetiva.isoformat() if item.validade_efetiva else '',
            'situacao': situacao,
            'situacao_label': _registro_situacao_label(situacao),
            'pregao_id': item.registro.pregao_id,
            'marca': item.marca,
        })
    # Um PDI por vigência: o formulário usa o do exercício (ano) da despesa.
    pdis = []
    for pdi in Pdi.objects.prefetch_related('perspectivas__objetivos__indicadores'):
        pdis.append({'id': pdi.pk, 'nome': pdi.nome, 'ano_inicio': pdi.ano_inicio,
                     'ano_fim': pdi.ano_fim, 'perspectivas': _pdi_hierarquia(pdi)})

    return {
        'recursos_json': recursos_json,
        'licitacao_itens_json': json.dumps(licitacao_itens),
        'pdis_json': json.dumps(pdis),
        'ano_atual': ano_atual,
    }


def _pdi_hierarquia(pdi):
    pdi_hier = []
    for p in pdi.perspectivas.all():
        pdi_hier.append({
            'id': p.pk,
            'nome': p.nome,
            'codigo': p.codigo or '',
            'objetivos': [
                {
                    'id': o.pk,
                    'nome': o.nome,
                    'codigo': o.codigo or '',
                    'perspectiva_id': p.pk,
                    'indicadores': [
                        {'id': i.pk, 'nome': i.nome, 'codigo': i.codigo or '', 'objetivo_id': o.pk}
                        for i in o.indicadores.all()
                    ],
                }
                for o in p.objetivos.all()
            ],
        })
    return pdi_hier


def _validar_itens_despesa(itens_payload, recurso, exigir_valor_positivo=True, itens_legados=()):
    """Valida as linhas de itens enviadas pelo formulário de despesa (JSON).

    Retorna (linhas, erros, total). Cada linha traz is_livre, item, discriminacao,
    quantidade, valor_unitario, valor_comprometido e pdi_links.
    itens_legados: ids de itens de licitação já gravados na despesa em edição —
    não são barrados pela checagem de rubrica (despesas antigas)."""
    erros = []
    linhas = []
    total = Decimal('0')
    if not isinstance(itens_payload, list):
        return [], ['A lista de itens da despesa não pôde ser lida.'], total

    item_ids = [
        row.get('registro_preco_item') for row in itens_payload
        if isinstance(row, dict) and row.get('registro_preco_item') and not row.get('is_livre')
    ]
    item_map = {
        str(item.pk): item
        for item in RegistroPrecoItem.objects.select_related('registro', 'registro__pregao').filter(
            pk__in=[i for i in item_ids if str(i).isdigit()])
    }
    legados = {str(i) for i in itens_legados if i}

    recurso_rubrica = rubrica_normalizada(recurso.rubrica) if recurso else ''
    recurso_codigo = recurso_rubrica.split(' - ', 1)[0].strip() if recurso_rubrica else ''
    for idx, row in enumerate(itens_payload, start=1):
        if not isinstance(row, dict):
            erros.append(f'Linha {idx}: item inválido.')
            continue
        # Valores vindos do JavaScript: ponto é sempre separador decimal.
        quantidade = _orc_parse_decimal(row.get('quantidade'), ponto_milhar=False) or Decimal('0')
        valor_unitario = _orc_parse_decimal(row.get('valor_unitario'), ponto_milhar=False) or Decimal('0')
        pdi_links = row.get('pdi_links') or []
        if not isinstance(pdi_links, list):
            pdi_links = []

        if quantidade <= 0:
            erros.append(f'Linha {idx}: informe quantidade maior que zero.')
            continue
        if valor_unitario < 0 or (exigir_valor_positivo and valor_unitario == 0):
            erros.append(f'Linha {idx}: informe valor unitário maior que zero.')
            continue

        if row.get('is_livre'):
            discriminacao_livre = str(row.get('discriminacao') or '').strip()[:500]
            if not discriminacao_livre:
                erros.append(f'Linha {idx}: informe a descrição do bem ou serviço.')
                continue
            item = None
        else:
            discriminacao_livre = None
            item = item_map.get(str(row.get('registro_preco_item')))
            if not item:
                erros.append(f'Linha {idx}: item de licitação não encontrado.')
                continue
            item_rubrica = rubrica_normalizada(item.rubrica)
            item_codigo = item_rubrica.split(' - ', 1)[0].strip() if item_rubrica else ''
            rubrica_compativel = (
                _orc_norm(item_rubrica) == _orc_norm(recurso_rubrica)
                or (item_codigo and recurso_codigo and item_codigo == recurso_codigo)
            )
            # Itens de licitação vencidos são permitidos: a equipe precisa registrar
            # despesas vinculadas a pregões cuja validade já expirou.
            if recurso and not rubrica_compativel and str(item.pk) not in legados:
                erros.append(f'Linha {idx}: a rubrica do item não corresponde à rubrica do recurso selecionado.')
                continue

        valor_comprometido = (quantidade * valor_unitario).quantize(Decimal('0.01'))
        total += valor_comprometido
        linhas.append({'is_livre': item is None, 'item': item,
                       'discriminacao': discriminacao_livre,
                       'quantidade': quantidade, 'valor_unitario': valor_unitario,
                       'valor_comprometido': valor_comprometido, 'pdi_links': pdi_links})
    return linhas, erros, total


def _campos_linha_despesa(linha):
    """Campos de uma Despesa que dependem do item (valores, licitação e PDI)."""
    def optional_fk(model, value):
        return model.objects.filter(pk=value).first() if str(value or '').isdigit() else None

    pdi_links = linha['pdi_links']
    primeiro = pdi_links[0] if pdi_links and isinstance(pdi_links[0], dict) else {}
    campos = dict(
        quantidade=linha['quantidade'],
        valor_unitario=linha['valor_unitario'],
        valor_comprometido=linha['valor_comprometido'],
        perspectiva_pdi=optional_fk(PdiPerspectiva, primeiro.get('perspectiva_id')),
        objetivo_pdi=optional_fk(PdiObjetivoEstrategico, primeiro.get('objetivo_id')),
        indicador_pdi=optional_fk(PdiIndicador, primeiro.get('indicador_id')),
        pdi_vinculos=pdi_links,
    )
    if linha['is_livre']:
        campos.update(pregao_ref='', pregao=None, registro_preco_item=None,
                      discriminacao=linha['discriminacao'], categoria_material='')
    else:
        item = linha['item']
        campos.update(pregao_ref=item.registro.numero_pregao, pregao=item.registro.pregao,
                      registro_preco_item=item, discriminacao=item.material,
                      categoria_material=item.marca)
    return campos


def _render_erros_despesa(request, erros, ctx, ano_atual):
    for erro in erros[:5]:
        messages.error(request, erro)
    if len(erros) > 5:
        messages.error(request, f'Há mais {len(erros) - 5} pendência(s) na despesa.')
    ctx.update(_contexto_despesa(ano_atual))
    return render(request, 'orcamento/despesa_form.html', ctx)


@gestor_financeiro_required
def despesa_create(request):
    from datetime import date
    ano_atual = date.today().year
    pregao_pk = request.GET.get('pregao')
    initial = {'pregao': pregao_pk} if pregao_pk else {}
    registro_item_pk = request.GET.get('registro_preco_item')
    if registro_item_pk:
        registro_item = get_object_or_404(
            RegistroPrecoItem.objects.select_related('registro'),
            pk=registro_item_pk,
        )
        initial.update({
            'registro_preco_item': registro_item.pk,
            'pregao': registro_item.registro.pregao_id,
            'pregao_ref': registro_item.registro.numero_pregao,
            'discriminacao': registro_item.material,
            'valor_unitario': registro_item.valor,
            'valor_comprometido': registro_item.valor,
            'quantidade': 1,
            'categoria_material': registro_item.marca,
        })
    itens_json = request.POST.get('despesa_itens_json', '').strip()
    if request.method == 'POST' and itens_json:
        form = DespesaForm(request.POST, initial=initial)
        erros = []
        try:
            itens_payload = json.loads(itens_json)
        except json.JSONDecodeError:
            itens_payload = []
            erros.append('A lista de itens da despesa não pôde ser lida.')

        recurso = None
        recurso_id = request.POST.get('recurso') or request.POST.get('id_recurso')
        if recurso_id and str(recurso_id).isdigit():
            recurso = RecursoOrcamentario.objects.select_related('setor').filter(pk=recurso_id).first()
        if not recurso:
            erros.append('Selecione o recurso que será utilizado para esta despesa.')

        data_despesa = _registro_parse_date(request.POST.get('data_despesa'))
        if not data_despesa:
            erros.append('Informe a data da despesa.')

        situacao = request.POST.get('situacao') or 'empenhada'
        situacoes_validas = set(SituacaoDespesa.chaves_ativas())
        if situacao not in situacoes_validas:
            erros.append('Informe uma situação válida para a despesa.')

        if not itens_payload:
            erros.append('Adicione pelo menos um item à despesa.')

        linhas, erros_itens, total_lote = _validar_itens_despesa(itens_payload or [], recurso)
        erros.extend(erros_itens)

        if recurso and total_lote > recurso.saldo_atual:
            erros.append(f'Valor total excede o saldo disponível do recurso selecionado (R$ {recurso.saldo_atual:,.2f}).')

        if erros:
            return _render_erros_despesa(request, erros, {'form': form}, ano_atual)

        with transaction.atomic():
            for linha in linhas:
                Despesa.objects.create(
                    data_despesa=data_despesa,
                    requisicao=request.POST.get('requisicao', ''),
                    nota_empenho=request.POST.get('nota_empenho', ''),
                    rubrica=recurso.rubrica,
                    setor=recurso.setor,
                    recurso=recurso,
                    situacao=situacao,
                    observacao=request.POST.get('observacao', ''),
                    natureza=recurso.natureza,
                    criada_por=request.user,
                    **_campos_linha_despesa(linha),
                )
        messages.success(request, f'{len(linhas)} item(ns) de despesa registrado(s).')
        return redirect('despesa_list')

    form = DespesaForm(request.POST or None, initial=initial)
    if form.is_valid():
        d = form.save(commit=False)
        d.criada_por = request.user
        d.save()
        messages.success(request, 'Despesa registrada.')
        return redirect('despesa_list')
    ctx = {'form': form}
    ctx.update(_contexto_despesa(ano_atual))
    return render(request, 'orcamento/despesa_form.html', ctx)


@gestor_financeiro_required
def despesa_edit(request, pk):
    from datetime import date
    from decimal import ROUND_HALF_UP
    obj = get_object_or_404(Despesa, pk=pk)
    ano_atual = obj.recurso.ano_fiscal if obj.recurso_id else date.today().year
    form = DespesaForm(request.POST or None, instance=obj)
    if form.is_valid():
        # Valores originais (o form.is_valid() já copiou os dados do POST para obj).
        original = Despesa.objects.get(pk=obj.pk)
        itens_json = (request.POST.get('despesa_itens_json') or '').strip()
        try:
            itens_payload = json.loads(itens_json) if itens_json else []
        except (ValueError, TypeError):
            itens_payload = None

        if itens_payload is None:
            return _render_erros_despesa(
                request, ['A lista de itens da despesa não pôde ser lida. Nada foi alterado.'],
                {'form': form, 'object': obj, 'itens_iniciais_json': '[]'}, ano_atual)

        if not itens_payload:
            form.save()
            messages.success(request, 'Despesa atualizada.')
            return redirect('despesa_list')

        # Cada despesa gravada corresponde a um item. Na edição o 1º item atualiza
        # esta despesa e os demais itens viram despesas novas com o mesmo
        # cabeçalho (data, NE, recurso, situação...) — nada é descartado.
        recurso = form.cleaned_data['recurso']
        situacao = form.cleaned_data.get('situacao') or original.situacao
        linhas, erros, total = _validar_itens_despesa(
            itens_payload, recurso, exigir_valor_positivo=False,
            itens_legados=[original.registro_preco_item_id],
        )
        sem_impacto = set(SituacaoDespesa.chaves_sem_impacto())
        if not erros and situacao not in sem_impacto:
            saldo = recurso.saldo_atual
            if original.recurso_id == recurso.pk and original.situacao not in sem_impacto:
                saldo += original.valor_comprometido or Decimal('0')
            if total > saldo:
                erros.append(
                    f'Valor total dos itens (R$ {total:,.2f}) excede o saldo disponível do '
                    f'recurso selecionado (R$ {saldo:,.2f}).'
                )
        if erros:
            return _render_erros_despesa(
                request, erros, {'form': form, 'object': obj, 'itens_iniciais_json': '[]'}, ano_atual)

        with transaction.atomic():
            despesa = form.save(commit=False)
            for campo, valor in _campos_linha_despesa(linhas[0]).items():
                setattr(despesa, campo, valor)
            despesa.save()
            for linha in linhas[1:]:
                Despesa.objects.create(
                    data_despesa=despesa.data_despesa,
                    requisicao=despesa.requisicao,
                    nota_empenho=despesa.nota_empenho,
                    rubrica=despesa.rubrica,
                    setor=despesa.setor,
                    recurso=despesa.recurso,
                    situacao=despesa.situacao,
                    observacao=despesa.observacao,
                    natureza=despesa.natureza,
                    criada_por=request.user,
                    **_campos_linha_despesa(linha),
                )
        extras = len(linhas) - 1
        if extras:
            messages.success(
                request,
                f'Despesa atualizada. {extras} item(ns) adicional(is) registrado(s) como nova(s) '
                f'despesa(s) com os mesmos dados de empenho.',
            )
        else:
            messages.success(request, 'Despesa atualizada.')
        return redirect('despesa_list')

    itens_iniciais_json = '[]'
    if not request.POST:
        try:
            pdi_links = list(obj.pdi_vinculos or [])
        except Exception:
            pdi_links = []
        if not pdi_links and (obj.perspectiva_pdi_id or obj.objetivo_pdi_id or obj.indicador_pdi_id):
            pdi_links = [{
                'perspectiva_id':   obj.perspectiva_pdi_id,
                'perspectiva_nome': obj.perspectiva_pdi.nome if obj.perspectiva_pdi_id else '',
                'objetivo_id':      obj.objetivo_pdi_id,
                'objetivo_nome':    obj.objetivo_pdi.nome if obj.objetivo_pdi_id else '',
                'indicador_id':     obj.indicador_pdi_id,
                'indicador_nome':   obj.indicador_pdi.nome if obj.indicador_pdi_id else '',
            }]

        qtd = obj.quantidade or Decimal('1')
        if qtd <= 0:
            qtd = Decimal('1')
        val_comp = obj.valor_comprometido or Decimal('0')
        # Derivar val_unit de valor_comprometido (fonte da verdade financeira)
        if val_comp > 0:
            val_unit = (val_comp / qtd).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            val_unit = obj.valor_unitario or Decimal('0')
        # Quantidade como inteiro quando for inteiro
        qtd_str = str(int(qtd)) if qtd == int(qtd) else str(qtd.normalize())
        val_unit_str = format(val_unit, 'f')

        if _is_rubrica_material(obj.rubrica) and obj.registro_preco_item_id:
            raw = json.dumps([{
                'registro_preco_item': str(obj.registro_preco_item_id),
                'quantidade': qtd_str,
                'valor_unitario': val_unit_str,
                'saldo_unidade': None,
                'unidade': '',
                'pdi_links': pdi_links,
            }], ensure_ascii=False)
        else:
            raw = json.dumps([{
                'id': 'livre_1',
                'discriminacao': obj.discriminacao or '',
                'rubrica': obj.rubrica or '',
                'quantidade': qtd_str,
                'valor_unitario': val_unit_str,
                'pdi_links': pdi_links,
                'is_livre': True,
            }], ensure_ascii=False)
        itens_iniciais_json = raw.replace('</', '<\\/')

    ctx = {'form': form, 'object': obj, 'itens_iniciais_json': itens_iniciais_json}
    ctx.update(_contexto_despesa(ano_atual))
    return render(request, 'orcamento/despesa_form.html', ctx)


@gestor_financeiro_required
def despesa_delete(request, pk):
    obj = get_object_or_404(Despesa, pk=pk)
    if request.method == 'POST':
        obj.delete()
        messages.success(request, 'Despesa excluída.')
        return redirect('despesa_list')
    return render(request, 'orcamento/despesa_confirm_delete.html', {'object': obj})


@gestor_financeiro_required
def despesa_excluir_lote(request):
    if request.method != 'POST':
        return redirect('despesa_list')
    pks = request.POST.getlist('pks')
    if not pks:
        messages.warning(request, 'Nenhuma despesa selecionada.')
        return redirect('despesa_list')
    excluidos = Despesa.objects.filter(pk__in=pks).count()
    Despesa.objects.filter(pk__in=pks).delete()
    messages.success(request, f'{excluidos} despesa(s) excluída(s).')
    return redirect('despesa_list')


# ── Administração — Usuários ─────────────────────────────────────────────────
# As contas passaram para o módulo de Gestão (core/views_gestao.py). Estas rotas
# antigas só redirecionam, para não quebrar favoritos e links já enviados.

def orc_usuario_list(request):
    return redirect('gestao_usuario_list')


def orc_usuario_create(request):
    return redirect('gestao_usuario_create')


def orc_usuario_edit(request, pk):
    return redirect('gestao_usuario_edit', pk=pk)


def orc_usuario_toggle(request, pk):
    from core.views import gestao_usuario_toggle_ativo
    return gestao_usuario_toggle_ativo(request, pk)


def orc_usuario_apagar(request, pk):
    from core.views import gestao_usuario_apagar
    return gestao_usuario_apagar(request, pk)


@gestor_financeiro_pleno_required
def orc_cadastros(request):
    naturezas = NaturezaRecurso.objects.all()
    rubricas  = Rubrica.objects.select_related('natureza').all()
    origens   = OrigemRecurso.objects.all()
    situacoes = SituacaoDespesa.objects.all()
    return render(request, 'orcamento/admin/cadastros.html', {
        'naturezas':         naturezas,
        'rubricas':          rubricas,
        'naturezas_choices': naturezas,
        'origens':           origens,
        'situacoes':         situacoes,
    })


# ── Cadastros — Natureza do Recurso ──────────────────────────────────────────

@gestor_financeiro_pleno_required
def orc_natureza_create(request):
    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        if nome:
            if NaturezaRecurso.objects.filter(nome__iexact=nome).exists():
                messages.warning(request, f'Já existe uma natureza com o nome "{nome}".')
            else:
                ordem = NaturezaRecurso.objects.count() + 1
                NaturezaRecurso.objects.create(nome=nome, ordem=ordem)
                messages.success(request, f'Natureza "{nome}" criada com sucesso.')
        else:
            messages.error(request, 'Informe um nome para a natureza.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_natureza_edit(request, pk):
    obj = get_object_or_404(NaturezaRecurso, pk=pk)
    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        if nome:
            if NaturezaRecurso.objects.filter(nome__iexact=nome).exclude(pk=pk).exists():
                messages.warning(request, f'Já existe outra natureza com o nome "{nome}".')
            else:
                obj.nome = nome
                obj.save()
                messages.success(request, f'Natureza atualizada para "{nome}".')
        else:
            messages.error(request, 'Informe um nome para a natureza.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_natureza_toggle(request, pk):
    obj = get_object_or_404(NaturezaRecurso, pk=pk)
    if request.method == 'POST':
        obj.ativo = not obj.ativo
        obj.save()
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_natureza_delete(request, pk):
    obj = get_object_or_404(NaturezaRecurso, pk=pk)
    if request.method == 'POST':
        nome = obj.nome
        obj.delete()
        messages.success(request, f'Natureza "{nome}" excluída.')
    return redirect('orc_cadastros')


# ── Cadastros — Rubrica ───────────────────────────────────────────────────────

@gestor_financeiro_pleno_required
def orc_rubrica_create(request):
    if request.method == 'POST':
        codigo = request.POST.get('codigo', '').strip()
        nome   = request.POST.get('nome', '').strip()
        nat_pk = request.POST.get('natureza', '').strip()
        if not codigo or not nome:
            messages.error(request, 'Preencha o código e o nome da rubrica.')
        else:
            natureza = NaturezaRecurso.objects.filter(pk=nat_pk).first() if nat_pk else None
            ordem    = Rubrica.objects.count() + 1
            Rubrica.objects.create(codigo=codigo, nome=nome, natureza=natureza, ordem=ordem)
            messages.success(request, f'Rubrica "{codigo} - {nome}" criada com sucesso.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_rubrica_edit(request, pk):
    obj = get_object_or_404(Rubrica, pk=pk)
    if request.method == 'POST':
        codigo = request.POST.get('codigo', '').strip()
        nome   = request.POST.get('nome', '').strip()
        nat_pk = request.POST.get('natureza', '').strip()
        if not codigo or not nome:
            messages.error(request, 'Preencha o código e o nome da rubrica.')
        else:
            obj.codigo   = codigo
            obj.nome     = nome
            obj.natureza = NaturezaRecurso.objects.filter(pk=nat_pk).first() if nat_pk else None
            obj.save()
            messages.success(request, f'Rubrica "{codigo} - {nome}" atualizada.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_rubrica_toggle(request, pk):
    obj = get_object_or_404(Rubrica, pk=pk)
    if request.method == 'POST':
        obj.ativo = not obj.ativo
        obj.save()
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_rubrica_delete(request, pk):
    obj = get_object_or_404(Rubrica, pk=pk)
    if request.method == 'POST':
        label = str(obj)
        obj.delete()
        messages.success(request, f'Rubrica "{label}" excluída.')
    return redirect('orc_cadastros')


# ── Cadastros — Origem do Recurso ─────────────────────────────────────────────

@gestor_financeiro_pleno_required
def orc_origem_create(request):
    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        if nome:
            if OrigemRecurso.objects.filter(nome__iexact=nome).exists():
                messages.warning(request, f'Já existe uma origem com o nome "{nome}".')
            else:
                ordem = OrigemRecurso.objects.count() + 1
                OrigemRecurso.objects.create(nome=nome, ordem=ordem)
                messages.success(request, f'Origem "{nome}" criada com sucesso.')
        else:
            messages.error(request, 'Informe um nome para a origem.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_origem_edit(request, pk):
    obj = get_object_or_404(OrigemRecurso, pk=pk)
    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        if nome:
            if OrigemRecurso.objects.filter(nome__iexact=nome).exclude(pk=pk).exists():
                messages.warning(request, f'Já existe outra origem com o nome "{nome}".')
            else:
                obj.nome = nome
                obj.save()
                messages.success(request, f'Origem atualizada para "{nome}".')
        else:
            messages.error(request, 'Informe um nome para a origem.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_origem_toggle(request, pk):
    obj = get_object_or_404(OrigemRecurso, pk=pk)
    if request.method == 'POST':
        obj.ativo = not obj.ativo
        obj.save()
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_origem_delete(request, pk):
    obj = get_object_or_404(OrigemRecurso, pk=pk)
    if request.method == 'POST':
        nome = obj.nome
        obj.delete()
        messages.success(request, f'Origem "{nome}" excluída.')
    return redirect('orc_cadastros')


# ── Licitações do IRP ─────────────────────────────────────────────────────────

@gestor_financeiro_pleno_required
def orc_situacao_despesa_create(request):
    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        impacta_saldo = request.POST.get('impacta_saldo') == 'on'
        badge = request.POST.get('badge', '').strip() or 'bg-secondary'
        if nome:
            if SituacaoDespesa.objects.filter(nome__iexact=nome).exists():
                messages.warning(request, f'Já existe uma situação de despesa com o nome "{nome}".')
            else:
                ordem = SituacaoDespesa.objects.count() + 1
                SituacaoDespesa.objects.create(
                    nome=nome,
                    ordem=ordem,
                    impacta_saldo=impacta_saldo,
                    badge=badge,
                )
                messages.success(request, f'Situação "{nome}" criada com sucesso.')
        else:
            messages.error(request, 'Informe um nome para a situação da despesa.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_situacao_despesa_edit(request, pk):
    obj = get_object_or_404(SituacaoDespesa, pk=pk)
    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        if nome:
            if SituacaoDespesa.objects.filter(nome__iexact=nome).exclude(pk=pk).exists():
                messages.warning(request, f'Já existe outra situação de despesa com o nome "{nome}".')
            else:
                obj.nome = nome
                obj.impacta_saldo = request.POST.get('impacta_saldo') == 'on'
                obj.badge = request.POST.get('badge', '').strip() or 'bg-secondary'
                obj.save()
                messages.success(request, f'Situação atualizada para "{nome}".')
        else:
            messages.error(request, 'Informe um nome para a situação da despesa.')
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_situacao_despesa_toggle(request, pk):
    obj = get_object_or_404(SituacaoDespesa, pk=pk)
    if request.method == 'POST':
        obj.ativo = not obj.ativo
        obj.save()
    return redirect('orc_cadastros')


@gestor_financeiro_pleno_required
def orc_situacao_despesa_delete(request, pk):
    obj = get_object_or_404(SituacaoDespesa, pk=pk)
    if request.method == 'POST':
        nome = obj.nome
        if Despesa.objects.filter(situacao=obj.chave).exists():
            messages.error(
                request,
                f'Não é possível excluir "{nome}" porque existem despesas com essa situação. Desative a categoria se não quiser mais usá-la.',
            )
        else:
            obj.delete()
            messages.success(request, f'Situação "{nome}" excluída.')
    return redirect('orc_cadastros')


@gestor_financeiro_required
def licitacao_list(request):
    # A lista mostra só os dados do pregão e da IRP: não carrega os itens
    pregoes = Pregao.objects.select_related('irp').order_by('-atualizado_em')
    return render(request, 'orcamento/licitacao_list.html', {'pregoes': pregoes})


REGISTRO_PRECO_HEADERS = [
    'Pregão', 'Material Licitado', 'Item', 'Material', 'Rubrica', 'Unidade', 'Qtd. Emp.',
    'Marca', 'Valor', 'Saldo UFPB', 'Saldo Unidade', 'Validade',
]


def _registro_parse_date(value):
    from datetime import date, datetime
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        try:
            from openpyxl.utils.datetime import from_excel
            return from_excel(value).date()
        except Exception:
            return None

    text = str(value).strip()
    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _registro_preco_chave(*parts):
    raw = '|'.join(_orc_norm(p) for p in parts)
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


def _registro_situacao_label(situacao):
    return {
        'vigente': 'Vigente',
        'a_vencer': 'A vencer',
        'vencido': 'Vencido',
        'sem_validade': 'Sem validade',
    }.get(situacao, situacao)


def _add_um_ano(data):
    if not data:
        return None
    try:
        return data.replace(year=data.year + 1)
    except ValueError:
        return data.replace(year=data.year + 1, day=28)


def _registro_validade_irp(pregao):
    data_base = getattr(pregao, 'data_publicacao', None) or pregao.data_homologacao
    return _add_um_ano(data_base)


def _format_quantidade_saldo_unidade(value):
    if value in (None, ''):
        return ''
    quant = Decimal(value)
    text = f'{quant:.3f}'.rstrip('0').rstrip('.')
    return text.replace('.', ',')


def _normalizar_unidade_registro(value):
    text = str(value or '').strip()
    if not text:
        return ''
    if _orc_norm(text).replace('.', '') in {'UNIDADE', 'UNID', 'UND'}:
        return 'UND'
    return text


def _sync_registro_preco_irp(user=None):
    criados = 0
    atualizados = 0
    pregoes = (
        Pregao.objects.filter(status='homologado')
        .select_related('irp')
        .prefetch_related('itens_pregao__item')
    )

    for pregao in pregoes:
        registro = RegistroPrecoVigente.objects.filter(origem='rp', pregao=pregao).first()
        if not registro:
            registro = RegistroPrecoVigente(origem='rp', pregao=pregao, criado_por=user)

        validade = _registro_validade_irp(pregao)
        registro.numero_pregao = pregao.numero or f'IRP-{pregao.pk}'
        registro.objeto = str(pregao.irp)
        registro.data_homologacao = pregao.data_homologacao
        registro.validade = validade
        registro.save()

        qty_homologada = {
            row['item_id']: row['total'] or Decimal('0')
            for row in HomologacaoSetorItem.objects
            .filter(
                homologacao__irp=pregao.irp,
                homologacao__status='homologada',
                quantidade_aprovada__isnull=False,
            )
            .values('item_id')
            .annotate(total=Sum('quantidade_aprovada'))
        }
        itens = pregao.itens_pregao.filter(situacao='licitado').select_related('item')
        for pi in itens:
            item = pi.item
            chave = f'rp:{pi.pk}'
            valor = pi.preco_licitado or item.preco_estimado
            saldo_unidade = _format_quantidade_saldo_unidade(
                qty_homologada.get(item.pk, Decimal('0'))
            )
            _, created = RegistroPrecoItem.objects.update_or_create(
                chave_importacao=chave,
                defaults={
                    'registro': registro,
                    'pregao_item': pi,
                    'numero_item': str(item.numero),
                    'material_licitado': (getattr(pregao.irp, 'descricao', '') or '').strip(),
                    'material': item.descricao,
                    'rubrica': rubrica_normalizada(item.rubrica),
                    'unidade': _normalizar_unidade_registro(item.unidade),
                    'quantidade_empenhada': item.quantidade_total,
                    'marca': '',
                    'valor': valor,
                    'saldo': None,
                    'saldo_unidade': saldo_unidade,
                    'validade': validade,
                }
            )
            criados += 1 if created else 0
            atualizados += 0 if created else 1

    return criados, atualizados


@gestor_financeiro_required
def registro_preco_list(request):
    q = request.GET.get('q', '').strip()
    origem = request.GET.get('origem', '').strip()
    situacao = request.GET.get('situacao', '').strip()

    qs = (
        RegistroPrecoItem.objects
        .select_related('registro', 'pregao_item__item')
        .order_by('registro__numero_pregao', 'numero_item')
    )
    if q:
        qs = qs.filter(
            Q(material_licitado__icontains=q) |
            Q(material__icontains=q) |
            Q(marca__icontains=q) |
            Q(rubrica__icontains=q) |
            Q(registro__numero_pregao__icontains=q) |
            Q(numero_item__icontains=q)
        )
    if origem:
        qs = qs.filter(registro__origem=origem)

    itens = list(qs)
    if situacao:
        itens = [i for i in itens if i.situacao_vigencia == situacao]

    registros = {i.registro_id: i.registro for i in itens}
    stats = {
        'total': len(itens),
        'vigentes': sum(1 for i in itens if i.situacao_vigencia == 'vigente'),
        'a_vencer': sum(1 for i in itens if i.situacao_vigencia == 'a_vencer'),
        'vencidos': sum(1 for i in itens if i.situacao_vigencia == 'vencido'),
        'pregoes_total': len(registros),
        'pregoes_vigentes': sum(1 for r in registros.values() if r.situacao_vigencia == 'vigente'),
    }
    pagina = paginar(request, itens)
    ctx = {
        'itens': pagina,
        'page_obj': pagina,
        'stats': stats,
        'filtros': {'q': q, 'origem': origem, 'situacao': situacao},
        'situacao_label': _registro_situacao_label,
    }
    return render(request, 'orcamento/registro_preco_list.html', ctx)


@gestor_financeiro_required
def registro_preco_sync_irp(request):
    if request.method != 'POST':
        return redirect('registro_preco_list')
    criados, atualizados = _sync_registro_preco_irp(request.user)
    messages.success(
        request,
        f'Registros do módulo IRP sincronizados: {criados} criado(s), {atualizados} atualizado(s).'
    )
    return redirect('registro_preco_list')


@gestor_financeiro_required
def registro_preco_excluir_lote(request):
    if request.method != 'POST':
        return redirect('registro_preco_list')
    pks = request.POST.getlist('pks')
    if not pks:
        messages.info(request, 'Nenhum item selecionado para exclusão.')
        return redirect('registro_preco_list')
    qs = RegistroPrecoItem.objects.filter(pk__in=pks)
    total = qs.count()
    qs.delete()
    messages.success(request, f'{total} item(ns) de registro de preço excluído(s).')
    return redirect('registro_preco_list')


@gestor_financeiro_required
def registro_preco_template_xlsx(request):
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Registro de Preço'

    header_fill = PatternFill('solid', fgColor='B7DEE8')
    border = Border(bottom=Side(style='thin', color='9FBAC4'))
    for col, header in enumerate(REGISTRO_PRECO_HEADERS, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True, color='000000')
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = border

    widths = [18, 60, 10, 60, 38, 16, 14, 24, 16, 16, 16, 16]
    for idx, width in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    ws.freeze_panes = 'A2'

    ws_ref = wb.create_sheet('Referências')
    rubricas = [str(r) for r in Rubrica.objects.filter(ativo=True).order_by('ordem', 'codigo')]
    ws_ref['A1'] = 'Rubrica'
    ws_ref['A1'].font = Font(bold=True)
    for row, value in enumerate(rubricas, 2):
        ws_ref.cell(row=row, column=1, value=value)
    ws_ref.column_dimensions['A'].width = 42

    if rubricas:
        dv = DataValidation(type='list', formula1=f"'Referências'!$A$2:$A${len(rubricas) + 1}")
        dv.errorTitle = 'Rubrica inválida'
        dv.error = 'Escolha uma rubrica cadastrada na aba Referências.'
        dv.promptTitle = 'Rubrica'
        dv.prompt = 'Selecione uma rubrica cadastrada.'
        ws.add_data_validation(dv)
        dv.add('E2:E501')

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_registro_preco_vigente.xlsx"'
    wb.save(response)
    return response


@gestor_financeiro_required
def registro_preco_importar(request):
    if request.method == 'POST':
        arquivo = request.FILES.get('arquivo')
        if not arquivo:
            messages.error(request, 'Selecione uma planilha para importar.')
            return redirect('registro_preco_importar')

        try:
            rows = _orc_rows_from_xlsx(arquivo)
        except Exception as exc:
            messages.error(request, f'Não foi possível ler a planilha: {exc}')
            return redirect('registro_preco_importar')

        criados = atualizados = 0
        erros = []
        primeira_linha = {}
        repetidas = defaultdict(list)
        for idx, row in enumerate(rows, 2):
            numero_pregao = str(row.get(_orc_norm('Pregão')) or row.get(_orc_norm('Pregao')) or '').strip()
            numero_item = str(row.get(_orc_norm('Item')) or '').strip()
            material_licitado = str(row.get(_orc_norm('Material Licitado')) or '').strip()
            material = str(row.get(_orc_norm('Material')) or '').strip()
            rubrica_raw = str(row.get(_orc_norm('Rubrica')) or '').strip()
            unidade = _normalizar_unidade_registro(
                row.get(_orc_norm('Unidade')) or
                row.get(_orc_norm('Unid.')) or
                row.get(_orc_norm('Unid')) or
                row.get(_orc_norm('Und.')) or
                row.get(_orc_norm('Und')) or
                ''
            )
            marca = str(row.get(_orc_norm('Marca')) or '').strip()
            saldo_unidade = str(
                row.get(_orc_norm('Saldo Unidade')) or
                row.get(_orc_norm('Saldo Und.')) or
                row.get(_orc_norm('Saldo Und')) or
                ''
            ).strip()
            validade = _registro_parse_date(row.get(_orc_norm('Validade')))

            if not (numero_pregao and numero_item and material):
                erros.append(f'Linha {idx}: Pregão, Item e Material são obrigatórios.')
                continue
            try:
                rubrica = rubrica_normalizada(rubrica_raw, strict=bool(rubrica_raw))
            except ValueError as exc:
                erros.append(f'Linha {idx}: {exc}')
                continue

            quantidade_empenhada = _orc_parse_decimal(
                row.get(_orc_norm('Qtd. Emp.')) or row.get(_orc_norm('Qtd Emp'))
            )
            valor = _orc_parse_decimal(row.get(_orc_norm('Valor')))
            saldo = _orc_parse_decimal(
                row.get(_orc_norm('Saldo UFPB')) or
                row.get(_orc_norm('Saldo'))
            )
            chave = 'sipac:' + _registro_preco_chave(numero_pregao, numero_item, material, marca, validade or '')
            # Mesmo item repetido na planilha: não sobrescreve em silêncio a 1ª linha.
            if chave in primeira_linha:
                repetidas[chave].append(idx)
                continue
            primeira_linha[chave] = idx

            registro = RegistroPrecoVigente.objects.filter(
                origem='sipac',
                numero_pregao=numero_pregao,
            ).first()
            if not registro:
                registro = RegistroPrecoVigente(
                    origem='sipac',
                    numero_pregao=numero_pregao,
                    criado_por=request.user,
                )
            registro.objeto = registro.objeto or f'Pregão {numero_pregao}'
            if validade and (not registro.validade or validade > registro.validade):
                registro.validade = validade
            registro.save()

            _, created = RegistroPrecoItem.objects.update_or_create(
                chave_importacao=chave,
                defaults={
                    'registro': registro,
                    'pregao_item': None,
                    'numero_item': numero_item,
                    'material_licitado': material_licitado,
                    'material': material,
                    'rubrica': rubrica,
                    'unidade': unidade,
                    'quantidade_empenhada': quantidade_empenhada,
                    'marca': marca,
                    'valor': valor,
                    'saldo': saldo,
                    'saldo_unidade': saldo_unidade,
                    'validade': validade,
                }
            )
            criados += 1 if created else 0
            atualizados += 0 if created else 1

        if erros:
            messages.warning(request, 'Importação concluída com alertas: ' + ' | '.join(erros[:8]))
        aviso_rep = _aviso_linhas_repetidas(
            primeira_linha, repetidas, 'item (pregão, item, material, marca e validade)')
        if aviso_rep:
            messages.warning(request, aviso_rep)
        messages.success(request, f'Importação SIPAC concluída: {criados} criado(s), {atualizados} atualizado(s).')
        return redirect('registro_preco_list')

    return render(request, 'orcamento/registro_preco_importar.html')
