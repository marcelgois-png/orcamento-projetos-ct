"""Carga do PDI a partir dos documentos oficiais da UFPB (orcamento/dados/pdi_*.json)
e cópia da estrutura de um PDI para outro."""
import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import transaction

from .forms import valor_da_meta
from .models import Pdi, PdiIndicador, PdiMeta, PdiObjetivoEstrategico, PdiPerspectiva

PASTA = Path(__file__).resolve().parent / 'dados'


def documentos_oficiais():
    """PDIs oficiais disponíveis para carga, com a indicação de já estarem cadastrados."""
    saida = []
    for arq in sorted(PASTA.glob('pdi_*.json')):
        dados = json.loads(arq.read_text(encoding='utf-8'))
        existente = Pdi.objects.filter(ano_inicio__lte=dados['ano_fim'],
                                       ano_fim__gte=dados['ano_inicio']).first()
        n_obj = sum(len(p['objetivos']) for p in dados['perspectivas'])
        n_ind = sum(len(o['indicadores']) for p in dados['perspectivas'] for o in p['objetivos'])
        saida.append({'chave': arq.stem, 'nome': dados['nome'], 'ano_inicio': dados['ano_inicio'],
                      'ano_fim': dados['ano_fim'], 'n_perspectivas': len(dados['perspectivas']),
                      'n_objetivos': n_obj, 'n_indicadores': n_ind, 'existente': existente})
    return saida


def ler_documento(chave):
    arq = PASTA / f'{chave}.json'
    if not arq.is_file() or not chave.startswith('pdi_'):
        raise ValidationError('Documento do PDI não encontrado.')
    return json.loads(arq.read_text(encoding='utf-8'))


@transaction.atomic
def carregar(dados, pdi=None):
    """Cria o PDI (ou completa `pdi`) com perspectivas, objetivos, indicadores e metas.
    Itens que já existem com o mesmo código (ou nome) são mantidos. Devolve (pdi, contagem)."""
    if pdi is None:
        pdi = Pdi(nome=dados['nome'], ano_inicio=dados['ano_inicio'], ano_fim=dados['ano_fim'],
                  documento=dados.get('documento', ''), observacoes=dados.get('observacoes', ''))
        pdi.full_clean()
        pdi.save()
    cont = {'perspectivas': 0, 'objetivos': 0, 'indicadores': 0, 'metas': 0}
    for ip, p in enumerate(dados['perspectivas'], 1):
        persp, novo = PdiPerspectiva.objects.get_or_create(
            pdi=pdi, nome=p['nome'],
            defaults={'codigo': p.get('codigo', ''), 'ordem': p.get('ordem') or ip})
        cont['perspectivas'] += novo
        for io, o in enumerate(p['objetivos'], 1):
            filtro = {'codigo': o['codigo']} if o.get('codigo') else {'nome': o['nome']}
            obj = PdiObjetivoEstrategico.objects.filter(perspectiva__pdi=pdi, **filtro).first()
            if obj is None:
                obj = PdiObjetivoEstrategico.objects.create(
                    perspectiva=persp, codigo=o.get('codigo', ''), nome=o['nome'][:300],
                    area=o.get('area', '')[:120], descricao=o.get('descricao', ''),
                    ordem=o.get('ordem') or io)
                cont['objetivos'] += 1
            for i in o.get('indicadores', []):
                filtro = {'codigo': i['codigo']} if i.get('codigo') else {'nome': i['nome'][:300]}
                ind = PdiIndicador.objects.filter(objetivo__perspectiva__pdi=pdi, **filtro).first()
                if ind is None:
                    ind = PdiIndicador.objects.create(
                        objetivo=obj, codigo=i.get('codigo', '')[:20], nome=i['nome'][:300],
                        unidade_medida=i.get('unidade_medida', '')[:50], meta=i.get('meta', ''))
                    cont['indicadores'] += 1
                for ano, texto in (i.get('metas') or {}).items():
                    texto = str(texto).strip()
                    if texto in ('', '-', '–', '—') or not (pdi.ano_inicio <= int(ano) <= pdi.ano_fim):
                        continue
                    _, nova = PdiMeta.objects.get_or_create(
                        indicador=ind, ano=int(ano),
                        defaults={'descricao': texto, 'valor_previsto': valor_da_meta(texto)})
                    cont['metas'] += nova
    return pdi, cont


def estrutura(pdi, com_metas=True):
    """O PDI no mesmo formato dos documentos oficiais (para copiar ou exportar)."""
    persp = []
    for p in pdi.perspectivas.prefetch_related('objetivos__indicadores__metas'):
        persp.append({'codigo': p.codigo, 'nome': p.nome, 'ordem': p.ordem, 'objetivos': [
            {'codigo': o.codigo, 'nome': o.nome, 'area': o.area, 'descricao': o.descricao,
             'ordem': o.ordem, 'indicadores': [
                 {'codigo': i.codigo, 'nome': i.nome, 'unidade_medida': i.unidade_medida,
                  'meta': i.meta,
                  'metas': {str(m.ano): m.descricao for m in i.metas.all()} if com_metas else {}}
                 for i in o.indicadores.all()]}
            for o in p.objetivos.all()]})
    return {'nome': pdi.nome, 'ano_inicio': pdi.ano_inicio, 'ano_fim': pdi.ano_fim,
            'perspectivas': persp}
