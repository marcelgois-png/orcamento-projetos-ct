"""Importação de recursos e despesas por planilha, com conferência antes de gravar.

Aceita três formatos, reconhecidos pelos cabeçalhos:
- planilha modelo de recursos (uma linha por recurso);
- planilha modelo de despesas (uma linha por despesa);
- planilha de controle da execução, em que a mesma tabela traz linhas de orçamento
  (coluna ORÇAMENTO) e de despesa (coluna COMPROMETIDO).

O envio só analisa o arquivo e mostra a conferência; nada é gravado até a confirmação.
"""
import os
import re
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal

from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import redirect, render

from core.models import Setor
from core.views import gestor_financeiro_required

from .models import (
    CorrespondenciaImportacao, Despesa, OrigemRecurso, Pdi, RecursoOrcamentario, Rubrica,
    SituacaoDespesa, Transferencia,
)
from .views import (
    LINHA_PLANILHA, _orc_norm, _orc_parse_decimal, _orc_rows_from_csv, _registro_parse_date,
    _setor_catalog_label,
)

ZERO = Decimal('0')
CENTAVO = Decimal('0.01')

COLUNAS = {
    'data': ['DATA'],
    'ano': ['ANO', 'ANO FISCAL', 'ANO DO ORCAMENTO', 'EXERCICIO'],
    'discriminacao': ['DISCRIMINACAO', 'DISCRIMINACAO DO ITEM'],
    'setor': ['SETOR DE DESTINACAO', 'SETOR', 'SETOR (SIGLA)'],
    'origem': ['ORIGEM DO RECURSO', 'ORIGEM'],
    'natureza': ['NATUREZA DO RECURSO', 'NATUREZA'],
    'rubrica': ['RUBRICA'],
    'orcamento': ['ORCAMENTO', 'VALOR ORCAMENTARIO'],
    'comprometido': ['COMPROMETIDO', 'VALOR COMPROMETIDO'],
    'qtde': ['QTDE', 'QUANTIDADE'],
    'valor_unitario': ['VALOR UNITARIO'],
    'nota_empenho': ['NOTA DE EMPENHO', 'NOTA EMPENHO', 'NE'],
    'situacao': ['SITUACAO'],
    'requisicao': ['REQUISICAO'],
    'pregao_ref': ['PREGAO'],
    'observacao': ['OBSERVACAO', 'OBSERVACOES', 'OBS'],
    'categoria_material': ['CATEGORIA DO MATERIAL'],
    'objetivo': ['OBJETIVOS ESTRATEGICOS', 'OBJETIVO ESTRATEGICO', 'OBJETIVO PDI'],
}

# Destinos que aparecem na planilha de controle mas não são setores do CT no SIPAC.
DESTINACOES_EXTERNAS = {'BAJA', 'FORMULA', 'MOTOSTUDENT', 'AEROJAMPA', 'SINFRA', 'SULT', 'PROEX', 'SOF'}
# O Laboratório Piloto de Química é lançado no departamento, como na importação de 2026.
SETORES_PADRAO = {'LAPQ': 'DEQ', 'LPQI-DEQ': 'DEQ'}

SETOR_NOVO, SETOR_PULAR = 'novo', 'pular'
MARCA_SITUACAO = 'Situação na planilha:'
MARCA_SEM_DATA = 'Data não informada na planilha.'
# Linha de exemplo da planilha modelo, que às vezes fica no arquivo enviado.
EXEMPLO_DISCRIMINACAO = 'Aparelho de ar-condicionado split 12000 BTUs'


# ── Leitura do arquivo ────────────────────────────────────────────────────────

def _mapa_colunas(cabecalho):
    presentes = [c for c in cabecalho if c]
    mapa = {campo: next((n for n in nomes if n in presentes), None) for campo, nomes in COLUNAS.items()}
    if not mapa['nota_empenho']:
        mapa['nota_empenho'] = next((c for c in presentes if re.match(r'^NE/\d{4}$', c)), None)
    if not mapa['orcamento'] and not mapa['comprometido'] and 'VALOR' in presentes:
        mapa['orcamento'] = 'VALOR'
    return mapa


def _reconhecida(mapa):
    return bool(mapa['rubrica'] and mapa['setor'] and (mapa['orcamento'] or mapa['comprometido']))


def ler_planilha(caminho, aba=''):
    """Devolve (linhas, mapa de colunas, abas reconhecidas, aba lida)."""
    if caminho.lower().endswith('.csv'):
        with open(caminho, 'rb') as f:
            linhas = _orc_rows_from_csv(f)
        mapa = _mapa_colunas(list(linhas[0]) if linhas else [])
        return (linhas if _reconhecida(mapa) else []), mapa, [], ''

    import openpyxl
    wb = openpyxl.load_workbook(caminho, data_only=True, read_only=True)
    try:
        candidatas = []
        for ws in wb.worksheets:
            if ws.sheet_state != 'visible':
                continue  # abas ocultas costumam ser cópias antigas da mesma tabela
            primeira = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
            cab = [_orc_norm(c) for c in primeira]
            if _reconhecida(_mapa_colunas(cab)):
                candidatas.append((ws, cab))
        if not candidatas:
            return [], _mapa_colunas([]), [], ''
        escolhida = next((c for c in candidatas if c[0].title == aba), None)
        if escolhida is None:
            escolhida = max(candidatas, key=lambda c: c[0].max_row or 0)
        ws, cab = escolhida
        linhas = []
        for numero, valores in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            if any(v is not None and str(v).strip() for v in valores):
                linhas.append({**dict(zip(cab, valores)), LINHA_PLANILHA: numero})
        return linhas, _mapa_colunas(cab), [c[0].title for c in candidatas], ws.title
    finally:
        wb.close()


# ── Interpretação dos textos ──────────────────────────────────────────────────

def _texto(valor):
    if valor is None:
        return ''
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    return str(valor).strip()


def _texto_requisicao(valor):
    """O Excel transforma a requisição "12/2025" em data (01/12/2025); desfaz a troca."""
    if isinstance(valor, (datetime, date)):
        return f'{valor.month}/{valor.year}' if valor.day == 1 else f'{valor:%d/%m/%Y}'
    return _texto(valor)


def _unico(candidatos):
    candidatos = list(candidatos)
    return candidatos[0] if len(candidatos) == 1 else None


class Cadastros:
    """Cadastros do sistema, lidos uma vez por análise."""

    def __init__(self):
        self.setores = list(Setor.objects.filter(ativo=True).order_by('sigla', 'codigo'))
        self.setor_por_pk = {s.pk: s for s in self.setores}
        self.rubricas = [(str(r), r.codigo, r.natureza.nome if r.natureza else '')
                         for r in Rubrica.objects.filter(ativo=True).select_related('natureza')]
        self.natureza_da_rubrica = {label: nat for label, _, nat in self.rubricas}
        self.origens = [o.nome for o in OrigemRecurso.objects.filter(ativo=True)]
        self.situacoes = list(SituacaoDespesa.objects.filter(ativo=True)) or [
            SituacaoDespesa(chave='empenhada', nome='Empenhada')]
        self.chaves_situacao = {s.chave for s in self.situacoes}
        self.nome_situacao = {s.chave: s.nome for s in self.situacoes}
        self.salvas = {(c.tipo, c.texto): c for c in CorrespondenciaImportacao.objects.select_related('setor')}
        self._pdis = {}

    def setor(self, texto):
        """PK do setor (str), 'novo' para destinos externos conhecidos, ou '' se não reconhecer."""
        norm = _orc_norm(texto)
        salva = self.salvas.get(('setor', norm))
        if salva and salva.setor_id in self.setor_por_pk:
            return str(salva.setor_id)
        achado = self._achar_setor(texto, norm)
        if achado is None and norm in SETORES_PADRAO:
            achado = self._achar_setor(SETORES_PADRAO[norm], SETORES_PADRAO[norm])
        if achado:
            return str(achado.pk)
        return SETOR_NOVO if norm in DESTINACOES_EXTERNAS else ''

    def _achar_setor(self, texto, norm):
        if norm in SETORES_PADRAO:
            return None
        codigo = _orc_norm(texto.rsplit('(', 1)[1].rstrip(')')) if texto.endswith(')') and '(' in texto else ''
        for s in self.setores:
            if s.codigo and _orc_norm(s.codigo) in (codigo, norm):
                return s
        for s in self.setores:
            if s.sigla and _orc_norm(s.sigla) == norm:
                return s
        for s in self.setores:
            if norm in (_orc_norm(s.nome), _orc_norm(_setor_catalog_label(s))):
                return s
        # Siglas hierárquicas: "DEQ" encontra "DC-DEQ" (mas não "DC-DEQ-LBA").
        achado = _unico(s for s in self.setores if s.sigla and _orc_norm(s.sigla).endswith('-' + norm))
        if achado:
            return achado
        for sep in (' — ', ' - '):
            if sep in texto:
                sigla = _orc_norm(texto.split(sep, 1)[0])
                achado = _unico(s for s in self.setores if s.sigla and _orc_norm(s.sigla) == sigla)
                if achado:
                    return achado
        return None

    def rubrica(self, texto):
        norm = _orc_norm(texto)
        if not norm:
            return ''
        norm = re.sub(r'\bPF\b', 'PESSOA FISICA', norm)
        norm = re.sub(r'\bPJ\b', 'PESSOA JURIDICA', norm)
        labels = [(l, re.sub(r'\bPJ\b', 'PESSOA JURIDICA', _orc_norm(l)), c) for l, c, _ in self.rubricas]
        for label, ln, _ in labels:
            if norm == ln:
                return label
        if any(ch.isalpha() for ch in norm):
            parcial = _unico(l for l, ln, _ in labels if norm in ln or ln in norm)
            if parcial:
                return parcial
        codigo = norm.split(' ')[0]
        return _unico(l for l, _, c in labels if c == codigo) or ''

    def origem(self, texto):
        norm = _orc_norm(texto)
        if not norm:
            return ''
        for nome in self.origens:
            if _orc_norm(nome) == norm:
                return nome
        return _unico(n for n in self.origens if norm in _orc_norm(n) or _orc_norm(n) in norm) or ''

    def situacao(self, texto):
        """Chave da situação, ou '' se não reconhecer. Vazio assume Empenhada."""
        norm = _orc_norm(texto)
        if not norm:
            return 'empenhada'
        salva = self.salvas.get(('situacao', norm))
        if salva and salva.situacao in self.chaves_situacao:
            return salva.situacao
        for s in self.situacoes:
            if norm in (_orc_norm(s.nome), _orc_norm(s.chave)):
                return s.chave
        if norm.startswith(('ESTORNAD', 'EMPENHO ANULADO', 'CANCELAD')):
            chave = 'cancelada'
        elif norm.startswith(('EMPENHAD', 'CADASTRAD', 'PLANEJAD')):
            chave = 'empenhada'
        elif norm.startswith(('ALMOXARIFADO', 'ENTREGUE')) or norm.endswith('EXECUTADO'):
            chave = 'liquidada'
        else:
            return ''
        return chave if chave in self.chaves_situacao else ''

    def objetivo(self, ano, texto):
        """Objetivo do PDI do exercício, pelo nome: a numeração (OE.xx) muda entre as listas."""
        if ano not in self._pdis:
            pdi = Pdi.do_exercicio(ano)
            self._pdis[ano] = {
                _chave_objetivo(o.nome): (p, o)
                for p in (pdi.perspectivas.prefetch_related('objetivos') if pdi else [])
                for o in p.objetivos.all()
            }
        return self._pdis[ano].get(_chave_objetivo(texto))


def _chave_objetivo(texto):
    norm = re.sub(r'^[A-Z.]+\d+\s*[-–—]?\s*', '', _orc_norm(texto))
    return ' '.join(p for p in re.findall(r'[A-Z0-9]+', norm) if p not in ('A', 'O', 'E', 'AS', 'OS', 'DE', 'DO', 'DA'))


# ── Análise ───────────────────────────────────────────────────────────────────

def _ano_da_linha(bruto, data):
    texto = _texto(bruto)
    if not texto:
        return data.year if data else None
    return int(texto) if re.fullmatch(r'(19|20)\d{2}', texto) else None


def _observacao(base, texto_situacao, nome_situacao, sem_data):
    """Observação da planilha mais o que se perderia na conversão (situação original e falta de data)."""
    partes = [base] if base else []
    norm = _orc_norm(texto_situacao)
    if norm and _orc_norm(nome_situacao)[:7] != norm[:7]:
        partes.append(f'{MARCA_SITUACAO} {texto_situacao}.')
    if sem_data:
        partes.append(MARCA_SEM_DATA)
    return '\n'.join(partes)


def _mesclar_observacao(atual, nova):
    """Preserva o que foi escrito no sistema e renova só as anotações da importação."""
    marcas = (MARCA_SITUACAO, MARCA_SEM_DATA)
    texto = '\n'.join(l for l in atual.splitlines() if not l.startswith(marcas)).strip()
    base = '\n'.join(l for l in nova.splitlines() if not l.startswith(marcas)).strip()
    notas = [l for l in nova.splitlines() if l.startswith(marcas)]
    return '\n'.join(p for p in [texto or base, *notas] if p)


def analisar(linhas, mapa, escolhas=None, anos=None):
    """Interpreta a planilha e compara com o banco, sem gravar nada.

    escolhas: {'setor': {texto: valor}, 'situacao': {texto: chave}} definidas na conferência.
    anos: exercícios a importar (None = todos)."""
    cad = Cadastros()
    escolhas = escolhas or {}
    esc_setor, esc_situacao = escolhas.get('setor', {}), escolhas.get('situacao', {})
    tem_orc, tem_comp = bool(mapa['orcamento']), bool(mapa['comprometido'])
    max_len = {c: Despesa._meta.get_field(c).max_length
               for c in ('nota_empenho', 'requisicao', 'pregao_ref', 'categoria_material')}

    erros, avisos, puladas = [], [], []
    setores, situacoes = {}, {}
    todos_anos = set()
    somas = {}                      # chave do recurso → {'valor', 'linhas', 'obs'}
    despesas = []
    objetivos_perdidos = Counter()
    cache = {'rubrica': {}, 'origem': {}}

    def cel(row, campo):
        return row.get(mapa[campo]) if mapa[campo] else None

    def resolver(tipo, texto):
        if texto not in cache[tipo]:
            cache[tipo][texto] = getattr(cad, tipo)(texto)
        return cache[tipo][texto]

    for row in linhas:
        n = row[LINHA_PLANILHA]
        bruto_orc, bruto_comp = cel(row, 'orcamento'), cel(row, 'comprometido')
        tem_valor_orc, tem_valor_comp = bool(_texto(bruto_orc)), bool(_texto(bruto_comp))
        discriminacao = _texto(cel(row, 'discriminacao'))

        if discriminacao == EXEMPLO_DISCRIMINACAO and re.fullmatch(r'\d{4}NE000980', _texto(cel(row, 'nota_empenho'))):
            puladas.append((n, 'linha de exemplo da planilha modelo'))
            continue

        data_bruta = cel(row, 'data')
        data = _registro_parse_date(data_bruta)
        ano = _ano_da_linha(cel(row, 'ano'), data)
        if ano is None:
            motivo = 'ANO inválido' if _texto(cel(row, 'ano')) else (
                'ANO FISCAL não informado' if not tem_comp else 'DATA inválida ou ausente')
            erros.append((n, f'{motivo}.'))
            continue
        todos_anos.add(ano)
        if anos is not None and ano not in anos:
            continue

        if not tem_valor_orc and not tem_valor_comp:
            if tem_orc and tem_comp:
                puladas.append((n, 'sem orçamento e sem valor comprometido'))
            else:
                erros.append((n, 'VALOR ORÇAMENTÁRIO inválido.' if tem_orc else 'COMPROMETIDO inválido.'))
            continue

        problemas = []
        texto_setor = _texto(cel(row, 'setor'))
        setor = None
        if not texto_setor:
            problemas.append('SETOR não informado')
        else:
            info = setores.setdefault(texto_setor, {'texto': texto_setor, 'n': 0, 'valor': ''})
            if not info['n']:
                info['valor'] = esc_setor[texto_setor] if texto_setor in esc_setor else cad.setor(texto_setor)
            info['n'] += 1
            setor = info['valor']
            if setor == SETOR_PULAR:
                puladas.append((n, f'setor “{texto_setor}” marcado para não importar'))
                continue
            if setor == SETOR_NOVO:
                setor = f'{SETOR_NOVO}:{_orc_norm(texto_setor)}'
            elif not (setor.isdigit() and int(setor) in cad.setor_por_pk):
                problemas.append(f'SETOR não reconhecido (“{texto_setor}”)')

        texto_rubrica = _texto(cel(row, 'rubrica'))
        rubrica = resolver('rubrica', texto_rubrica)
        natureza = cad.natureza_da_rubrica.get(rubrica, '')
        if not rubrica:
            problemas.append(f'RUBRICA inválida ou não cadastrada (“{texto_rubrica}”)')
        else:
            texto_natureza = _texto(cel(row, 'natureza'))
            if texto_natureza and natureza and _orc_norm(texto_natureza) != _orc_norm(natureza):
                problemas.append(f'RUBRICA “{rubrica}” é de {natureza}, não de {texto_natureza}')

        texto_origem = _texto(cel(row, 'origem'))
        origem = resolver('origem', texto_origem)
        if not origem and (texto_origem or tem_valor_orc):
            problemas.append(f'ORIGEM DO RECURSO inválida ou não cadastrada (“{texto_origem}”)')

        orcado = _orc_parse_decimal(bruto_orc) if tem_valor_orc else None
        if tem_valor_orc and orcado is None:
            problemas.append(f'ORÇAMENTO inválido (“{_texto(bruto_orc)}”)')
        comprometido = _orc_parse_decimal(bruto_comp) if tem_valor_comp else None
        if tem_valor_comp and (comprometido is None or comprometido < 0):
            problemas.append(f'COMPROMETIDO inválido (“{_texto(bruto_comp)}”)')

        despesa = None
        if tem_valor_comp:
            if _texto(data_bruta) and not data:
                problemas.append(f'DATA inválida (“{_texto(data_bruta)}”)')
            if not discriminacao:
                problemas.append('DISCRIMINAÇÃO obrigatória')
            texto_situacao = _texto(cel(row, 'situacao'))
            info = situacoes.setdefault(texto_situacao, {'texto': texto_situacao, 'n': 0, 'valor': ''})
            if not info['n']:
                info['valor'] = (esc_situacao[texto_situacao] if texto_situacao in esc_situacao
                                 else cad.situacao(texto_situacao))
            info['n'] += 1
            situacao = info['valor']
            if situacao not in cad.chaves_situacao:
                problemas.append(f'SITUAÇÃO não reconhecida (“{texto_situacao}”)')
            textos = {
                'nota_empenho': _texto(cel(row, 'nota_empenho')),
                'requisicao': _texto_requisicao(cel(row, 'requisicao')),
                'pregao_ref': _texto(cel(row, 'pregao_ref')).rstrip(' -'),
                'categoria_material': _texto(cel(row, 'categoria_material')),
            }
            for campo, valor in textos.items():
                if len(valor) > max_len[campo]:
                    problemas.append(f'{campo.replace("_", " ").upper()} passa de {max_len[campo]} caracteres')
            qtde = _orc_parse_decimal(cel(row, 'qtde')) or Decimal('1')
            if qtde <= 0:
                qtde = Decimal('1')
            qtde = qtde.quantize(Decimal('0.001'))
            if not problemas:
                comprometido = comprometido.quantize(CENTAVO)
                unitario = _orc_parse_decimal(cel(row, 'valor_unitario'))
                if unitario is None or unitario < 0:
                    unitario = comprometido / qtde
                texto_objetivo = _texto(cel(row, 'objetivo'))
                objetivo = cad.objetivo(ano, texto_objetivo) if texto_objetivo else None
                if texto_objetivo and not objetivo:
                    objetivos_perdidos[texto_objetivo] += 1
                despesa = {
                    'linha': n, 'ano': ano, 'data': data or date(ano, 12, 31), 'sem_data': data is None,
                    'discriminacao': discriminacao, 'quantidade': qtde, 'valor_unitario': unitario.quantize(CENTAVO),
                    'valor_comprometido': comprometido, 'situacao': situacao, 'tem_situacao': bool(texto_situacao),
                    'objetivo': objetivo, **textos,
                    'observacao': _observacao(_texto(cel(row, 'observacao')), texto_situacao,
                                              cad.nome_situacao.get(situacao, ''), data is None),
                    'setor': setor, 'origem': origem, 'natureza': natureza, 'rubrica': rubrica,
                }

        if problemas:
            erros.append((n, '; '.join(problemas) + '.'))
            continue
        if orcado is not None:
            chave = (ano, setor, origem, natureza, rubrica)
            soma = somas.setdefault(chave, {'valor': ZERO, 'linhas': [], 'obs': []})
            soma['valor'] += orcado
            soma['linhas'].append(n)
            obs = _texto(cel(row, 'observacao')) if not despesa else ''
            if obs and obs not in soma['obs']:
                soma['obs'].append(obs)
        if despesa:
            despesas.append(despesa)

    plano = {
        'cad': cad, 'erros': erros, 'avisos': avisos, 'puladas': puladas,
        'setores': sorted(setores.values(), key=lambda s: (s['valor'] not in ('', SETOR_NOVO), s['valor'], s['texto'])),
        'situacoes': sorted(situacoes.values(), key=lambda s: (bool(s['valor']), -s['n'])),
        'anos': sorted(todos_anos), 'tem_orcamento': tem_orc, 'tem_despesas': tem_comp, 'linhas': len(linhas),
    }
    _comparar_com_o_banco(plano, somas, despesas)
    if objetivos_perdidos:
        avisos.append(f'{sum(objetivos_perdidos.values())} despesa(s) ficarão sem vínculo com o PDI, porque o objetivo '
                      f'não existe no PDI do exercício: ' + '; '.join(sorted(objetivos_perdidos)[:5]) + '.')
    sem_data = sum(1 for d in plano['despesas'] if d['sem_data'])
    if sem_data:
        avisos.append(f'{sem_data} despesa(s) não têm data na planilha. Elas entram com 31/12 do exercício '
                      f'e uma nota na observação.')
    erros.sort(key=lambda e: e[0])
    return plano


def _comparar_com_o_banco(plano, somas, despesas):
    erros, avisos = plano['erros'], plano['avisos']
    anos = {k[0] for k in somas} | {d['ano'] for d in despesas}
    existentes = {
        (r.ano_fiscal, str(r.setor_id), r.origem_recurso, r.natureza, r.rubrica): r
        for r in RecursoOrcamentario.objects.filter(ano_fiscal__in=anos).select_related('setor')
    }

    # 1. Liga cada despesa a um recurso da planilha ou do sistema.
    por_combinacao = defaultdict(set)
    for ano, setor, origem, natureza, rubrica in set(somas) | set(existentes):
        por_combinacao[(ano, setor, natureza, rubrica)].add(origem)
    aceitas = []
    for d in despesas:
        combinacao = (d['ano'], d['setor'], d['natureza'], d['rubrica'])
        origens = por_combinacao.get(combinacao, set())
        origem = d['origem']
        if not origem:
            if len(origens) != 1:
                erros.append((d['linha'], 'há mais de uma origem para este ano, setor e rubrica; informe a ORIGEM DO RECURSO.'
                              if origens else 'nenhum recurso cadastrado para este ano, setor e rubrica.'))
                continue
            origem = next(iter(origens))
        d['chave'] = (d['ano'], d['setor'], origem, d['natureza'], d['rubrica'])
        if d['chave'] not in somas and d['chave'] not in existentes:
            if not plano['tem_orcamento']:
                erros.append((d['linha'], f'nenhum recurso cadastrado para {d["ano"]} / {_rotulo_setor(plano, d["setor"])} / '
                              f'{origem} / {d["rubrica"]}. Importe antes o orçamento.'))
                continue
            somas[d['chave']] = {'valor': ZERO, 'linhas': [], 'obs': []}
        aceitas.append(d)

    # 2. Recursos: o valor final é a soma das linhas de orçamento da mesma combinação.
    com_despesa = {d['chave'] for d in aceitas}
    recursos, zerados, invalidos = [], 0, set()
    for chave, soma in somas.items():
        valor, atual = soma['valor'].quantize(CENTAVO), existentes.get(chave)
        if valor < 0:
            linhas = ', '.join(map(str, soma['linhas'][:10]))
            erros.append((soma['linhas'][0], f'o orçamento de {_rotulo_recurso(plano, chave)} soma um valor negativo '
                          f'({valor}). Linhas: {linhas}.'))
            invalidos.add(chave)
            continue
        if valor == 0 and atual is None and chave not in com_despesa:
            zerados += 1
            continue
        obs = ' | '.join(soma['obs'])
        if len(soma['linhas']) > 1:
            obs = f'Soma de {len(soma["linhas"])} lançamentos da planilha. {obs}'.strip()
        if atual is None:
            acao = 'criar'
        elif atual.valor_orcamentario != valor or (obs and atual.observacoes != obs):
            acao = 'atualizar'
        else:
            acao = 'igual'
        recursos.append({'chave': chave, 'valor': valor, 'obs': obs, 'n': len(soma['linhas']), 'atual': atual, 'acao': acao})
    if invalidos:
        for d in aceitas:
            if d['chave'] in invalidos:
                erros.append((d['linha'], 'o recurso desta despesa tem orçamento negativo na planilha.'))
        aceitas = [d for d in aceitas if d['chave'] not in invalidos]
    if zerados:
        avisos.append(f'{zerados} combinação(ões) de recurso somam zero e não têm despesas: não serão cadastradas.')

    # 3. Despesas: casa cada linha com a que já existe, para reimportar sem duplicar.
    usados = {c for c in com_despesa if c not in invalidos}
    ids = {existentes[c].pk: c for c in usados | {r['chave'] for r in recursos} if c in existentes}
    banco = list(Despesa.objects.filter(recurso_id__in=ids).order_by('pk'))
    _casar(aceitas, banco, ids)
    for d in aceitas:
        d['mudancas'] = _mudancas(d) if d['existente'] else None
        manteve = d['existente'] and not d['tem_situacao']
        d['situacao_final'] = d['existente'].situacao if manteve else d['situacao']

    casados = {d['existente'].pk for d in aceitas if d['existente']}
    sobras = [b for b in banco if b.pk not in casados]
    if sobras and plano['tem_despesas']:
        avisos.append(f'{len(sobras)} despesa(s) desses recursos existem no sistema e não aparecem na planilha. '
                      f'Elas serão mantidas; confira se não foram alteradas ou lançadas em duplicidade.')
    plano['sobras'] = sobras

    repetidas = defaultdict(list)
    for d in aceitas:
        repetidas[(d['chave'], d['data'], d['discriminacao'], d['quantidade'], d['valor_comprometido'],
                   d['nota_empenho'], d['requisicao'])].append(d['linha'])
    repetidas = [v for v in repetidas.values() if len(v) > 1]
    if repetidas:
        avisos.append(f'{sum(len(v) - 1 for v in repetidas)} linha(s) repetida(s) serão tratadas como despesas distintas. '
                      f'Confira: ' + '; '.join('linhas ' + ', '.join(map(str, v)) for v in repetidas[:8])
                      + ('; …' if len(repetidas) > 8 else '') + '.')

    # 4. Saldos depois da importação.
    sem_impacto = set(SituacaoDespesa.chaves_sem_impacto())
    gasto, comprometido_ano, cancelado_ano = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for d in aceitas:
        if d['situacao_final'] in sem_impacto:
            cancelado_ano[d['ano']] += d['valor_comprometido']
        else:
            gasto[d['chave']] += d['valor_comprometido']
            comprometido_ano[d['ano']] += d['valor_comprometido']
    for b in sobras:
        if b.situacao not in sem_impacto:
            gasto[ids[b.recurso_id]] += b.valor_comprometido
    transf = defaultdict(lambda: ZERO)
    for campo, sinal in (('destino', 1), ('origem', -1)):
        for r in (Transferencia.objects.filter(status='realizada', **{f'{campo}_id__in': ids}).order_by()
                  .values(f'{campo}_id').annotate(t=Sum('valor'))):
            transf[ids[r[f'{campo}_id']]] += sinal * r['t']
    com_transf = [r for r in recursos if transf.get(r['chave'])]
    if com_transf and plano['tem_orcamento']:
        avisos.append(f'{len(com_transf)} recurso(s) da planilha têm transferências registradas no sistema, que continuam '
                      f'valendo. Se a planilha já traz o valor final, cancele essas transferências: '
                      + '; '.join(_rotulo_recurso(plano, r['chave']) for r in com_transf[:5]) + '.')

    valores = {c: r.valor_orcamentario for c, r in existentes.items()}
    valores.update({r['chave']: r['valor'] for r in recursos})
    negativos = []
    for chave in usados:
        saldo = valores.get(chave, ZERO) + transf[chave] - gasto[chave]
        if saldo < -CENTAVO:  # um centavo é só arredondamento das linhas da planilha
            negativos.append({'rotulo': _rotulo_recurso(plano, chave), 'orcado': valores.get(chave, ZERO) + transf[chave],
                              'gasto': gasto[chave], 'saldo': saldo})
    negativos.sort(key=lambda x: x['rotulo'])

    por_ano = []
    for ano in sorted(anos):
        orcado = sum((r['valor'] for r in recursos if r['chave'][0] == ano), ZERO)
        por_ano.append({'ano': ano, 'orcado': orcado, 'comprometido': comprometido_ano[ano], 'cancelado': cancelado_ano[ano],
                        'saldo': orcado - comprometido_ano[ano], 'n': sum(1 for d in aceitas if d['ano'] == ano)})

    acoes = Counter(r['acao'] for r in recursos)
    plano.update({
        'recursos': recursos, 'despesas': aceitas, 'negativos': negativos, 'por_ano': por_ano,
        'n_recursos': {a: acoes[a] for a in ('criar', 'atualizar', 'igual')},
        'n_despesas': {
            'criar': sum(1 for d in aceitas if not d['existente']),
            'atualizar': sum(1 for d in aceitas if d['mudancas']),
            'igual': sum(1 for d in aceitas if d['existente'] and not d['mudancas']),
        },
    })


def _casar(despesas, banco, ids):
    """Atribui a cada linha a despesa já gravada que lhe corresponde, uma a uma.

    Primeiro as idênticas; depois as que só ganharam número de empenho ou requisição;
    depois as que ganharam data; por fim as que mudaram de valor na mesma requisição."""
    livres = {b.pk: b for b in banco}
    for d in despesas:
        d['existente'] = None

    def passada(chave_linha, chave_banco, aceita=lambda d, b: True, so_unicos=False):
        indice = defaultdict(list)
        for b in banco:
            if b.pk in livres:
                indice[chave_banco(b)].append(b)
        pendentes = [d for d in despesas if d['existente'] is None]
        contagem = Counter(chave_linha(d) for d in pendentes) if so_unicos else {}
        for d in pendentes:
            chave = chave_linha(d)
            if so_unicos and (contagem[chave] != 1 or len(indice.get(chave, [])) != 1):
                continue
            for b in indice.get(chave, []):
                if b.pk in livres and aceita(d, b):
                    d['existente'] = b
                    del livres[b.pk]
                    break

    def compativel(d, b):
        return all(not d[c] or not getattr(b, c) or d[c] == getattr(b, c) for c in ('nota_empenho', 'requisicao'))

    def base_l(d):
        return (d['chave'], d['discriminacao'], d['quantidade'], d['valor_comprometido'])

    def base_b(b):
        return (ids[b.recurso_id], b.discriminacao, b.quantidade, b.valor_comprometido)

    passada(lambda d: (*base_l(d), d['data'], d['nota_empenho'], d['requisicao']),
            lambda b: (*base_b(b), b.data_despesa, b.nota_empenho, b.requisicao))
    passada(lambda d: (*base_l(d), d['data']), lambda b: (*base_b(b), b.data_despesa), compativel)
    passada(base_l, base_b, lambda d, b: MARCA_SEM_DATA in b.observacao and compativel(d, b))
    passada(lambda d: (d['chave'], d['data'], d['discriminacao'], d['requisicao']),
            lambda b: (ids[b.recurso_id], b.data_despesa, b.discriminacao, b.requisicao), compativel, so_unicos=True)


def _mudancas(d):
    """Campos a atualizar na despesa que já existe: valor, data e situação seguem a planilha;
    os demais só são preenchidos quando estão em branco no sistema."""
    b, novo = d['existente'], {}
    if b.valor_comprometido != d['valor_comprometido'] or b.quantidade != d['quantidade']:
        novo.update(quantidade=d['quantidade'], valor_unitario=d['valor_unitario'],
                    valor_comprometido=d['valor_comprometido'])
    if b.data_despesa != d['data']:
        novo['data_despesa'] = d['data']
    if d['tem_situacao'] and b.situacao != d['situacao']:
        novo['situacao'] = d['situacao']
    for campo in ('nota_empenho', 'requisicao', 'pregao_ref', 'categoria_material'):
        if d[campo] and not getattr(b, campo):
            novo[campo] = d[campo]
    observacao = _mesclar_observacao(b.observacao, d['observacao'])
    if observacao != b.observacao.strip():
        novo['observacao'] = observacao
    if d['objetivo'] and not (b.objetivo_pdi_id or b.perspectiva_pdi_id or b.pdi_vinculos):
        novo.update(_campos_pdi(d['objetivo']))
    return novo


def _campos_pdi(objetivo):
    if not objetivo:
        return {}
    perspectiva, obj = objetivo
    return {
        'perspectiva_pdi': perspectiva, 'objetivo_pdi': obj,
        'pdi_vinculos': [{'perspectiva_id': perspectiva.pk, 'perspectiva_nome': perspectiva.nome,
                          'objetivo_id': obj.pk, 'objetivo_nome': obj.nome, 'indicador_id': None, 'indicador_nome': ''}],
    }


def _rotulo_setor(plano, setor):
    if setor.startswith(SETOR_NOVO):
        return next((s['texto'] for s in plano['setores']
                     if s['valor'] == SETOR_NOVO and setor == f'{SETOR_NOVO}:{_orc_norm(s["texto"])}'), '—')
    s = plano['cad'].setor_por_pk.get(int(setor))
    return (s.sigla or s.nome) if s else '—'


def _rotulo_recurso(plano, chave):
    ano, setor, origem, _, rubrica = chave
    return f'{ano} · {_rotulo_setor(plano, setor)} · {origem} · {rubrica}'


# ── Gravação ──────────────────────────────────────────────────────────────────

def _setor_externo(texto):
    """Cadastra um projeto ou unidade de fora do CT, usado só como destino de recursos."""
    base = 'EXT-' + (re.sub(r'[^A-Z0-9]+', '-', _orc_norm(texto)).strip('-')[:22] or 'DESTINO')
    setor, criado = Setor.objects.get_or_create(
        codigo=base, defaults={'nome': texto[:255], 'sigla': texto[:30], 'tipo': 'externo'})
    if not criado and not setor.ativo:
        setor.ativo = True
        setor.save(update_fields=['ativo'])
    return setor


@transaction.atomic
def gravar(plano, usuario):
    cad = plano['cad']
    usados = {r['chave'][1] for r in plano['recursos']} | {d['chave'][1] for d in plano['despesas']}
    setor_de, texto_do_novo = {}, {}
    for s in plano['setores']:
        if s['valor'] == SETOR_NOVO:
            texto_do_novo.setdefault(f'{SETOR_NOVO}:{_orc_norm(s["texto"])}', s['texto'])
    for valor in usados:
        setor_de[valor] = _setor_externo(texto_do_novo[valor]) if valor in texto_do_novo else cad.setor_por_pk[int(valor)]

    recursos = {}
    for r in plano['recursos']:
        ano, setor, origem, natureza, rubrica = r['chave']
        obj = r['atual']
        if obj is None:
            obj = RecursoOrcamentario.objects.create(
                ano_fiscal=ano, setor=setor_de[setor], origem_recurso=origem, natureza=natureza, rubrica=rubrica,
                valor_orcamentario=r['valor'], observacoes=r['obs'], criado_por=usuario)
        elif r['acao'] == 'atualizar':
            obj.valor_orcamentario = r['valor']
            obj.observacoes = r['obs'] or obj.observacoes
            obj.save(update_fields=['valor_orcamentario', 'observacoes'])
        recursos[r['chave']] = obj

    novas = []
    for d in plano['despesas']:
        if d['existente']:
            if d['mudancas']:
                for campo, valor in d['mudancas'].items():
                    setattr(d['existente'], campo, valor)
                d['existente'].save(update_fields=[*d['mudancas'], 'atualizada_em'])
            continue
        recurso = recursos.get(d['chave'])
        if recurso is None:  # recurso que só está no sistema
            ano, setor, origem, natureza, rubrica = d['chave']
            recurso = recursos[d['chave']] = RecursoOrcamentario.objects.get(
                ano_fiscal=ano, setor=setor_de[setor], origem_recurso=origem, natureza=natureza, rubrica=rubrica)
        novas.append(Despesa(
            data_despesa=d['data'], recurso=recurso, setor_id=recurso.setor_id, rubrica=recurso.rubrica,
            natureza=recurso.natureza, criada_por=usuario, **_campos_pdi(d['objetivo']),
            **{c: d[c] for c in ('discriminacao', 'quantidade', 'valor_unitario', 'valor_comprometido', 'situacao',
                                 'nota_empenho', 'requisicao', 'pregao_ref', 'categoria_material', 'observacao')}))
    Despesa.objects.bulk_create(novas, batch_size=200)

    # Guarda as escolhas feitas na conferência, para a próxima importação já vir pronta.
    for s in plano['setores']:
        valor = s['valor']
        if valor.isdigit() and cad.setor(s['texto']) != valor:
            CorrespondenciaImportacao.objects.update_or_create(
                tipo='setor', texto=_orc_norm(s['texto'])[:120], defaults={'setor_id': int(valor), 'situacao': ''})
    for s in plano['situacoes']:
        if s['texto'] and s['valor'] in cad.chaves_situacao and cad.situacao(s['texto']) != s['valor']:
            CorrespondenciaImportacao.objects.update_or_create(
                tipo='situacao', texto=_orc_norm(s['texto'])[:120], defaults={'situacao': s['valor'], 'setor': None})


# ── Telas ─────────────────────────────────────────────────────────────────────
# O arquivo enviado fica numa pasta temporária do servidor (fora da pasta pública de mídia)
# até a confirmação. A sessão guarda qual é o arquivo de cada pessoa.

PASTA = os.path.join(tempfile.gettempdir(), 'financeiro_ct_importacoes')
VALIDADE_ARQUIVO = 24 * 3600


def _guardar_arquivo(request, arquivo, origem):
    os.makedirs(PASTA, mode=0o700, exist_ok=True)
    for nome in os.listdir(PASTA):
        caminho = os.path.join(PASTA, nome)
        try:
            if time.time() - os.path.getmtime(caminho) > VALIDADE_ARQUIVO:
                os.remove(caminho)
        except OSError:
            pass
    _descartar_arquivo(request)
    ext = '.xlsx' if arquivo.name.lower().endswith('.xlsx') else '.csv'
    nome = uuid.uuid4().hex + ext
    with open(os.path.join(PASTA, nome), 'wb') as destino:
        for parte in arquivo.chunks():
            destino.write(parte)
    request.session['importacao_orcamento'] = {'arquivo': nome, 'nome': arquivo.name, 'origem': origem}


def _arquivo_guardado(request):
    dados = request.session.get('importacao_orcamento') or {}
    nome = dados.get('arquivo', '')
    if not re.fullmatch(r'[0-9a-f]{32}\.(xlsx|csv)', nome):
        return None, dados
    caminho = os.path.join(PASTA, nome)
    return (caminho if os.path.exists(caminho) else None), dados


def _descartar_arquivo(request):
    caminho, _ = _arquivo_guardado(request)
    if caminho:
        try:
            os.remove(caminho)
        except OSError:
            pass
    request.session.pop('importacao_orcamento', None)


def _receber(request, origem, template):
    if request.method == 'POST':
        arquivo = request.FILES.get('arquivo')
        if not arquivo:
            messages.error(request, 'Nenhum arquivo enviado.')
            return redirect(request.path)
        if not arquivo.name.lower().endswith(('.xlsx', '.csv')):
            messages.error(request, 'Envie uma planilha .xlsx ou .csv.')
            return redirect(request.path)
        _guardar_arquivo(request, arquivo, origem)
        return redirect('orcamento_importar_conferir')
    return render(request, template)


@gestor_financeiro_required
def recurso_importar(request):
    return _receber(request, 'recurso', 'orcamento/recurso_importar.html')


@gestor_financeiro_required
def despesa_importar(request):
    return _receber(request, 'despesa', 'orcamento/despesa_importar.html')


@gestor_financeiro_required
def importar_conferir(request):
    """Mostra o que vai entrar, permite corrigir as correspondências e só grava ao confirmar."""
    caminho, dados = _arquivo_guardado(request)
    voltar = 'recurso_importar' if dados.get('origem') == 'recurso' else 'despesa_importar'
    if not caminho:
        messages.error(request, 'O arquivo enviado não está mais disponível. Envie a planilha de novo.')
        return redirect(voltar)

    acao = request.POST.get('acao', '')
    if acao == 'cancelar':
        _descartar_arquivo(request)
        messages.info(request, 'Importação cancelada. Nada foi gravado.')
        return redirect(voltar)

    try:
        linhas, mapa, abas, aba = ler_planilha(caminho, request.POST.get('aba', ''))
    except Exception as e:
        _descartar_arquivo(request)
        messages.error(request, f'Erro ao ler o arquivo: {e}')
        return redirect(voltar)
    if not linhas:
        _descartar_arquivo(request)
        messages.error(request, 'Não encontrei uma tabela de recursos ou despesas neste arquivo. A primeira linha precisa '
                                'ter os cabeçalhos SETOR, RUBRICA e VALOR ORÇAMENTÁRIO, ORÇAMENTO ou COMPROMETIDO.')
        return redirect(voltar)

    escolhas = anos = None
    if request.method == 'POST':
        escolhas = {
            tipo: dict(zip(request.POST.getlist(f'{tipo}_texto'), request.POST.getlist(f'{tipo}_valor')))
            for tipo in ('setor', 'situacao')
        }
        if 'escolheu_anos' in request.POST:
            anos = {int(a) for a in request.POST.getlist('ano') if a.isdigit()}
    plano = analisar(linhas, mapa, escolhas, anos)

    if acao == 'confirmar':
        if not plano['recursos'] and not plano['despesas']:
            messages.error(request, 'Não há nada para importar com as opções escolhidas.')
        else:
            gravar(plano, request.user)
            _descartar_arquivo(request)
            messages.success(request, _resumo(plano))
            if plano['erros']:
                messages.warning(request, f'{len(plano["erros"])} linha(s) com erro ficaram de fora: '
                                 + ' | '.join(f'linha {n}: {t}' for n, t in plano['erros'][:5]))
            return redirect('despesa_list' if plano['tem_despesas'] else 'recurso_list')

    return render(request, 'orcamento/importar_conferir.html', {
        'plano': plano, 'nome_arquivo': dados.get('nome', ''), 'abas': abas, 'aba': aba, 'voltar': voltar,
        'anos_marcados': plano['anos'] if anos is None else sorted(anos),
        'setores_opts': [(str(s.pk), _setor_catalog_label(s)) for s in plano['cad'].setores],
        'n_setores_pendentes': sum(1 for s in plano['setores'] if not s['valor']),
        'n_situacoes_pendentes': sum(1 for s in plano['situacoes'] if not s['valor']),
        'tem_o_que_gravar': bool(plano['recursos'] or plano['despesas']),
    })


def _resumo(plano):
    partes = []
    r, d = plano['n_recursos'], plano['n_despesas']
    if plano['tem_orcamento']:
        partes.append(f'Recursos: {r["criar"]} criado(s), {r["atualizar"]} atualizado(s), '
                      f'{r["igual"]} já existente(s) sem alteração.')
    if plano['tem_despesas']:
        partes.append(f'Despesas: {d["criar"]} importada(s), {d["atualizar"]} atualizada(s), '
                      f'{d["igual"]} já existente(s) sem alteração.')
    return ' '.join(partes)
