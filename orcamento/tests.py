"""Testes das correções de dezembro/2026 no módulo de Execução Orçamentária."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core.models import PerfilUsuario, Setor
from orcamento.forms import TransferenciaForm
from orcamento.models import RecursoOrcamentario, Transferencia


class TransferenciaTests(TestCase):
    def setUp(self):
        self.setor = Setor.objects.create(codigo='11.01.17.01', nome='Direção', tipo='direcao')
        self.outro = Setor.objects.create(codigo='11.01.17.13', nome='DECA', tipo='departamento')
        comum = dict(ano_fiscal=date.today().year, origem_recurso='LOA', natureza='Custeio', rubrica='')
        self.a = RecursoOrcamentario.objects.create(setor=self.setor, valor_orcamentario=Decimal('1000'), **comum)
        self.b = RecursoOrcamentario.objects.create(setor=self.outro, valor_orcamentario=Decimal('0'), **comum)
        self.user = User.objects.create_user('fin', 'fin@ufpb.br', 'Senha-Forte-123!')
        PerfilUsuario.objects.create(usuario=self.user, nome_completo='Fin', setor=self.setor,
                                     perfil_tipo='gestor_financeiro')

    def _dados(self, valor):
        return {'origem': self.a.pk, 'destino': self.b.pk, 'valor': valor,
                'descricao': 'Teste', 'link_sipac': '', 'data': date.today().isoformat()}

    def test_valor_negativo_ou_zero_recusado(self):
        for v in ('-500', '0'):
            form = TransferenciaForm(self._dados(v))
            self.assertFalse(form.is_valid())
            self.assertIn('valor', form.errors)

    def test_editar_transferencia_maior_que_saldo_restante(self):
        t = Transferencia.objects.create(origem=self.a, destino=self.b, valor=Decimal('600'),
                                         descricao='x', data=date.today())
        self.assertEqual(self.a.saldo_atual, Decimal('400'))
        form = TransferenciaForm(self._dados('600'), instance=t)
        self.assertTrue(form.is_valid(), form.errors)
        form = TransferenciaForm(self._dados('1001'), instance=t)
        self.assertFalse(form.is_valid())

    def test_nao_exclui_recurso_com_transferencias(self):
        Transferencia.objects.create(origem=self.a, destino=self.b, valor=Decimal('100'),
                                     descricao='x', data=date.today())
        self.client.force_login(self.user)
        self.client.post(reverse('recurso_delete', args=[self.a.pk]))
        self.client.post(reverse('recurso_excluir_lote'), {'pks': [self.b.pk]})
        self.assertTrue(RecursoOrcamentario.objects.filter(pk__in=[self.a.pk, self.b.pk]).count() == 2)
        self.assertEqual(Transferencia.objects.count(), 1)


# ── Correções da revisão de regras de negócio ────────────────────────────────

import json
import os
from datetime import timedelta
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import LiveServerTestCase, RequestFactory, override_settings

from orcamento.admin import TransferenciaAdmin
from orcamento.models import Despesa, NaturezaRecurso, OrigemRecurso, RegistroPrecoItem, Rubrica, SituacaoDespesa
from orcamento.views import _orc_parse_decimal


class BaseOrcamentoTestCase(TestCase):
    def setUp(self):
        self.ano = date.today().year
        self.setor = Setor.objects.create(codigo='11.01.17.01', nome='Direção', sigla='DIR', tipo='direcao')
        self.outro = Setor.objects.create(codigo='11.01.17.13', nome='DECA', sigla='DECA', tipo='departamento')
        comum = dict(ano_fiscal=self.ano, origem_recurso='LOA', natureza='Custeio',
                     rubrica='339030 - Material de Consumo')
        self.a = RecursoOrcamentario.objects.create(setor=self.setor, valor_orcamentario=Decimal('1000'), **comum)
        self.b = RecursoOrcamentario.objects.create(setor=self.outro, valor_orcamentario=Decimal('0'), **comum)
        self.user = User.objects.create_user('fin', 'fin@ufpb.br', 'Senha-Forte-123!')
        PerfilUsuario.objects.create(usuario=self.user, nome_completo='Fin', setor=self.setor,
                                     perfil_tipo='gestor_financeiro')
        self.client.force_login(self.user)

    def _despesa(self, recurso, valor, situacao='empenhada', data_despesa=None, **extra):
        return Despesa.objects.create(
            data_despesa=data_despesa or date.today(), discriminacao=extra.pop('discriminacao', 'Item'),
            quantidade=Decimal('1'), valor_unitario=valor, valor_comprometido=valor,
            recurso=recurso, setor=recurso.setor if recurso else None,
            natureza=recurso.natureza if recurso else 'Custeio',
            rubrica=recurso.rubrica if recurso else '', situacao=situacao, **extra)

    def _msgs(self, resp):
        return ' '.join(str(m) for m in get_messages(resp.wsgi_request))


# 1. Cancelar/excluir/editar transferência não pode negativar o destino
class EstornoTransferenciaTests(BaseOrcamentoTestCase):
    def setUp(self):
        super().setUp()
        self.t = Transferencia.objects.create(origem=self.a, destino=self.b, valor=Decimal('600'),
                                              descricao='x', data=date.today())

    def test_cancelamento_bloqueado_quando_destino_ja_gastou(self):
        self._despesa(self.b, Decimal('500'))
        self.assertEqual(self.b.saldo_atual, Decimal('100'))
        resp = self.client.post(reverse('transferencia_cancelar', args=[self.t.pk]))
        self.t.refresh_from_db()
        self.assertEqual(self.t.status, 'realizada')
        self.assertEqual(self.b.saldo_atual, Decimal('100'))
        self.assertIn('Não é possível cancelar', self._msgs(resp))
        # A tela de confirmação já avisa e não mostra o botão.
        resp = self.client.get(reverse('transferencia_cancelar', args=[self.t.pk]))
        self.assertContains(resp, 'Cancelamento bloqueado')
        self.assertNotContains(resp, 'Confirmar cancelamento</button>')

    def test_cancelamento_permitido_quando_destino_tem_saldo(self):
        self._despesa(self.b, Decimal('600'), situacao='cancelada')  # sem impacto no saldo
        self.client.post(reverse('transferencia_cancelar', args=[self.t.pk]))
        self.t.refresh_from_db()
        self.assertEqual(self.t.status, 'cancelada')
        self.assertEqual(self.b.saldo_atual, Decimal('0'))
        self.assertEqual(self.a.saldo_atual, Decimal('1000'))

    def test_edicao_que_reduz_valor_recebido_ja_gasto_e_bloqueada(self):
        self._despesa(self.b, Decimal('500'))
        dados = {'origem': self.a.pk, 'destino': self.b.pk, 'valor': '100', 'descricao': 'x',
                 'link_sipac': '', 'data': date.today().isoformat()}
        form = TransferenciaForm(dados, instance=self.t)
        self.assertFalse(form.is_valid())
        self.assertIn('Não é possível alterar', str(form.non_field_errors()))
        dados['valor'] = '500'  # destino fica com 0: permitido
        self.assertTrue(TransferenciaForm(dados, instance=self.t).is_valid())

    def test_admin_nao_exclui_transferencia_que_negativa_destino(self):
        self._despesa(self.b, Decimal('500'))
        su = User.objects.create_superuser('root', 'root@ufpb.br', 'Senha-Forte-123!')
        req = RequestFactory().post('/')
        req.user = su
        ma = TransferenciaAdmin(Transferencia, django_admin.site)
        self.assertFalse(ma.has_delete_permission(req, self.t))
        with mock.patch.object(ma, 'message_user'):
            ma.delete_queryset(req, Transferencia.objects.filter(pk=self.t.pk))
        self.assertTrue(Transferencia.objects.filter(pk=self.t.pk).exists())


# 2. Editar despesa com vários itens não descarta itens
class DespesaEdicaoMultiplosItensTests(BaseOrcamentoTestCase):
    def setUp(self):
        super().setUp()
        self.d = self._despesa(self.a, Decimal('100'), discriminacao='Item 1')

    def _post(self, itens):
        return self.client.post(reverse('despesa_edit', args=[self.d.pk]), {
            'data_despesa': date.today().isoformat(), 'recurso': self.a.pk, 'situacao': 'empenhada',
            'discriminacao': 'Item 1', 'quantidade': '1', 'valor_unitario': '100',
            'valor_comprometido': str(sum(Decimal(i['quantidade']) * Decimal(i['valor_unitario']) for i in itens)),
            'nota_empenho': '2026NE000123', 'requisicao': '', 'observacao': '',
            'despesa_itens_json': json.dumps(itens),
        })

    def test_itens_adicionais_viram_despesas(self):
        itens = [
            {'id': 'livre_1', 'is_livre': True, 'discriminacao': 'Item 1', 'quantidade': '1', 'valor_unitario': '150'},
            {'id': 'livre_2', 'is_livre': True, 'discriminacao': 'Item 2', 'quantidade': '2', 'valor_unitario': '100'},
            {'id': 'livre_3', 'is_livre': True, 'discriminacao': 'Item 3', 'quantidade': '1', 'valor_unitario': '50.5'},
        ]
        resp = self._post(itens)
        self.assertEqual(resp.status_code, 302)
        self.d.refresh_from_db()
        self.assertEqual(self.d.valor_comprometido, Decimal('150.00'))
        novos = Despesa.objects.exclude(pk=self.d.pk).order_by('pk')
        self.assertEqual([n.discriminacao for n in novos], ['Item 2', 'Item 3'])
        self.assertEqual([n.valor_comprometido for n in novos], [Decimal('200.00'), Decimal('50.50')])
        for n in novos:
            self.assertEqual(n.recurso_id, self.a.pk)
            self.assertEqual(n.nota_empenho, '2026NE000123')
        self.assertEqual(self.a.saldo_atual, Decimal('1000') - Decimal('400.50'))

    def test_total_acima_do_saldo_nao_altera_nada(self):
        itens = [
            {'id': 'livre_1', 'is_livre': True, 'discriminacao': 'Item 1', 'quantidade': '1', 'valor_unitario': '100'},
            {'id': 'livre_2', 'is_livre': True, 'discriminacao': 'Item 2', 'quantidade': '1', 'valor_unitario': '1000.01'},
        ]
        resp = self._post(itens)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Despesa.objects.count(), 1)
        self.d.refresh_from_db()
        self.assertEqual(self.d.valor_comprometido, Decimal('100'))

    def test_item_unico_continua_funcionando(self):
        resp = self._post([{'id': 'livre_1', 'is_livre': True, 'discriminacao': 'Item 1 editado',
                            'quantidade': '3', 'valor_unitario': '10'}])
        self.assertEqual(resp.status_code, 302)
        self.d.refresh_from_db()
        self.assertEqual(Despesa.objects.count(), 1)
        self.assertEqual(self.d.discriminacao, 'Item 1 editado')
        self.assertEqual(self.d.valor_comprometido, Decimal('30.00'))


    def test_tela_de_edicao_abre(self):
        resp = self.client.get(reverse('despesa_edit', args=[self.d.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Item 1')

    def test_criacao_com_varios_itens_continua_funcionando(self):
        resp = self.client.post(reverse('despesa_create'), {
            'data_despesa': date.today().isoformat(), 'recurso': self.a.pk, 'situacao': 'empenhada',
            'nota_empenho': 'NE9', 'despesa_itens_json': json.dumps([
                {'id': 'livre_1', 'is_livre': True, 'discriminacao': 'A', 'quantidade': '2', 'valor_unitario': '10.5'},
                {'id': 'livre_2', 'is_livre': True, 'discriminacao': 'B', 'quantidade': '1', 'valor_unitario': '5'},
            ]),
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(Despesa.objects.filter(nota_empenho='NE9').count(), 2)
        self.assertEqual(self.a.saldo_atual, Decimal('1000') - Decimal('100') - Decimal('26.00'))


# 3. Números no formato brasileiro
class ParseDecimalTests(TestCase):
    def test_formatos_texto(self):
        casos = {
            '50.000': Decimal('50000'), '50.000,00': Decimal('50000.00'), '1.234,56': Decimal('1234.56'),
            '1234.56': Decimal('1234.56'), '50,5': Decimal('50.5'), 'R$ 1.234.567,89': Decimal('1234567.89'),
            '1.234.567': Decimal('1234567'), '0.500': Decimal('0.500'), '1,234.56': Decimal('1234.56'),
            '-1.234,56': Decimal('-1234.56'), '12': Decimal('12'),
        }
        for texto, esperado in casos.items():
            self.assertEqual(_orc_parse_decimal(texto), esperado, texto)

    def test_celulas_numericas_passam_inalteradas(self):
        self.assertEqual(_orc_parse_decimal(50000), Decimal('50000'))
        self.assertEqual(_orc_parse_decimal(1234.56), Decimal('1234.56'))
        self.assertEqual(_orc_parse_decimal(50.0), Decimal('50'))
        self.assertEqual(_orc_parse_decimal(Decimal('50.000')), Decimal('50.000'))

    def test_invalidos(self):
        for v in (None, '', 'abc', '1.2.3', 'NaN', 'Infinity', True, float('nan')):
            self.assertIsNone(_orc_parse_decimal(v), repr(v))

    def test_valores_do_formulario_usam_ponto_decimal(self):
        self.assertEqual(_orc_parse_decimal('1.500', ponto_milhar=False), Decimal('1.500'))


class ImportacaoBaseTests(BaseOrcamentoTestCase):
    def setUp(self):
        super().setUp()
        custeio, _ = NaturezaRecurso.objects.get_or_create(nome='Custeio')
        Rubrica.objects.get_or_create(codigo='339030', nome='Material de Consumo', defaults={'natureza': custeio})
        OrigemRecurso.objects.get_or_create(nome='LOA')

    def _csv(self, linhas):
        conteudo = '\n'.join(linhas).encode('utf-8')
        return SimpleUploadedFile('planilha.csv', conteudo, content_type='text/csv')

    def _enviar(self, rota, linhas):
        """Envia a planilha e devolve a análise mostrada na conferência (nada gravado)."""
        resp = self.client.post(reverse(rota), {'arquivo': self._csv(linhas)})
        self.assertRedirects(resp, reverse('orcamento_importar_conferir'), fetch_redirect_response=False)
        resp = self.client.get(reverse('orcamento_importar_conferir'))
        return resp.context['plano'] if resp.context else None

    def _confirmar(self, **extra):
        return self.client.post(reverse('orcamento_importar_conferir'), {'acao': 'confirmar', **extra})

    def _importar(self, rota, linhas):
        plano = self._enviar(rota, linhas)
        return self._confirmar(), plano


# 3 e 5. Importação de recursos: número BR e linhas repetidas
class ImportacaoRecursoTests(ImportacaoBaseTests):
    CAB = 'ANO FISCAL;SETOR;ORIGEM DO RECURSO;NATUREZA;RUBRICA;VALOR ORCAMENTARIO'

    def test_valor_brasileiro_e_linhas_repetidas_sao_somadas(self):
        RecursoOrcamentario.objects.all().delete()
        linhas = [
            self.CAB,
            f'{self.ano};11.01.17.13;LOA;Custeio;339030 - Material de Consumo;50.000',
            f'{self.ano};11.01.17.01;LOA;Custeio;339030;1.234,56',
            f'{self.ano};11.01.17.13;LOA;Custeio;339030 - Material de Consumo;-10.000,00',
        ]
        self._enviar('recurso_importar', linhas)
        self.assertEqual(RecursoOrcamentario.objects.count(), 0)  # só conferência
        self._confirmar()
        deca = RecursoOrcamentario.objects.get(setor=self.outro)
        self.assertEqual(deca.valor_orcamentario, Decimal('40000.00'))
        self.assertIn('Soma de 2 lançamentos', deca.observacoes)
        self.assertEqual(RecursoOrcamentario.objects.get(setor=self.setor).valor_orcamentario, Decimal('1234.56'))

    def test_reimportar_nao_duplica(self):
        RecursoOrcamentario.objects.all().delete()
        linhas = [self.CAB, f'{self.ano};11.01.17.13;LOA;Custeio;339030;50.000']
        self._importar('recurso_importar', linhas)
        resp, _ = self._importar('recurso_importar', linhas)
        self.assertEqual(RecursoOrcamentario.objects.count(), 1)
        self.assertIn('1 já existente(s) sem alteração', self._msgs(resp))

    def test_total_negativo_e_erro(self):
        plano = self._enviar('recurso_importar', [self.CAB, f'2021;11.01.17.13;LOA;Custeio;339030;-5'])
        self.assertEqual([n for n, _ in plano['erros']], [2])
        self._confirmar()
        self.assertFalse(RecursoOrcamentario.objects.filter(ano_fiscal=2021).exists())


# 3, 4 e 5. Importação de despesas: número BR, idempotência e linhas repetidas
class ImportacaoDespesaTests(ImportacaoBaseTests):
    CAB = 'DATA;DISCRIMINACAO;SETOR;ORIGEM DO RECURSO;RUBRICA;NOTA EMPENHO;QTDE;COMPROMETIDO;SITUACAO'

    def _linha(self, disc, valor, ne='2026NE1', situacao='Empenhada'):
        return f'{date.today():%d/%m/%Y};{disc};11.01.17.01;LOA;339030;{ne};1;{valor};{situacao}'

    def test_valor_brasileiro(self):
        self.a.valor_orcamentario = Decimal('100000')
        self.a.save()
        self._importar('despesa_importar', [
            self.CAB, self._linha('Papel', '50.000'), self._linha('Toner', '1.234,56')])
        valores = sorted(Despesa.objects.values_list('valor_comprometido', flat=True))
        self.assertEqual(valores, [Decimal('1234.56'), Decimal('50000.00')])

    def test_reimportar_mesma_planilha_nao_duplica(self):
        linhas = [self.CAB, self._linha('Papel', '100,00'), self._linha('Toner', '200,00')]
        self._importar('despesa_importar', linhas)
        self.assertEqual(Despesa.objects.count(), 2)
        resp, _ = self._importar('despesa_importar', linhas)
        self.assertEqual(Despesa.objects.count(), 2)
        self.assertIn('2 já existente(s) sem alteração', self._msgs(resp))
        self.assertEqual(self.a.saldo_atual, Decimal('700'))

    def test_reimportar_atualiza_situacao(self):
        self._importar('despesa_importar', [self.CAB, self._linha('Papel', '100')])
        SituacaoDespesa.objects.get_or_create(chave='paga', defaults={'nome': 'Paga'})
        resp, _ = self._importar('despesa_importar', [self.CAB, self._linha('Papel', '100', situacao='Paga')])
        self.assertEqual(Despesa.objects.count(), 1)
        self.assertEqual(Despesa.objects.get().situacao, 'paga')
        self.assertIn('1 atualizada(s)', self._msgs(resp))

    def test_linhas_repetidas_sao_avisadas_e_reimportacao_continua_idempotente(self):
        linhas = [self.CAB, self._linha('Papel', '100'), self._linha('Toner', '50'), self._linha('Papel', '100')]
        _, plano = self._importar('despesa_importar', linhas)
        self.assertEqual(Despesa.objects.filter(discriminacao='Papel').count(), 2)
        self.assertIn('linhas 2, 4', ' '.join(plano['avisos']))
        self._importar('despesa_importar', linhas)
        self.assertEqual(Despesa.objects.count(), 3)


# 6 e 7. Painel público
class DashboardTests(BaseOrcamentoTestCase):
    def test_querystring_malformada_nao_quebra(self):
        self.client.logout()
        for qs in ('?ano=abc', '?ano=abc&ano=2026', '?setor=x', '?ano=99999999999999999999', '?ano=&setor='):
            resp = self.client.get(reverse('orcamento_dashboard') + qs)
            self.assertEqual(resp.status_code, 200, qs)
        resp = self.client.get(reverse('orcamento_dashboard') + '?ano=abc&setor=x')
        self.assertEqual(resp.context['filtros']['ano'], [])
        self.assertEqual(resp.context['filtros']['setor'], '')

    def test_saldo_igual_orcado_menos_comprometido(self):
        Transferencia.objects.create(origem=self.a, destino=self.b, valor=Decimal('300'),
                                     descricao='x', data=date.today())
        # Despesa do recurso deste ano, mas com data no ano anterior (antes contava no
        # saldo e não no comprometido).
        self._despesa(self.b, Decimal('200'), data_despesa=date.today() - timedelta(days=400))
        self._despesa(self.a, Decimal('100'))
        self._despesa(self.a, Decimal('999'), situacao='cancelada')
        self._despesa(None, Decimal('70'))  # sem recurso: não entra no saldo
        resp = self.client.get(reverse('orcamento_dashboard') + f'?ano={self.ano}')
        kpi = resp.context['kpi']
        self.assertAlmostEqual(kpi['total_orcado'], 1000.0)
        self.assertAlmostEqual(kpi['total_comprometido'], 300.0)
        self.assertAlmostEqual(kpi['saldo'], 700.0)
        self.assertAlmostEqual(kpi['saldo'], kpi['total_orcado'] - kpi['total_comprometido'])
        self.assertEqual(sum(r.saldo_atual for r in (self.a, self.b)), Decimal('700'))
        # Filtrando um setor, a transferência recebida entra no orçado.
        resp = self.client.get(reverse('orcamento_dashboard') + f'?ano={self.ano}&setor={self.outro.pk}')
        kpi = resp.context['kpi']
        self.assertAlmostEqual(kpi['total_orcado'], 300.0)
        self.assertAlmostEqual(kpi['total_comprometido'], 200.0)
        self.assertAlmostEqual(kpi['saldo'], 100.0)

    def test_painel_interno_coerente(self):
        self._despesa(self.a, Decimal('250'))
        resp = self.client.get(reverse('orcamento_home'))
        self.assertAlmostEqual(resp.context['saldo_disponivel'],
                               float(resp.context['total_orcado']) - float(resp.context['total_comprometido']))
        self.assertAlmostEqual(resp.context['saldo_disponivel'], 750.0)


# 8. Healthcheck do Docker
PRODUCAO = dict(ALLOWED_HOSTS=['irp.ct.ufpb.br'], SECURE_SSL_REDIRECT=True,
                SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'))


class HealthcheckTests(TestCase):
    @override_settings(**PRODUCAO)
    def test_healthz_com_configuracao_de_producao(self):
        url = '/healthz'
        self.assertEqual(self.client.get(url, HTTP_HOST='irp.ct.ufpb.br',
                                         HTTP_X_FORWARDED_PROTO='https').status_code, 200)
        # O que o healthcheck antigo fazia: Host localhost, HTTP puro.
        self.assertEqual(self.client.get(url, HTTP_HOST='localhost').status_code, 400)
        self.assertEqual(self.client.get(url, HTTP_HOST='irp.ct.ufpb.br').status_code, 301)

    def test_host_escolhido_pelo_script(self):
        import healthcheck
        casos = {'irp.ct.ufpb.br,www.irp.ct.ufpb.br': 'irp.ct.ufpb.br', '.ct.ufpb.br': 'ct.ufpb.br',
                 '*': 'localhost', '': 'localhost', ' , irp.ct.ufpb.br': 'irp.ct.ufpb.br'}
        for env, esperado in casos.items():
            with mock.patch.dict(os.environ, {'ALLOWED_HOSTS': env}):
                self.assertEqual(healthcheck._host_permitido(), esperado, env)


class HealthcheckScriptLiveTests(LiveServerTestCase):
    def test_script_passa_contra_servidor_em_modo_producao(self):
        import healthcheck
        with override_settings(**PRODUCAO), mock.patch.object(healthcheck, 'URL', self.live_server_url + '/healthz'):
            with mock.patch.dict(os.environ, {'ALLOWED_HOSTS': 'irp.ct.ufpb.br'}):
                self.assertEqual(healthcheck.main(), 0)
            with mock.patch.dict(os.environ, {'ALLOWED_HOSTS': 'outro.host'}):
                self.assertEqual(healthcheck.main(), 1)


class RegistroPrecoStatusTests(BaseOrcamentoTestCase):
    CAB = ['Pregão', 'Material Licitado', 'Item', 'Material', 'Rubrica', 'Unidade', 'Qtd. Emp.',
           'Marca', 'Valor', 'Saldo UFPB', 'Saldo Unidade', 'Validade', 'Status', 'Motivo do Status']

    def _importar(self, linhas, cab=None):
        import io
        import openpyxl
        wb = openpyxl.Workbook()
        wb.active.append(cab or self.CAB)
        for linha in linhas:
            wb.active.append(linha)
        buf = io.BytesIO()
        wb.save(buf)
        return self.client.post(reverse('registro_preco_importar'),
                                {'arquivo': SimpleUploadedFile('rp.xlsx', buf.getvalue())})

    def _linha(self, item, status='', motivo='', validade=date(2027, 5, 1), saldo_un=0):
        return ['PR 1/2026', 'Papelaria', item, f'Material {item}', '', 'UNIDADE', 0, 'ACME',
                1234.5, 0, saldo_un, validade, status, motivo]

    def _item(self, numero):
        return RegistroPrecoItem.objects.get(numero_item=str(numero))

    def test_status_motivo_e_zeros(self):
        self._importar([self._linha(1, 'Bloqueado', 'CADIN'), self._linha(2, 'Não vigente'),
                        self._linha(3, 'Cancelado; Restrito'), self._linha(4), self._linha(5, 'Sem restrição')])
        self.assertEqual([self._item(n).status for n in range(1, 6)],
                         ['bloqueado', 'nao_vigente', 'cancelado', '', 'sem_restricao'])
        item = self._item(1)
        self.assertEqual(item.motivo_status, 'CADIN')
        self.assertEqual((item.quantidade_empenhada, item.saldo, item.saldo_unidade), (0, 0, '0'))

    def test_status_desconhecido_avisa_com_a_linha_certa(self):
        resp = self._importar([self._linha(1), [None] * 14, self._linha(2, 'Qualquer')])
        self.assertEqual(RegistroPrecoItem.objects.count(), 1)
        self.assertIn('Linha 4: Status não reconhecido', self._msgs(resp))

    def test_planilha_antiga_mantem_status_e_reimportar_nao_duplica(self):
        self._importar([self._linha(1, 'Bloqueado', 'CADIN')])
        self._importar([self._linha(1)[:12]], cab=self.CAB[:12])
        self.assertEqual(self._item(1).status, 'bloqueado')
        self._importar([self._linha(1, 'Restrito')])
        self.assertEqual((self._item(1).status, self._item(1).motivo_status), ('restrito', ''))

    def test_ata_prorrogada_atualiza_o_mesmo_item(self):
        self._importar([self._linha(1)])
        pk = self._item(1).pk
        self._importar([self._linha(1, validade=date(2028, 5, 1))])
        self.assertEqual((self._item(1).pk, self._item(1).validade), (pk, date(2028, 5, 1)))

    def test_filtro_e_ordem_da_lista(self):
        self._importar([self._linha(10), self._linha(2, 'Cancelado'), self._linha(1)])
        itens = self.client.get(reverse('registro_preco_list')).context['itens']
        self.assertEqual([i.numero_item for i in itens], ['1', '2', '10'])
        resp = self.client.get(reverse('registro_preco_list'), {'status': 'cancelado'})
        self.assertEqual([i.numero_item for i in resp.context['itens']], ['2'])
        self.assertEqual(resp.context['stats']['vigentes'], 0)

    def test_modelo_traz_as_colunas(self):
        import io
        import openpyxl
        resp = self.client.get(reverse('registro_preco_template_xlsx'))
        wb = openpyxl.load_workbook(io.BytesIO(resp.content))
        self.assertEqual([c.value for c in wb.active[1]], self.CAB)


class ErrosExecucaoOrcamentariaTests(BaseOrcamentoTestCase):
    def setUp(self):
        super().setUp()
        self.recurso = RecursoOrcamentario.objects.create(
            ano_fiscal=date.today().year, setor=self.setor, origem_recurso='Discricionário',
            natureza='Custeio', rubrica='339039 - Serviços Pessoa Jurídica', valor_orcamentario=Decimal('1234567.80'))

    def test_filtros_malformados_nao_quebram(self):
        for url in (reverse('despesa_list') + '?ano=abc', reverse('recurso_list') + '?ano=abc',
                    reverse('despesa_create') + '?registro_preco_item=abc'):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_filtro_de_natureza_ignora_maiusculas(self):
        self._despesa(self.recurso, '10')
        for valor in ('custeio', 'Custeio'):
            resp = self.client.get(reverse('despesa_list'), {'natureza': valor})
            self.assertEqual(len(resp.context['despesas']), 1, valor)

    def test_valores_no_formato_brasileiro(self):
        self.assertContains(self.client.get(reverse('recurso_list')), '1.234.567,80')

    def _post_transf(self, valor, **extra):
        dados = {'origem': self.recurso.pk, 'destino_setor': self.outro.pk, 'destino_natureza': 'Custeio',
                 'destino_rubrica': self.recurso.rubrica, 'valor': valor, 'descricao': 'x', 'data': '2026-01-02'}
        dados.update(extra)
        return dados

    def test_transferencia_invalida_nao_cria_recurso_zerado(self):
        antes = RecursoOrcamentario.objects.count()
        resp = self.client.post(reverse('transferencia_create'), self._post_transf('99999999'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(RecursoOrcamentario.objects.count(), antes)

    def test_editar_transferencia_de_outro_ano(self):
        ano = self.recurso.ano_fiscal - 1
        RecursoOrcamentario.objects.filter(pk=self.recurso.pk).update(ano_fiscal=ano)
        self.recurso.refresh_from_db()
        destino = RecursoOrcamentario.objects.create(
            ano_fiscal=ano, setor=self.outro, origem_recurso='Discricionário', natureza='Custeio',
            rubrica=self.recurso.rubrica, valor_orcamentario=0)
        t = Transferencia.objects.create(origem=self.recurso, destino=destino, valor=Decimal('100.50'),
                                         descricao='x', data=date(ano, 3, 4))
        url = reverse('transferencia_edit', args=[t.pk])
        resp = self.client.get(url)
        self.assertContains(resp, 'value="100.50"')
        self.assertContains(resp, f'value="{ano}-03-04"')
        self.client.post(url, self._post_transf('200', data=f'{ano}-03-04'))
        t.refresh_from_db()
        self.assertEqual((t.valor, t.destino_id), (Decimal('200'), destino.pk))

    def test_cancelar_despesa_com_recurso_estourado(self):
        RecursoOrcamentario.objects.filter(pk=self.recurso.pk).update(valor_orcamentario=10)
        d = self._despesa(self.recurso, '100')
        self._despesa(self.recurso, '100')
        itens = [{'is_livre': True, 'discriminacao': 'Serviço', 'quantidade': '1', 'valor_unitario': '100'}]
        dados = {'data_despesa': '2026-01-02', 'recurso': self.recurso.pk, 'situacao': 'cancelada',
                 'discriminacao': 'Serviço', 'quantidade': '1', 'valor_unitario': '100',
                 'valor_comprometido': '100', 'despesa_itens_json': json.dumps(itens)}
        self.client.post(reverse('despesa_edit', args=[d.pk]), dados)
        d.refresh_from_db()
        self.assertEqual(d.situacao, 'cancelada')
        # Aumentar o gasto de um recurso estourado continua barrado, e o motivo aparece na tela.
        outra = Despesa.objects.exclude(pk=d.pk).get()
        resp = self.client.post(reverse('despesa_edit', args=[outra.pk]),
                                {**dados, 'situacao': 'empenhada', 'valor_comprometido': '150'})
        self.assertContains(resp, 'Valor excede o saldo disponível')


class PlanilhaDeControleTests(ImportacaoBaseTests):
    """Planilha de controle da execução: orçamento e despesas na mesma tabela."""
    CAB = ('DATA;REQUISIÇÃO;PREGÃO;DISCRIMINAÇÃO;QTDE;VALOR UNITÁRIO;COMPROMETIDO;RUBRICA;SETOR DE DESTINAÇÃO;'
           'Nota de Empenho;SITUAÇÃO;OBSERVAÇÃO;ORÇAMENTO;ORIGEM DO RECURSO;NATUREZA DO RECURSO;CATEGORIA DO MATERIAL;ANO')

    def setUp(self):
        super().setUp()
        for chave, nome, impacta in (('empenhada', 'Empenhada', True), ('liquidada', 'Liquidada', True),
                                     ('cancelada', 'Cancelada', False)):
            SituacaoDespesa.objects.update_or_create(chave=chave, defaults={'nome': nome, 'impacta_saldo': impacta})
        self.outro.sigla = 'DC-DECA'
        self.outro.save()

    def _orc(self, valor, setor='DECA', ano=2021, obs=''):
        return f';;;;;;;339030 - Consumo;{setor};;;{obs};{valor};LOA;CUSTEIO;;{ano}'

    def _desp(self, disc, valor, setor='DECA', ano=2021, data='05/07/2021', ne='445', situacao='Almoxarifado CT', req='12/2021'):
        return f'{data};{req};30/2020 - COPOS;{disc};2;;{valor};339030 - Consumo;{setor};{ne};{situacao};;;LOA;CUSTEIO;COPOS;{ano}'

    def test_importa_recursos_e_despesas_sem_pregao_nem_transferencia(self):
        linhas = [self.CAB, self._orc('1000'), self._orc('-200', obs='Repasse'), self._desp('Copo', '300'),
                  self._desp('Pago no ano seguinte', '100', data='10/01/2022'), self._desp('Sem data', '50', data=''),
                  self._desp('Estorno', '40', situacao='Estornado')]
        plano = self._enviar('despesa_importar', linhas)
        self.assertEqual((plano['erros'], plano['n_recursos']['criar'], plano['n_despesas']['criar']), ([], 1, 4))
        self.assertFalse(Despesa.objects.exists())
        self._confirmar()
        recurso = RecursoOrcamentario.objects.get(ano_fiscal=2021)
        self.assertEqual((recurso.setor, recurso.valor_orcamentario), (self.outro, Decimal('800')))
        self.assertEqual(recurso.saldo_atual, Decimal('350'))  # 800 − 300 − 100 − 50; o estorno não desconta
        copo = Despesa.objects.get(discriminacao='Copo')
        self.assertEqual((copo.situacao, copo.pregao_ref, copo.requisicao, copo.nota_empenho, copo.categoria_material),
                         ('liquidada', '30/2020 - COPOS', '12/2021', '445', 'COPOS'))
        self.assertIn('Almoxarifado CT', copo.observacao)
        self.assertEqual(Despesa.objects.get(discriminacao='Sem data').data_despesa, date(2021, 12, 31))
        # Restos a pagar: a despesa de 2022 aparece no exercício de 2021, o do empenho.
        lista = self.client.get(reverse('despesa_list'), {'ano': '2021'})
        self.assertEqual(lista.context['page_obj'].paginator.count, 4)

    def test_reenviar_planilha_atualizada(self):
        self._importar('despesa_importar', [self.CAB, self._orc('1000'), self._desp('Copo', '300', ne='', situacao='Cadastrado'),
                                            self._desp('Copo', '300', ne='7'), self._desp('Prato', '10')])
        Despesa.objects.filter(discriminacao='Prato').update(observacao='Escrito no sistema')
        _, plano = self._importar('despesa_importar', [
            self.CAB, self._orc('1200'), self._desp('Copo', '300', ne='99', situacao='Empenhado'),
            self._desp('Copo', '300', ne='7'), self._desp('Prato', '15')])
        self.assertEqual(plano['n_despesas'], {'criar': 0, 'atualizar': 2, 'igual': 1})
        self.assertEqual(sorted(Despesa.objects.filter(discriminacao='Copo').values_list('nota_empenho', flat=True)), ['7', '99'])
        prato = Despesa.objects.get(discriminacao='Prato')
        self.assertEqual(prato.valor_comprometido, Decimal('15'))
        self.assertIn('Escrito no sistema', prato.observacao)
        self.assertEqual(RecursoOrcamentario.objects.get(ano_fiscal=2021).valor_orcamentario, Decimal('1200'))

    def test_setor_desconhecido_escolhido_na_conferencia_fica_guardado(self):
        linhas = [self.CAB, self._orc('100', setor='LABX'), self._orc('70', setor='BAJA')]
        plano = self._enviar('despesa_importar', linhas)
        self.assertEqual([n for n, _ in plano['erros']], [2])
        self.assertEqual({s['texto']: s['valor'] for s in plano['setores']}, {'LABX': '', 'BAJA': 'novo'})
        self._confirmar(setor_texto=['LABX', 'BAJA'], setor_valor=[self.outro.pk, 'novo'])
        self.assertEqual(RecursoOrcamentario.objects.get(setor=self.outro, ano_fiscal=2021).valor_orcamentario, Decimal('100'))
        externo = RecursoOrcamentario.objects.get(setor__sigla='BAJA').setor
        self.assertEqual(externo.tipo, 'externo')
        from core.forms import _setor_qs
        self.assertNotIn(externo, _setor_qs())  # não aparece para usuários nem na IRP
        plano = self._enviar('despesa_importar', linhas)
        self.assertEqual((plano['erros'], plano['n_recursos']), ([], {'criar': 0, 'atualizar': 0, 'igual': 2}))

    def test_escolher_anos_saldo_negativo_e_cancelar(self):
        linhas = [self.CAB, self._orc('100'), self._desp('Copo', '300'), self._orc('100', ano=2022)]
        plano = self._enviar('despesa_importar', linhas)
        self.assertEqual([n['saldo'] for n in plano['negativos']], [Decimal('-200')])
        self._confirmar(escolheu_anos='1', ano=['2022'])
        self.assertEqual(list(RecursoOrcamentario.objects.exclude(ano_fiscal=self.ano).values_list('ano_fiscal', flat=True)), [2022])
        self._enviar('despesa_importar', linhas)
        self.client.post(reverse('orcamento_importar_conferir'), {'acao': 'cancelar'})
        self.assertRedirects(self.client.get(reverse('orcamento_importar_conferir')), reverse('despesa_importar'))
        self.assertFalse(Despesa.objects.exists())

    def test_rubricas_abreviadas(self):
        custeio = NaturezaRecurso.objects.get(nome='Custeio')
        for codigo, nome in (('339036', 'Estagiários'), ('339036', 'Serviços Pessoa Física'), ('339040', 'Serviços PJ | TIC')):
            Rubrica.objects.get_or_create(codigo=codigo, nome=nome, defaults={'natureza': custeio})
        from orcamento.importacao import Cadastros
        cad = Cadastros()
        for texto, esperado in (('339036 - Serviços PF', '339036 - Serviços Pessoa Física'), ('339036', ''),
                                ('339036 - Estagiários', '339036 - Estagiários'), ('339040 - Serviços PJ - TIC', '339040 - Serviços PJ | TIC')):
            self.assertEqual(cad.rubrica(texto), esperado, texto)

    def test_arquivo_sem_tabela_reconhecida(self):
        self.client.post(reverse('despesa_importar'), {'arquivo': self._csv(['A;B', '1;2'])})
        self.assertRedirects(self.client.get(reverse('orcamento_importar_conferir')), reverse('despesa_importar'))


class NovaDespesaTests(BaseOrcamentoTestCase):
    def _post(self, item, **extra):
        return self.client.post(reverse('despesa_create'), {
            'recurso': self.a.pk, 'data_despesa': '2023-05-05', 'situacao': 'empenhada', 'nota_empenho': '2023NE1',
            'despesa_itens_json': json.dumps([{'is_livre': True, 'quantidade': '1', 'valor_unitario': '10', 'pdi_links': [], **item}]),
            **extra})

    def test_material_descrito_com_pregao_e_lancar_outra(self):
        resp = self._post({'discriminacao': 'Copo', 'pregao_ref': '30/2020'}, continuar='1')
        self.assertEqual(Despesa.objects.get().pregao_ref, '30/2020')
        inicial = self.client.get(resp.url).context['form'].initial
        self.assertEqual((inicial['recurso'], inicial['data_despesa'], inicial['nota_empenho']), (self.a.pk, '2023-05-05', '2023NE1'))

    def test_editar_nao_perde_pregao_nem_centavos(self):
        self.a.valor_orcamentario = Decimal('100')  # recurso todo executado
        self.a.save()
        d = self._despesa(self.a, Decimal('100'), pregao_ref='30/2020', categoria_material='COPOS')
        Despesa.objects.filter(pk=d.pk).update(quantidade=Decimal('6'), valor_unitario=Decimal('16.67'))
        item = json.loads(self.client.get(reverse('despesa_edit', args=[d.pk])).context['itens_iniciais_json'])
        self.assertEqual((item[0]['pregao_ref'], item[0]['valor_unitario']), ('30/2020', '16.67'))
        resp = self.client.post(reverse('despesa_edit', args=[d.pk]), {
            'recurso': self.a.pk, 'data_despesa': '2026-01-05', 'situacao': 'empenhada', 'nota_empenho': 'NOVO',
            'discriminacao': 'Item', 'quantidade': '6', 'valor_unitario': '16.67', 'valor_comprometido': '100.02',
            'despesa_itens_json': json.dumps(item)})
        self.assertEqual(resp.status_code, 302)
        d.refresh_from_db()
        self.assertEqual((d.valor_comprometido, d.pregao_ref, d.categoria_material, d.nota_empenho),
                         (Decimal('100'), '30/2020', 'COPOS', 'NOVO'))
