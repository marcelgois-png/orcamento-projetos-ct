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
from orcamento.models import Despesa, NaturezaRecurso, OrigemRecurso, Rubrica, SituacaoDespesa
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


# 3 e 5. Importação de recursos: número BR e linhas repetidas
class ImportacaoRecursoTests(ImportacaoBaseTests):
    CAB = 'ANO FISCAL;SETOR;ORIGEM DO RECURSO;NATUREZA;RUBRICA;VALOR ORCAMENTARIO'

    def test_valor_brasileiro_e_linhas_repetidas(self):
        RecursoOrcamentario.objects.all().delete()
        resp = self.client.post(reverse('recurso_importar'), {'arquivo': self._csv([
            self.CAB,
            f'{self.ano};11.01.17.13;LOA;Custeio;339030 - Material de Consumo;50.000',
            f'{self.ano};11.01.17.01;LOA;Custeio;339030;1.234,56',
            f'{self.ano};11.01.17.13;LOA;Custeio;339030 - Material de Consumo;60.000,00',
        ])})
        deca = RecursoOrcamentario.objects.get(setor=self.outro)
        self.assertEqual(deca.valor_orcamentario, Decimal('50000.00'))  # a linha 4 não sobrescreveu
        self.assertEqual(RecursoOrcamentario.objects.get(setor=self.setor).valor_orcamentario, Decimal('1234.56'))
        msgs = self._msgs(resp)
        self.assertIn('linha(s) repetida(s)', msgs)
        self.assertIn('linhas 2, 4', msgs)

    def test_reimportar_nao_duplica(self):
        RecursoOrcamentario.objects.all().delete()
        linhas = [self.CAB, f'{self.ano};11.01.17.13;LOA;Custeio;339030;50.000']
        self.client.post(reverse('recurso_importar'), {'arquivo': self._csv(linhas)})
        resp = self.client.post(reverse('recurso_importar'), {'arquivo': self._csv(linhas)})
        self.assertEqual(RecursoOrcamentario.objects.count(), 1)
        self.assertIn('1 já existente(s) sem alteração', self._msgs(resp))


# 3, 4 e 5. Importação de despesas: número BR, idempotência e linhas repetidas
class ImportacaoDespesaTests(ImportacaoBaseTests):
    CAB = 'DATA;DISCRIMINACAO;SETOR;ORIGEM DO RECURSO;RUBRICA;NOTA EMPENHO;QTDE;COMPROMETIDO;SITUACAO'

    def _linha(self, disc, valor, ne='2026NE1', situacao='Empenhada'):
        return f'{date.today():%d/%m/%Y};{disc};11.01.17.01;LOA;339030;{ne};1;{valor};{situacao}'

    def test_valor_brasileiro(self):
        self.a.valor_orcamentario = Decimal('100000')
        self.a.save()
        self.client.post(reverse('despesa_importar'), {'arquivo': self._csv([
            self.CAB, self._linha('Papel', '50.000'), self._linha('Toner', '1.234,56'),
        ])})
        valores = sorted(Despesa.objects.values_list('valor_comprometido', flat=True))
        self.assertEqual(valores, [Decimal('1234.56'), Decimal('50000.00')])

    def test_reimportar_mesma_planilha_nao_duplica(self):
        linhas = [self.CAB, self._linha('Papel', '100,00'), self._linha('Toner', '200,00')]
        self.client.post(reverse('despesa_importar'), {'arquivo': self._csv(linhas)})
        self.assertEqual(Despesa.objects.count(), 2)
        resp = self.client.post(reverse('despesa_importar'), {'arquivo': self._csv(linhas)})
        self.assertEqual(Despesa.objects.count(), 2)
        self.assertIn('2 linha(s) ignorada(s)', self._msgs(resp))
        self.assertEqual(self.a.saldo_atual, Decimal('700'))

    def test_reimportar_atualiza_situacao(self):
        self.client.post(reverse('despesa_importar'), {'arquivo': self._csv([self.CAB, self._linha('Papel', '100')])})
        SituacaoDespesa.objects.get_or_create(chave='paga', defaults={'nome': 'Paga'})
        resp = self.client.post(reverse('despesa_importar'),
                                {'arquivo': self._csv([self.CAB, self._linha('Papel', '100', situacao='Paga')])})
        self.assertEqual(Despesa.objects.count(), 1)
        self.assertEqual(Despesa.objects.get().situacao, 'paga')
        self.assertIn('situação atualizada', self._msgs(resp))

    def test_linhas_repetidas_sao_avisadas_e_reimportacao_continua_idempotente(self):
        linhas = [self.CAB, self._linha('Papel', '100'), self._linha('Toner', '50'), self._linha('Papel', '100')]
        resp = self.client.post(reverse('despesa_importar'), {'arquivo': self._csv(linhas)})
        self.assertEqual(Despesa.objects.filter(discriminacao='Papel').count(), 2)
        self.assertIn('linhas 2, 4', self._msgs(resp))
        self.client.post(reverse('despesa_importar'), {'arquivo': self._csv(linhas)})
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
