"""Módulo de Gestão: cadastro do PDI por exercício (vigência), com perspectivas,
objetivos estratégicos, indicadores e metas por ano."""
import re

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from orcamento.forms import PdiForm, PdiIndicadorForm, PdiObjetivoForm, PdiPerspectivaForm, valor_da_meta
from orcamento.models import (Despesa, Pdi, PdiIndicador, PdiMeta, PdiObjetivoEstrategico,
                              PdiPerspectiva)
from orcamento import pdi_oficial

from .views_gestao import gestao_required

FORM_TPL = 'core/gestao/pdi_form.html'


def _despesas_vinculadas(pdi):
    """Quantas despesas citam algum item deste PDI (campos antigos ou vínculos múltiplos)."""
    persp = set(pdi.perspectivas.values_list('pk', flat=True))
    obj = set(PdiObjetivoEstrategico.objects.filter(perspectiva__pdi=pdi).values_list('pk', flat=True))
    ind = set(PdiIndicador.objects.filter(objetivo__perspectiva__pdi=pdi).values_list('pk', flat=True))
    ids = set(Despesa.objects.filter(
        Q(perspectiva_pdi_id__in=persp) | Q(objetivo_pdi_id__in=obj) | Q(indicador_pdi_id__in=ind)
    ).values_list('pk', flat=True))
    for pk, vinculos in Despesa.objects.exclude(pdi_vinculos=[]).values_list('pk', 'pdi_vinculos'):
        for v in vinculos or []:
            if (v.get('perspectiva_id') in persp or v.get('objetivo_id') in obj
                    or v.get('indicador_id') in ind):
                ids.add(pk)
                break
    return len(ids)


@gestao_required
def pdi_list(request):
    ano = timezone.now().year
    pdis = list(Pdi.objects.annotate(
        n_persp=Count('perspectivas', distinct=True),
        n_obj=Count('perspectivas__objetivos', distinct=True),
        n_ind=Count('perspectivas__objetivos__indicadores', distinct=True),
    ))
    inicio = min([p.ano_inicio for p in pdis] + [ano - 1])
    fim = max([p.ano_fim for p in pdis] + [ano + 1])
    exercicios = []
    for a in range(inicio, fim + 1):
        exercicios.append({'ano': a, 'atual': a == ano,
                           'pdi': next((p for p in pdis if p.ano_inicio <= a <= p.ano_fim), None)})
    return render(request, 'core/gestao/pdi_list.html', {
        'pdis': pdis, 'exercicios': exercicios, 'ano': ano,
        'oficiais': [d for d in pdi_oficial.documentos_oficiais() if not d['existente']],
        'sem_pdi_atual': not any(e['pdi'] for e in exercicios if e['atual']),
    })


@gestao_required
def pdi_create(request):
    form = PdiForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            pdi = form.save()
            origem = form.cleaned_data.get('copiar_de')
            if origem:
                pdi_oficial.carregar(pdi_oficial.estrutura(origem, com_metas=False), pdi=pdi)
        messages.success(request, f'{pdi} cadastrado para os exercícios {pdi.ano_inicio}–{pdi.ano_fim}.')
        return redirect('gestao_pdi_detail', pdi.pk)
    return render(request, FORM_TPL, {'form': form, 'titulo': 'Novo PDI',
                                      'voltar': ('gestao_pdi_list', None)})


@gestao_required
@require_POST
def pdi_carregar_oficial(request, chave):
    try:
        pdi, cont = pdi_oficial.carregar(pdi_oficial.ler_documento(chave))
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
        return redirect('gestao_pdi_list')
    messages.success(request, (
        f'{pdi} cadastrado a partir do documento oficial: {cont["perspectivas"]} perspectivas, '
        f'{cont["objetivos"]} objetivos, {cont["indicadores"]} indicadores e {cont["metas"]} metas.'))
    return redirect('gestao_pdi_detail', pdi.pk)


@gestao_required
def pdi_detail(request, pk):
    pdi = get_object_or_404(Pdi, pk=pk)
    perspectivas = pdi.perspectivas.prefetch_related('objetivos__indicadores__metas')
    linhas = []
    for p in perspectivas:
        objetivos = []
        for o in p.objetivos.all():
            inds = []
            for i in o.indicadores.all():
                metas = {m.ano: m.descricao or (m.valor_previsto if m.valor_previsto is not None else '')
                         for m in i.metas.all()}
                inds.append({'ind': i, 'metas': [metas.get(a, '') for a in pdi.exercicios]})
            objetivos.append({'obj': o, 'indicadores': inds})
        linhas.append({'persp': p, 'objetivos': objetivos})
    n_obj = sum(len(x['objetivos']) for x in linhas)
    n_ind = sum(len(o['indicadores']) for x in linhas for o in x['objetivos'])
    return render(request, 'core/gestao/pdi_detail.html', {
        'pdi': pdi, 'linhas': linhas, 'n_obj': n_obj, 'n_ind': n_ind,
        'ano': timezone.now().year,
    })


@gestao_required
def pdi_edit(request, pk):
    pdi = get_object_or_404(Pdi, pk=pk)
    form = PdiForm(request.POST or None, instance=pdi)
    if request.method == 'POST' and form.is_valid():
        fora = PdiMeta.objects.filter(indicador__objetivo__perspectiva__pdi=pdi).exclude(
            ano__range=(form.cleaned_data['ano_inicio'], form.cleaned_data['ano_fim'])).count()
        form.save()
        msg = 'PDI atualizado.'
        if fora:
            msg += f' {fora} meta(s) de exercícios fora da nova vigência foram mantidas, mas não aparecem mais.'
        messages.success(request, msg)
        return redirect('gestao_pdi_detail', pdi.pk)
    return render(request, FORM_TPL, {'form': form, 'titulo': f'Editar {pdi}',
                                      'voltar': ('gestao_pdi_detail', pdi.pk)})


@gestao_required
@require_POST
def pdi_delete(request, pk):
    pdi = get_object_or_404(Pdi, pk=pk)
    n = _despesas_vinculadas(pdi)
    if n:
        messages.error(request, f'{pdi} não pode ser apagado: {n} despesa(s) estão vinculadas a ele. '
                                'Ajuste a vigência ou os itens em vez de apagar.')
        return redirect('gestao_pdi_detail', pdi.pk)
    nome = str(pdi)
    pdi.delete()
    messages.success(request, f'{nome} apagado.')
    return redirect('gestao_pdi_list')


# ── Perspectivas, objetivos e indicadores ──────────────────────────────────────

def _salvar_item(request, form, pdi, titulo, msg):
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, msg)
        return redirect(f"{_url_detalhe(pdi)}")
    return render(request, FORM_TPL, {'form': form, 'titulo': titulo, 'pdi': pdi,
                                      'voltar': ('gestao_pdi_detail', pdi.pk)})


def _url_detalhe(pdi):
    from django.urls import reverse
    return reverse('gestao_pdi_detail', args=[pdi.pk])


@gestao_required
def perspectiva_create(request, pdi_pk):
    pdi = get_object_or_404(Pdi, pk=pdi_pk)
    form = PdiPerspectivaForm(request.POST or None, initial={'ordem': pdi.perspectivas.count() + 1})
    form.instance.pdi = pdi
    return _salvar_item(request, form, pdi, 'Nova perspectiva', 'Perspectiva criada.')


@gestao_required
def perspectiva_edit(request, pk):
    obj = get_object_or_404(PdiPerspectiva, pk=pk)
    return _salvar_item(request, PdiPerspectivaForm(request.POST or None, instance=obj), obj.pdi,
                        'Editar perspectiva', 'Perspectiva atualizada.')


@gestao_required
def objetivo_create(request, pdi_pk):
    pdi = get_object_or_404(Pdi, pk=pdi_pk)
    if not pdi.perspectivas.exists():
        messages.error(request, 'Cadastre uma perspectiva antes dos objetivos.')
        return redirect('gestao_pdi_detail', pdi.pk)
    initial = {'perspectiva': request.GET.get('perspectiva')}
    form = PdiObjetivoForm(request.POST or None, initial=initial, pdi=pdi)
    return _salvar_item(request, form, pdi, 'Novo objetivo estratégico', 'Objetivo estratégico criado.')


@gestao_required
def objetivo_edit(request, pk):
    obj = get_object_or_404(PdiObjetivoEstrategico, pk=pk)
    pdi = obj.perspectiva.pdi
    return _salvar_item(request, PdiObjetivoForm(request.POST or None, instance=obj, pdi=pdi), pdi,
                        'Editar objetivo estratégico', 'Objetivo atualizado.')


@gestao_required
def indicador_create(request, pdi_pk):
    pdi = get_object_or_404(Pdi, pk=pdi_pk)
    if not PdiObjetivoEstrategico.objects.filter(perspectiva__pdi=pdi).exists():
        messages.error(request, 'Cadastre um objetivo estratégico antes dos indicadores.')
        return redirect('gestao_pdi_detail', pdi.pk)
    form = PdiIndicadorForm(request.POST or None, initial={'objetivo': request.GET.get('objetivo')}, pdi=pdi)
    return _salvar_item(request, form, pdi, 'Novo indicador', 'Indicador criado.')


@gestao_required
def indicador_edit(request, pk):
    obj = get_object_or_404(PdiIndicador, pk=pk)
    pdi = obj.objetivo.perspectiva.pdi
    return _salvar_item(request, PdiIndicadorForm(request.POST or None, instance=obj, pdi=pdi), pdi,
                        'Editar indicador', 'Indicador atualizado.')


@gestao_required
@require_POST
def item_delete(request, tipo, pk):
    modelos = {'perspectiva': (PdiPerspectiva, lambda o: o.pdi, 'Perspectiva'),
               'objetivo': (PdiObjetivoEstrategico, lambda o: o.perspectiva.pdi, 'Objetivo'),
               'indicador': (PdiIndicador, lambda o: o.objetivo.perspectiva.pdi, 'Indicador')}
    if tipo not in modelos:
        return redirect('gestao_pdi_list')
    modelo, pdi_de, rotulo = modelos[tipo]
    obj = get_object_or_404(modelo, pk=pk)
    pdi = pdi_de(obj)
    obj.delete()
    messages.success(request, f'{rotulo} apagado. As despesas que o citavam guardam o nome no vínculo.')
    return redirect('gestao_pdi_detail', pdi.pk)


# ── Importação por planilha ────────────────────────────────────────────────────

_CODIGO = re.compile(r'^\s*([A-Za-z]{1,5}[\w.]*\d[\w.]*)\s*[-–:.]\s+(.+)$')


def _codigo_e_nome(texto):
    m = _CODIGO.match(texto)
    return (m.group(1).rstrip('.'), m.group(2).strip()) if m else ('', texto.strip())


@gestao_required
@require_POST
def pdi_importar(request, pk):
    """Planilha com Perspectiva, Objetivo Estratégico e Indicador; colunas com um ano
    da vigência (ex.: 2025) trazem a meta do indicador naquele exercício."""
    pdi = get_object_or_404(Pdi, pk=pk)
    arquivo = request.FILES.get('arquivo')
    if not arquivo:
        messages.error(request, 'Nenhum arquivo enviado.')
        return redirect('gestao_pdi_detail', pdi.pk)
    try:
        import openpyxl
        ws = openpyxl.load_workbook(arquivo, data_only=True, read_only=True).active
        linhas = ws.iter_rows(values_only=True)
        cab = [str(c).strip().lower() if c is not None else '' for c in next(linhas)]
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f'Não foi possível ler a planilha: {exc}')
        return redirect('gestao_pdi_detail', pdi.pk)

    def col(*chaves):
        return next((i for i, h in enumerate(cab) if any(k in h for k in chaves)), None)

    ci_p, ci_o, ci_i = col('perspectiva'), col('objetivo'), col('indicador')
    ci_meta = col('meta para', 'meta do período', 'meta')
    ci_area, ci_desc = col('área do objetivo', 'area do objetivo'), col('descrição do objetivo', 'descricao do objetivo')
    anos = {i: int(h) for i, h in enumerate(cab) if h.isdigit() and pdi.ano_inicio <= int(h) <= pdi.ano_fim}
    if ci_p is None:
        messages.error(request, 'Coluna "Perspectiva" não encontrada na planilha.')
        return redirect('gestao_pdi_detail', pdi.pk)

    def val(row, i):
        v = row[i] if i is not None and i < len(row) else None
        return '' if v is None or str(v).strip().lower() == 'none' else str(v).strip()

    dados = {'perspectivas': []}
    persp_idx = {}
    for row in linhas:
        p_nome = val(row, ci_p)
        if not p_nome:
            continue
        if p_nome not in persp_idx:
            cod, nome = _codigo_e_nome(p_nome)
            persp_idx[p_nome] = {'codigo': cod, 'nome': nome, 'objetivos': [], '_o': {}}
            dados['perspectivas'].append(persp_idx[p_nome])
        p = persp_idx[p_nome]
        o_txt = val(row, ci_o)
        if not o_txt:
            continue
        if o_txt not in p['_o']:
            cod, nome = _codigo_e_nome(o_txt)
            p['_o'][o_txt] = {'codigo': cod, 'nome': nome, 'indicadores': [],
                              'area': val(row, ci_area), 'descricao': val(row, ci_desc)}
            p['objetivos'].append(p['_o'][o_txt])
        i_txt = val(row, ci_i)
        if i_txt:
            cod, nome = _codigo_e_nome(i_txt)
            p['_o'][o_txt]['indicadores'].append({
                'codigo': cod, 'nome': nome, 'meta': val(row, ci_meta) if ci_meta not in (ci_p, ci_o, ci_i) else '',
                'metas': {str(a): val(row, i) for i, a in anos.items() if val(row, i)}})
    _, cont = pdi_oficial.carregar(dados, pdi=pdi)
    messages.success(request, (
        f'Importação concluída: {cont["perspectivas"]} perspectiva(s), {cont["objetivos"]} objetivo(s), '
        f'{cont["indicadores"]} indicador(es) e {cont["metas"]} meta(s) novos. Itens já cadastrados foram mantidos.'))
    return redirect('gestao_pdi_detail', pdi.pk)


@gestao_required
def pdi_planilha(request, pk):
    """Exporta os itens cadastrados do PDI em Excel. A aba "Itens" tem o formato da
    importação, então a mesma planilha serve de modelo para cadastrar em lote."""
    import openpyxl
    from django.http import HttpResponse
    from django.utils import timezone
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    pdi = get_object_or_404(Pdi, pk=pk)
    anos = pdi.exercicios
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Itens'
    cab = (['Perspectiva', 'Objetivo Estratégico', 'Indicador', 'Meta para o período']
           + [str(a) for a in anos] + ['Área do objetivo', 'Descrição do objetivo'])
    ws.append(cab)
    cabeca = Font(bold=True, color='FFFFFF')
    fundo = PatternFill('solid', fgColor='283E4C')
    for c in ws[1]:
        c.font, c.fill = cabeca, fundo
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    larguras = [28, 50, 55, 40] + [16] * len(anos) + [26, 50]
    for n, larg in enumerate(larguras, start=1):
        ws.column_dimensions[get_column_letter(n)].width = larg
    ws.freeze_panes = 'D2'

    def rot(x):
        return f'{x.codigo} - {x.nome}' if x.codigo else x.nome

    n_ind = 0
    perspectivas = list(pdi.perspectivas.prefetch_related('objetivos__indicadores__metas'))
    for p in perspectivas:
        objetivos = list(p.objetivos.all())
        if not objetivos:
            ws.append([rot(p)])
        for o in objetivos:
            extra = [o.area, o.descricao]
            inds = list(o.indicadores.all())
            if not inds:
                ws.append([rot(p), rot(o), '', ''] + [''] * len(anos) + extra)
            for i in inds:
                n_ind += 1
                metas = {m.ano: m.descricao for m in i.metas.all()}
                ws.append([rot(p), rot(o), rot(i), i.meta] + [metas.get(a, '') for a in anos] + extra)
    vazio = ws.max_row == 1
    if vazio:
        ws.append(['Eficiência Orçamentária',
                   'OE.01 - Assegurar uma gestão orçamentária e financeira eficiente',
                   'OE.01.I1 - Taxa de execução orçamentária (TEO)', 'Atingir uma TEO de 100%.']
                  + ['100%' for _ in anos] + ['Orçamento', ''])
    for linha in ws.iter_rows(min_row=2):
        for c in linha:
            c.alignment = Alignment(vertical='top', wrap_text=True)
    ws.auto_filter.ref = ws.dimensions

    sobre = wb.create_sheet('Sobre')
    n_obj = sum(len(p.objetivos.all()) for p in perspectivas)
    for rotulo, valor in [
        ('PDI', pdi.nome),
        ('Exercícios', f'{pdi.ano_inicio} a {pdi.ano_fim}'),
        ('Documento', pdi.documento or '—'),
        ('Observações', pdi.observacoes or '—'),
        ('Perspectivas', len(perspectivas)),
        ('Objetivos estratégicos', n_obj),
        ('Indicadores', n_ind),
        ('Exportado em', timezone.localtime().strftime('%d/%m/%Y %H:%M')),
        ('Como usar', 'A aba Itens tem o formato da importação: edite ou acrescente linhas e importe-a '
                      'em Gestão › PDI › este PDI › Importar. Itens já cadastrados são mantidos.'
                      + (' A linha da aba Itens é só um exemplo: este PDI ainda não tem itens.' if vazio else '')),
    ]:
        sobre.append([rotulo, valor])
    for c in sobre['A']:
        c.font = Font(bold=True, color='283E4C')
        c.alignment = Alignment(vertical='top')
    for c in sobre['B']:
        c.alignment = Alignment(vertical='top', wrap_text=True)
    sobre.column_dimensions['A'].width = 24
    sobre.column_dimensions['B'].width = 90

    resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="PDI_{pdi.ano_inicio}-{pdi.ano_fim}_itens.xlsx"'
    wb.save(resp)
    return resp
