"""Importa setores e pessoas do Inventário dos Espaços Físicos do CT (planilha da APLURB).

Abas usadas:
- "BD Setores CT - SIPAC": código SIPAC, sigla, nome, tipo, situação, unidade superior
  e responsável de cada unidade do CT.
- "BD Servidores CT": SIAPE (matrícula), nome, categoria, situação funcional,
  lotação e localização de cada servidor.

Regras (decididas com a Direção em dez/2026):
- cada pessoa responde IRP pelo setor onde está LOCALIZADA (laboratório,
  coordenação, setor administrativo ou o próprio departamento); se a localização
  não for uma unidade do CT, vale a lotação;
- entram todos os servidores, menos aposentados e estagiários;
- conta nova: usuário = SIAPE, senha inicial = SIAPE + primeiro nome
  (ex.: 1630306Marcel), troca obrigatória no primeiro acesso;
- o responsável de cada departamento vira Chefia Setorial do departamento e
  continua respondendo pelo setor onde está localizado;
- contas que já existem não têm senha, perfil nem situação alterados.

Uso:
    python manage.py importar_inventario "caminho/da/planilha.xlsx" --simular
    python manage.py importar_inventario "caminho/da/planilha.xlsx"
"""
from collections import Counter

import openpyxl
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.autenticacao import normalizar, primeiro_nome, senha_inicial
from core.models import PerfilUsuario, Setor

ABA_SETORES = 'BD Setores CT - SIPAC'
ABA_SERVIDORES = 'BD Servidores CT'

# Tipo na planilha → tipo no sistema (o primeiro é o usado em setores novos;
# os demais são aceitos sem troca quando o setor já existe).
TIPOS = {
    'Centro': ['centro'],
    'Direção': ['direcao'],
    'Departamento': ['departamento'],
    'Laboratório': ['laboratorio'],
    'Núcleo': ['laboratorio', 'departamento', 'administrativo'],
    'Coordenação de curso': ['coordenacao_g'],
    'Curso de especialização': ['coordenacao_g', 'coordenacao_pg'],
    'Programa de pós-graduação': ['coordenacao_pg'],
    'Programa': ['coordenacao_pg', 'laboratorio'],
    'Secretaria': ['secretaria', 'administrativo'],
}
SEM_CONTA_SITUACAO = {'Aposentado'}
SEM_CONTA_CATEGORIA = {'Estagiário'}


class Simulacao(Exception):
    pass


def _linhas(wb, aba):
    if aba not in wb.sheetnames:
        raise CommandError(f'A planilha não tem a aba "{aba}".')
    linhas = list(wb[aba].iter_rows(values_only=True))
    cab = [str(c).strip() if c is not None else '' for c in linhas[0]]
    return [dict(zip(cab, r)) for r in linhas[1:] if any(v not in (None, '') for v in r)]


def _txt(v):
    return '' if v is None else str(v).strip()


class Command(BaseCommand):
    help = 'Importa setores e servidores do Inventário dos Espaços Físicos do CT.'

    def add_arguments(self, parser):
        parser.add_argument('planilha')
        parser.add_argument('--simular', action='store_true', help='Mostra o que mudaria, sem gravar.')
        parser.add_argument('--sem-pessoas', action='store_true', help='Importa só os setores.')

    def handle(self, *args, **opts):
        try:
            wb = openpyxl.load_workbook(opts['planilha'], read_only=True, data_only=True)
        except FileNotFoundError:
            raise CommandError(f'Arquivo não encontrado: {opts["planilha"]}')
        setores_xl = _linhas(wb, ABA_SETORES)
        servidores_xl = _linhas(wb, ABA_SERVIDORES)
        self.simular = opts['simular']
        try:
            with transaction.atomic():
                setores = self._setores(setores_xl)
                if not opts['sem_pessoas']:
                    self._pessoas(servidores_xl, setores_xl, setores)
                if self.simular:
                    raise Simulacao()
        except Simulacao:
            self.stdout.write(self.style.WARNING('\nSimulação: nada foi gravado.'))

    # ── Setores ──────────────────────────────────────────────────────────────
    def _setores(self, linhas):
        do_ct = [r for r in linhas if _txt(r.get('Código SIPAC')) and _txt(r.get('Unidade do CT?')) == 'Sim']
        existentes = {s.codigo: s for s in Setor.objects.all()}
        criados, alterados, tipos_trocados = [], [], []
        por_codigo = {}
        for r in do_ct:
            codigo = _txt(r['Código SIPAC'])
            tipo_xl = _txt(r.get('Tipo'))
            aceitos = TIPOS.get(tipo_xl, ['administrativo'])
            dados = {
                'nome': _txt(r.get('Unidade'))[:255],
                'sigla': _txt(r.get('Sigla'))[:30],
                'ativo': _txt(r.get('Situação da unidade')) == 'Ativa',
            }
            s = existentes.get(codigo)
            if s is None:
                s = Setor(codigo=codigo, tipo=aceitos[0], **dados)
                criados.append(s)
            else:
                mudou = [k for k, v in dados.items() if getattr(s, k) != v]
                for k in mudou:
                    setattr(s, k, dados[k])
                if s.tipo not in aceitos and s.codigo != '11.01.17.01':
                    tipos_trocados.append(f'{codigo} {dados["sigla"]}: {s.get_tipo_display()} → '
                                          f'{dict(Setor._meta.get_field("tipo").choices)[aceitos[0]]}')
                    s.tipo = aceitos[0]
                    mudou.append('tipo')
                if mudou:
                    alterados.append(s)
            s.save()
            por_codigo[codigo] = (s, _txt(r.get('Código da unidade superior')))

        # Secretaria sob departamento é "Secretaria de Depto"; as demais, setor administrativo
        todos = {**existentes, **{c: v[0] for c, v in por_codigo.items()}}
        pais_trocados = 0
        for codigo, (s, cod_pai) in por_codigo.items():
            pai = todos.get(cod_pai)
            if pai is not None and pai.pk != s.pk and s.pai_id != pai.pk:
                s.pai = pai
                pais_trocados += 1
                s.save(update_fields=['pai'])
        for codigo, (s, _) in por_codigo.items():
            if s.tipo in ('secretaria', 'administrativo') and _txt(
                    next(r for r in do_ct if _txt(r['Código SIPAC']) == codigo).get('Tipo')) == 'Secretaria':
                certo = 'secretaria' if (s.pai and s.pai.tipo == 'departamento') else 'administrativo'
                if s.tipo != certo:
                    s.tipo = certo
                    s.save(update_fields=['tipo'])

        self.stdout.write(self.style.MIGRATE_HEADING('Setores'))
        self.stdout.write(f'  unidades do CT na planilha: {len(do_ct)}')
        self.stdout.write(f'  criados: {len(criados)}' + (f' ({", ".join(s.sigla or s.codigo for s in criados)})' if criados else ''))
        self.stdout.write(f'  com nome, sigla ou situação atualizados: {len(alterados)}')
        self.stdout.write(f'  com setor superior atualizado: {pais_trocados}')
        for t in tipos_trocados:
            self.stdout.write(f'  tipo corrigido: {t}')
        return {c: v[0] for c, v in por_codigo.items()}

    # ── Pessoas ──────────────────────────────────────────────────────────────
    def _pessoas(self, linhas, setores_xl, setores):
        ct_ativos = {c: s for c, s in setores.items() if s.ativo}
        por_matricula = {p.matricula: p for p in PerfilUsuario.objects.select_related('usuario', 'setor')
                         if p.matricula}
        usuarios = {u.username: u for u in User.objects.all()}
        cont = Counter()
        sem_setor, divergentes = [], []
        por_nome = {}

        for r in linhas:
            mat = _txt(r.get('Matrícula'))
            nome = _txt(r.get('Nome'))
            if not mat or not nome:
                continue
            if _txt(r.get('Situação funcional')) in SEM_CONTA_SITUACAO or _txt(r.get('Categoria')) in SEM_CONTA_CATEGORIA:
                cont['fora (aposentado ou estagiário)'] += 1
                continue
            setor = ct_ativos.get(_txt(r.get('Código SIPAC da localização'))) \
                or ct_ativos.get(_txt(r.get('Código SIPAC da lotação')))
            if setor is None:
                sem_setor.append(f'{mat} {nome}')
            perfil = por_matricula.get(mat)
            if perfil is None and mat in usuarios:
                perfil = getattr(usuarios[mat], 'perfil', None)
            if perfil is not None:
                cont['já tinham conta'] += 1
                mudou = []
                if not perfil.matricula:
                    perfil.matricula = mat
                    mudou.append('matricula')
                if not perfil.nome_completo:
                    perfil.nome_completo = nome
                    mudou.append('nome_completo')
                if perfil.setor_id is None and setor is not None:
                    perfil.setor = setor
                    mudou.append('setor')
                elif setor is not None and perfil.setor_id != setor.pk:
                    divergentes.append(f'{nome}: no sistema {perfil.setor}, na planilha {setor}')
                if mudou:
                    perfil.save(update_fields=mudou)
            else:
                partes = nome.split()
                user = User(username=mat, first_name=primeiro_nome(nome)[:150],
                            last_name=' '.join(partes[1:])[:150], email='', is_active=True)
                if self.simular:
                    user.set_unusable_password()  # o hash é lento; na simulação não precisa
                else:
                    user.set_password(senha_inicial(mat, nome))
                user.save()
                perfil = PerfilUsuario.objects.create(
                    usuario=user, nome_completo=nome[:255], matricula=mat[:20], setor=setor,
                    perfil_tipo='respondente', trocar_senha=True)
                cont['contas criadas'] += 1
            por_nome[normalizar(nome)] = perfil

        # Chefias de departamento (coluna Responsável da aba de setores)
        chefias = []
        for r in setores_xl:
            if _txt(r.get('Tipo')) != 'Departamento' or _txt(r.get('Situação da unidade')) != 'Ativa':
                continue
            depto = setores.get(_txt(r.get('Código SIPAC')))
            perfil = por_nome.get(normalizar(r.get('Responsável')))
            if depto is None or perfil is None:
                continue
            if perfil.perfil_tipo != 'respondente':
                continue  # não rebaixa nem troca perfis já definidos pela gestão
            localizacao = perfil.setor
            perfil.perfil_tipo = 'aprovador_setor'
            perfil.setor = depto
            perfil.save(update_fields=['perfil_tipo', 'setor'])
            if localizacao and localizacao.pk != depto.pk:
                perfil.setores_adicionais.add(localizacao)
            chefias.append(f'{depto.sigla or depto.nome}: {perfil.nome_completo}')

        self.stdout.write(self.style.MIGRATE_HEADING('Pessoas'))
        for k, v in cont.items():
            self.stdout.write(f'  {k}: {v}')
        self.stdout.write(f'  chefias de departamento definidas: {len(chefias)}')
        for c in chefias:
            self.stdout.write(f'    {c}')
        if sem_setor:
            self.stdout.write(self.style.WARNING(f'  sem setor do CT ({len(sem_setor)}): ' + '; '.join(sem_setor[:10])))
        if divergentes:
            self.stdout.write(self.style.WARNING(
                f'  contas existentes com setor diferente da planilha ({len(divergentes)}, não alteradas):'))
            for d in divergentes[:20]:
                self.stdout.write(f'    {d}')
