"""Desempenho com muitos registros: as páginas não podem consultar o banco por linha."""
from datetime import date, timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import (IRP, HomologacaoSetor, HomologacaoSetorItem, Item, Resposta,
                         RespostaItem, Setor)
from core.tests import Base, criar_usuario
from orcamento.models import Despesa, RecursoOrcamentario, SituacaoDespesa, Transferencia


def consultas(client, url, **params):
    with CaptureQueriesContext(connection) as ctx:
        r = client.get(url, params)
    return r, len(ctx.captured_queries)


class PainelIrpTests(Base):
    """Painel de IRPs: números certos e consultas que não crescem com as respostas."""

    def setUp(self):
        super().setUp()
        self.admin = criar_usuario('adm', 'admin', self.dc, superuser=True)
        self.outro_depto = Setor.objects.create(codigo='11.01.17.14', nome='DEC', tipo='departamento',
                                                pai=self.ct)

    def _irp(self, n_respostas, encerrada=True):
        agora = timezone.now()
        irp = IRP.objects.create(titulo=f'IRP {n_respostas}', liberada=True, criada_por=self.admin,
                                 prazo=agora - timedelta(days=10) if encerrada else agora + timedelta(days=5),
                                 prazo_homologacao=agora + timedelta(days=10))
        itens = [Item.objects.create(irp=irp, numero=i + 1, unidade='UN', descricao=f'Item {i}',
                                     preco_estimado=Decimal('10.50')) for i in range(3)]
        setores = [self.lab, self.depto, self.adm, self.outro_depto]
        for k in range(n_respostas):
            u = criar_usuario(f'u{irp.pk}_{k}', 'respondente', setores[k % 4])
            r = Resposta.objects.create(irp=irp, usuario=u, setor=setores[k % 4], respondida_em=agora)
            for it in itens:
                RespostaItem.objects.create(resposta=r, item=it, quantidade=Decimal(k + 1))
        return irp, itens

    def test_numeros_do_painel(self):
        irp, itens = self._irp(4)
        hom = HomologacaoSetor.objects.create(irp=irp, setor_raiz=self.depto, status='homologada',
                                              homologado_por=self.admin, homologado_em=timezone.now())
        HomologacaoSetorItem.objects.create(homologacao=hom, item=itens[0], quantidade_aprovada=Decimal('3'))
        r = self.client.get(reverse('dashboard'), {'irp': [irp.pk]})
        dados = r.context['dados']
        self.assertEqual(dados['total_respondentes'], 4)
        self.assertEqual(dados['total_respostas'], 4)
        self.assertEqual(dados['total_itens_irp'], 3)
        # (1+2+3+4) × 3 itens × R$ 10,50
        self.assertEqual(round(dados['total_r_intenc'], 2), Decimal('315.00'))
        self.assertEqual(round(dados['total_r_hom'], 2), Decimal('31.50'))
        linha = r.context['por_irp_tabela'][0]
        self.assertEqual(linha['n_respostas'], 4)
        self.assertEqual(round(linha['itens'][0]['r_hom'], 2), Decimal('31.50'))
        self.assertEqual(linha['itens'][0]['n_respondentes'], 4)
        # Filtro por setor: só o laboratório (respostas 1 e 5…): 1 resposta de quantidade 1
        r = self.client.get(reverse('dashboard'), {'irp': [irp.pk], 'setor': [self.lab.pk]})
        self.assertEqual(r.context['dados']['total_respostas'], 1)
        self.assertEqual(round(r.context['dados']['total_r_intenc'], 2), Decimal('31.50'))
        nomes = {x['nome'] for x in r.context['por_nivel_chart']}
        self.assertEqual(nomes, {'Lab Hidráulica'})

    def test_consultas_nao_crescem_com_as_respostas(self):
        irp1, _ = self._irp(3)
        _, poucas = consultas(self.client, reverse('dashboard'), irp=[irp1.pk])
        irp2, _ = self._irp(24)
        _, muitas = consultas(self.client, reverse('dashboard'), irp=[irp1.pk, irp2.pk])
        self.assertLessEqual(muitas, poucas + 2)

    def test_fase_em_lote_igual_a_individual(self):
        encerrada, _ = self._irp(4)
        for raiz in (self.depto, self.outro_depto, self.dc):
            HomologacaoSetor.objects.create(irp=encerrada, setor_raiz=raiz, status='homologada')
        pendente, _ = self._irp(4)
        HomologacaoSetor.objects.create(irp=pendente, setor_raiz=self.depto, status='homologada')
        aberta, _ = self._irp(2, encerrada=False)
        individuais = {i.pk: IRP.objects.get(pk=i.pk).fase_atual for i in (encerrada, pendente, aberta)}
        self.assertEqual(individuais, {encerrada.pk: 'encerrada', pendente.pk: 'homologacao',
                                       aberta.pk: 'respostas'})
        lote = {i.pk: i.fase_atual for i in IRP.precarregar_fases(IRP.objects.all())}
        self.assertEqual(lote, individuais)

    def test_listas_de_irp_com_poucas_consultas(self):
        self.client.force_login(self.admin)
        self._irp(4)
        _, antes = consultas(self.client, reverse('gestao_irp_list'))
        _, antes_h = consultas(self.client, reverse('homologacao_list'))
        for n in (6, 8, 10):
            self._irp(n)
        _, depois = consultas(self.client, reverse('gestao_irp_list'))
        _, depois_h = consultas(self.client, reverse('homologacao_list'))
        self.assertLessEqual(depois, antes + 2)
        self.assertLessEqual(depois_h, antes_h + 2)


class ListasOrcamentoTests(Base):
    """Despesas e recursos: paginação e saldo calculado de uma vez."""

    def setUp(self):
        super().setUp()
        self.fin = criar_usuario('fin', 'gestor_financeiro', self.dc)
        SituacaoDespesa.objects.update_or_create(chave='empenhada', defaults={'nome': 'Empenhada', 'badge': 'bg-info'})
        self.rec = RecursoOrcamentario.objects.create(ano_fiscal=2026, setor=self.depto, origem_recurso='LOA',
                                                      natureza='Custeio', rubrica='',
                                                      valor_orcamentario=Decimal('100000'))
        self.client.force_login(self.fin)

    def _despesas(self, n):
        Despesa.objects.bulk_create([
            Despesa(data_despesa=date(2026, 3, 1), discriminacao=f'Compra {i}', quantidade=1,
                    valor_unitario=Decimal('10'), valor_comprometido=Decimal('10'), setor=self.depto,
                    recurso=self.rec, situacao='empenhada', natureza='Custeio') for i in range(n)])

    def test_despesas_paginadas_e_sem_consulta_por_linha(self):
        self._despesas(5)
        _, poucas = consultas(self.client, reverse('despesa_list'))
        self._despesas(130)
        r, muitas = consultas(self.client, reverse('despesa_list'))
        self.assertLessEqual(muitas, poucas + 1)
        self.assertEqual(len(r.context['despesas'].object_list), 100)
        self.assertEqual(r.context['total_comprometido'], Decimal('1350'))  # total de todas, não da página
        r = self.client.get(reverse('despesa_list'), {'pagina': 2, 'situacao': 'empenhada'})
        self.assertEqual(len(r.context['despesas'].object_list), 35)
        self.assertContains(r, 'situacao=empenhada')  # o filtro segue nos links da paginação

    def test_situacao_renomeada_aparece_na_hora(self):
        self._despesas(1)
        d = Despesa.objects.get()
        self.assertEqual(d.get_situacao_display(), 'Empenhada')
        s = SituacaoDespesa.objects.get(chave='empenhada')
        s.nome = 'Empenho emitido'
        s.save()
        self.assertEqual(Despesa.objects.get().get_situacao_display(), 'Empenho emitido')

    def test_saldo_em_lote_igual_ao_individual(self):
        outro = RecursoOrcamentario.objects.create(ano_fiscal=2026, setor=self.lab, origem_recurso='LOA',
                                                   natureza='Custeio', rubrica='',
                                                   valor_orcamentario=Decimal('500'))
        Transferencia.objects.create(origem=self.rec, destino=outro, valor=Decimal('200'), descricao='x',
                                     data=date(2026, 2, 1))
        Transferencia.objects.create(origem=outro, destino=self.rec, valor=Decimal('50'), descricao='x',
                                     data=date(2026, 2, 2), status='cancelada')
        self._despesas(3)
        individuais = {r.pk: r.saldo_atual for r in RecursoOrcamentario.objects.all()}
        lote = {r.pk: r.saldo_atual for r in RecursoOrcamentario.precarregar_saldos(RecursoOrcamentario.objects.all())}
        self.assertEqual(lote, individuais)
        self.assertEqual(individuais[self.rec.pk], Decimal('100000') - 200 - 30)
        self.assertEqual(individuais[outro.pk], Decimal('700'))
