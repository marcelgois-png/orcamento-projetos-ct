"""Deixa uma única Direção de Centro no cadastro de setores.

A Direção correta é o código SIPAC 11.01.17.01 (sigla CT-DC). O comando:
  - garante que esse setor exista, com tipo "Direção de Centro" e pai no CT;
  - move usuários, subsetores, respostas, homologações, recursos e despesas de
    qualquer outro setor do tipo Direção (ou com o código antigo 11.01.17.07)
    para ele;
  - desativa os cadastros duplicados.

Pode ser executado várias vezes: na segunda vez não muda nada.

    python manage.py corrigir_direcao --simular   # mostra o que faria
    python manage.py corrigir_direcao
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from core.models import Setor
from core.setores_util import resumo_vinculos, transferir_vinculos

CODIGO_CT = '11.00.55'
CODIGO_DIRECAO = '11.01.17.01'
CODIGO_DIRECAO_ANTIGO = '11.01.17.07'
NOME_DIRECAO = 'CT - DIREÇÃO DE CENTRO'


class Simulacao(Exception):
    pass


class Command(BaseCommand):
    help = 'Unifica a Direção de Centro no código 11.01.17.01 e desativa os cadastros duplicados.'

    def add_arguments(self, parser):
        parser.add_argument('--simular', action='store_true',
                            help='Mostra o que seria feito, sem gravar nada.')

    def handle(self, *args, **opts):
        try:
            with transaction.atomic():
                self._corrigir()
                if opts['simular']:
                    raise Simulacao
        except Simulacao:
            self.stdout.write(self.style.WARNING('Simulação: nada foi gravado.'))

    def _corrigir(self):
        ct = Setor.objects.filter(codigo=CODIGO_CT).first()
        direcao, criada = Setor.objects.get_or_create(
            codigo=CODIGO_DIRECAO,
            defaults={'nome': NOME_DIRECAO, 'sigla': 'CT-DC', 'tipo': 'direcao', 'pai': ct, 'ativo': True},
        )
        alteracoes = []
        if criada:
            alteracoes.append('criada')
        for campo, valor in (('tipo', 'direcao'), ('nome', NOME_DIRECAO), ('sigla', 'CT-DC'), ('ativo', True)):
            if getattr(direcao, campo) != valor:
                alteracoes.append(f'{campo}: {getattr(direcao, campo)!r} → {valor!r}')
                setattr(direcao, campo, valor)
        if ct and direcao.pai_id != ct.pk:
            alteracoes.append('pai → CT')
            direcao.pai = ct
        direcao.save()
        self.stdout.write(f'Direção {CODIGO_DIRECAO} (id {direcao.pk}): '
                          f'{"; ".join(alteracoes) if alteracoes else "já estava correta"}.')

        duplicadas = (Setor.objects
                      .filter(Q(tipo='direcao') | Q(codigo=CODIGO_DIRECAO_ANTIGO))
                      .exclude(pk=direcao.pk))
        corrigidos = 0
        for antigo in duplicadas:
            ja_desativado = not antigo.ativo and antigo.tipo != 'direcao'
            contagem = transferir_vinculos(antigo, direcao)
            movidos = sum(c['movidos'] for c in contagem.values())
            if ja_desativado and not movidos:
                continue
            corrigidos += 1
            descricao = f'{antigo.nome} ({antigo.codigo}, id {antigo.pk})'
            antigo.ativo = False
            antigo.tipo = 'administrativo' if antigo.tipo == 'direcao' else antigo.tipo
            antigo.nome = f'Cadastro incorreto substituído por {CODIGO_DIRECAO}'
            antigo.sigla = ''
            antigo.save(update_fields=['ativo', 'tipo', 'nome', 'sigla'])
            self.stdout.write(self.style.SUCCESS(
                f'Desativado {descricao}. Movidos para a Direção: {resumo_vinculos(contagem)}.'))
        if not corrigidos:
            self.stdout.write(self.style.SUCCESS('Nenhum cadastro duplicado de Direção.'))
