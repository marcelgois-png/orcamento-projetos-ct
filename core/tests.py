"""Testes das correções de dezembro/2026 (contas, setores, homologação, exportação)."""
import io
from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from core.forms import UsuarioForm
from core.models import (IRP, HomologacaoSetor, HomologacaoSetorItem, Item,
                         PerfilUsuario, Resposta, RespostaItem, Setor)
from core.views import _itens_com_totais


def criar_usuario(username, perfil_tipo, setor, superuser=False, **extra):
    u = User.objects.create_user(username, f'{username}@ufpb.br', 'Senha-Forte-123!',
                                 is_superuser=superuser, is_staff=superuser, **extra)
    PerfilUsuario.objects.create(usuario=u, nome_completo=username.title(),
                                 setor=setor, perfil_tipo=perfil_tipo)
    return u


class Base(TestCase):
    def setUp(self):
        self.ct = Setor.objects.create(codigo='11.00.55', nome='CT', tipo='centro')
        self.dc = Setor.objects.create(codigo='11.01.17.01', nome='Direção', tipo='direcao', pai=self.ct)
        self.depto = Setor.objects.create(codigo='11.01.17.13', nome='DECA', tipo='departamento', pai=self.ct)
        self.lab = Setor.objects.create(codigo='11.01.17.13.03', nome='Lab Hidráulica', tipo='laboratorio', pai=self.depto)
        self.adm = Setor.objects.create(codigo='11.00.55.02', nome='Portaria', tipo='administrativo', pai=self.dc)


class ContasTests(Base):
    def setUp(self):
        super().setUp()
        self.root = criar_usuario('root', 'admin', self.dc, superuser=True)
        self.admin = criar_usuario('administrador', 'admin', self.dc)
        self.gestor = criar_usuario('gestor', 'gestor_irp', self.dc)
        self.resp = criar_usuario('respondente', 'respondente', self.lab)

    def _form(self, ator, alvo, **dados):
        perfil = alvo.perfil
        base = {'username': alvo.username, 'email': alvo.email, 'first_name': '', 'last_name': '',
                'nome_completo': perfil.nome_completo, 'matricula': '', 'setor': perfil.setor_id,
                'perfil_tipo': perfil.perfil_tipo}
        base.update(dados)
        return UsuarioForm(base, instance=alvo, perfil=perfil, ator=ator)

    def test_gestor_nao_edita_superusuario_nem_admin(self):
        self.client.force_login(self.gestor)
        for alvo in (self.root, self.admin):
            r = self.client.get(reverse('gestao_usuario_edit', args=[alvo.pk]))
            self.assertRedirects(r, reverse('gestao_usuario_list'))
            r = self.client.post(reverse('gestao_usuario_toggle_ativo', args=[alvo.pk]))
            alvo.refresh_from_db()
            self.assertTrue(alvo.is_active)

    def test_gestor_nao_ve_campo_senha_e_nao_atribui_admin(self):
        form = self._form(self.gestor, self.resp, perfil_tipo='admin', senha='x', senha2='x')
        self.assertNotIn('senha', form.fields)
        self.assertFalse(form.is_valid())
        self.assertIn('perfil_tipo', form.errors)

    def test_ninguem_muda_o_proprio_perfil(self):
        form = self._form(self.gestor, self.gestor, perfil_tipo='diretor_centro')
        self.assertFalse(form.is_valid())
        self.assertIn('perfil_tipo', form.errors)

    def test_admin_define_senha_so_com_regras(self):
        form = self._form(self.admin, self.resp, senha='123', senha2='123')
        self.assertFalse(form.is_valid())
        self.assertIn('senha', form.errors)
        form = self._form(self.admin, self.resp, senha='Outra-Senha-Forte-9', senha2='Outra-Senha-Forte-9')
        self.assertTrue(form.is_valid(), form.errors)

    def test_nao_apaga_quem_enviou_respostas(self):
        irp = IRP.objects.create(titulo='IRP', prazo=timezone.now())
        Resposta.objects.create(irp=irp, usuario=self.resp, setor=self.lab, respondida_em=timezone.now())
        self.client.force_login(self.gestor)
        self.client.post(reverse('gestao_usuario_apagar', args=[self.resp.pk]))
        self.assertTrue(User.objects.filter(pk=self.resp.pk).exists())

    def test_conta_desativada_nao_se_reativa_pelo_link(self):
        self.resp.last_login = timezone.now()
        self.resp.is_active = False
        self.resp.save()
        uid = urlsafe_base64_encode(force_bytes(self.resp.pk))
        token = default_token_generator.make_token(self.resp)
        self.client.post(reverse('ativar_conta', args=[uid, token]),
                         {'password1': 'Nova-Senha-Forte-9', 'password2': 'Nova-Senha-Forte-9'})
        self.resp.refresh_from_db()
        self.assertFalse(self.resp.is_active)

    def test_conta_nova_ativa_pelo_link(self):
        novo = criar_usuario('novo', 'respondente', self.lab, is_active=False)
        uid = urlsafe_base64_encode(force_bytes(novo.pk))
        token = default_token_generator.make_token(novo)
        self.client.post(reverse('ativar_conta', args=[uid, token]),
                         {'password1': 'Nova-Senha-Forte-9', 'password2': 'Nova-Senha-Forte-9'})
        novo.refresh_from_db()
        self.assertTrue(novo.is_active)

    def test_recuperacao_nao_envia_para_conta_desativada(self):
        from django.core import mail
        self.resp.is_active = False
        self.resp.save()
        self.client.post(reverse('recuperar_senha'), {'email': self.resp.email})
        self.assertEqual(len(mail.outbox), 0)


class PerfisTests(Base):
    def test_diretor_acessa_homologacao(self):
        diretor = criar_usuario('diretor', 'diretor_centro', self.dc)
        self.client.force_login(diretor)
        self.assertEqual(self.client.get(reverse('homologacao_list')).status_code, 200)

    def test_ordenador_entra_no_orcamento_sem_loop(self):
        ordenador = criar_usuario('ordenador', 'ordenador_despesa', self.dc)
        self.client.force_login(ordenador)
        r = self.client.get(reverse('selecionar_modulo'))
        self.assertContains(r, reverse('orcamento_home'))
        self.assertEqual(self.client.get(reverse('orcamento_home')).status_code, 200)
        # mas não entra na Gestão nem nos cadastros de listas
        r = self.client.get(reverse('gestao_usuario_list'))
        self.assertRedirects(r, reverse('selecionar_modulo'), fetch_redirect_response=False)
        r = self.client.get(reverse('orc_cadastros'))
        self.assertRedirects(r, reverse('orcamento_home'), fetch_redirect_response=False)


class DirecaoTests(Base):
    def test_unifica_direcao_e_move_usuarios(self):
        self.dc.tipo = 'laboratorio'
        self.dc.save()
        antiga = Setor.objects.create(codigo='11.01.17.07', nome='CT - Direção', tipo='direcao', pai=self.ct)
        diretor = criar_usuario('diretor', 'diretor_centro', antiga)
        call_command('corrigir_direcao', stdout=io.StringIO())
        self.dc.refresh_from_db()
        antiga.refresh_from_db()
        diretor.perfil.refresh_from_db()
        self.assertEqual(self.dc.tipo, 'direcao')
        self.assertFalse(antiga.ativo)
        self.assertNotEqual(antiga.tipo, 'direcao')
        self.assertEqual(diretor.perfil.setor, self.dc)
        self.assertEqual(Setor.objects.filter(tipo='direcao', ativo=True).count(), 1)


class ExportacaoTests(Base):
    def test_totais_nao_se_multiplicam(self):
        irp = IRP.objects.create(titulo='IRP', prazo=timezone.now())
        item = Item.objects.create(irp=irp, numero=1, unidade='un', descricao='Caneta',
                                   preco_estimado=Decimal('2'))
        for i in range(3):
            u = criar_usuario(f'r{i}', 'respondente', self.lab)
            resp = Resposta.objects.create(irp=irp, usuario=u, setor=self.lab, respondida_em=timezone.now())
            RespostaItem.objects.create(resposta=resp, item=item, quantidade=Decimal('5'))
        for raiz in (self.depto, self.dc):
            hom = HomologacaoSetor.objects.create(irp=irp, setor_raiz=raiz, status='homologada')
            HomologacaoSetorItem.objects.create(homologacao=hom, item=item, quantidade_aprovada=Decimal('4'))
        it = _itens_com_totais(irp).get(pk=item.pk)
        self.assertEqual(it.q_intenc, Decimal('15'))
        self.assertEqual(it.q_hom, Decimal('8'))


class ModuloGestaoTests(Base):
    def setUp(self):
        super().setUp()
        self.gestor = criar_usuario('gestor', 'gestor_irp', self.dc)
        self.fin = criar_usuario('fin', 'gestor_financeiro', self.dc)
        self.resp = criar_usuario('respondente', 'respondente', self.lab)

    def _form(self, ator, **dados):
        base = {'username': 'novo', 'email': 'novo@ufpb.br', 'email2': 'novo@ufpb.br',
                'first_name': '', 'last_name': '', 'nome_completo': 'Novo', 'matricula': '',
                'setor': self.dc.pk}
        base.update(dados)
        return UsuarioForm(base, ator=ator)

    def test_quem_entra(self):
        for u, esperado in ((self.gestor, 200), (self.fin, 200), (self.resp, 302)):
            self.client.force_login(u)
            for nome in ('gestao_sistema', 'gestao_perfis', 'gestao_acesso', 'gestao_usuario_list'):
                self.assertEqual(self.client.get(reverse(nome)).status_code, esperado, (u, nome))

    def test_gestor_financeiro_nao_cadastra_setores(self):
        self.client.force_login(self.fin)
        r = self.client.get(reverse('gestao_setor_list'))
        self.assertRedirects(r, reverse('gestao_sistema'))

    def test_cada_gestor_atribui_so_os_perfis_da_sua_area(self):
        self.assertTrue(self._form(self.fin, perfil_tipo='ordenador_despesa').is_valid())
        self.assertFalse(self._form(self.fin, perfil_tipo='gestor_irp').is_valid())
        self.assertTrue(self._form(self.gestor, perfil_tipo='diretor_centro').is_valid())
        self.assertFalse(self._form(self.gestor, perfil_tipo='gestor_financeiro').is_valid())

    def test_cada_gestor_altera_so_as_contas_da_sua_area(self):
        from core.acesso import pode_gerir_usuario
        self.assertTrue(pode_gerir_usuario(self.gestor, self.resp))
        self.assertFalse(pode_gerir_usuario(self.gestor, self.fin))
        self.assertFalse(pode_gerir_usuario(self.fin, self.resp))
        self.client.force_login(self.fin)
        self.client.post(reverse('gestao_usuario_toggle_ativo', args=[self.resp.pk]))
        self.resp.refresh_from_db()
        self.assertTrue(self.resp.is_active)

    def test_rotas_antigas_do_orcamento_levam_a_gestao(self):
        self.client.force_login(self.fin)
        self.assertRedirects(self.client.get(reverse('orc_usuario_list')), reverse('gestao_usuario_list'))

    def test_enviar_link(self):
        from django.core import mail
        novo = criar_usuario('novo', 'respondente', self.lab, is_active=False)
        self.client.force_login(self.gestor)
        self.client.post(reverse('gestao_enviar_link', args=[novo.pk]))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('/ativar-conta/', mail.outbox[0].body)
        self.client.post(reverse('gestao_enviar_link', args=[self.resp.pk]))
        self.assertIn('/recuperar-senha/confirmar/', mail.outbox[1].body)
        novo.last_login = timezone.now()
        novo.save()  # agora é uma conta desativada: não recebe link
        self.client.post(reverse('gestao_enviar_link', args=[novo.pk]))
        self.assertEqual(len(mail.outbox), 2)

    def test_menu_de_modulos_mostra_gestao(self):
        self.client.force_login(self.gestor)
        r = self.client.get(reverse('selecionar_modulo'))
        self.assertContains(r, reverse('gestao_sistema'))


# ── Etapa 3: inventário, primeiro acesso, resposta por setor e regras do IRP ──
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile

from core.models import raiz_homologacao, setores_do_grupo


def irp_em(fase, **extra):
    agora = timezone.now()
    if fase == 'respostas':
        return IRP.objects.create(titulo='IRP', liberada=True, prazo=agora + timedelta(days=5), **extra)
    return IRP.objects.create(titulo='IRP', liberada=True, prazo=agora - timedelta(days=1),
                              prazo_homologacao=agora + timedelta(days=5), **extra)


class InventarioTests(Base):
    def _planilha(self):
        import openpyxl, tempfile
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'BD Setores CT - SIPAC'
        ws.append(['ID do setor', 'Código SIPAC', 'Sigla', 'Unidade', 'Tipo', 'Unidade do CT?',
                   'Situação da unidade', 'Vinculação', 'Unidade superior', 'Responsável',
                   'Responsável informado?', 'Nível', 'Prefixo no SIPAC', 'Código da unidade superior', 'Observação'])
        ws.append(['ST1', '11.01.17.13', 'DC-DECA', 'Departamento de Engenharia Civil e Ambiental', 'Departamento',
                   'Sim', 'Ativa', '', '', 'Ana Chefe', 'Sim', 3, 'CT', '11.00.55', None])
        ws.append(['ST2', '11.01.17.13.03', 'LABHID', 'Laboratório de Hidráulica', 'Laboratório',
                   'Sim', 'Ativa', '', '', '', '', 4, 'CT', '11.01.17.13', None])
        ws.append(['ST3', '11.01.17.40', 'DC-PPGX', 'Programa X', 'Programa de pós-graduação',
                   'Sim', 'Ativa', '', '', '', '', 3, 'CT', '11.00.55', None])
        ws2 = wb.create_sheet('BD Servidores CT')
        ws2.append(['ID do servidor', 'Matrícula', 'Nome', 'Nome de exibição', 'Escolaridade', 'Categoria', 'Cargo',
                    'Regime jurídico', 'Situação funcional', 'Demanda ambiente docente', 'Data de admissão',
                    'Unidade de lotação', 'Código SIPAC da lotação', 'Sigla da lotação', 'Localização',
                    'Código SIPAC da localização', 'Gênero', 'Observações'])
        base = ['', '', 'Docente', '', '', 'Ativo Permanente', '', None, '', '11.01.17.13', '', '']
        ws2.append(['SV1', 1111111, 'Ana Chefe', *base[:9], '11.01.17.13.03', '', ''])
        ws2.append(['SV2', 2222222, 'Márcio Souza', *base[:9], '11.01.17.13.03', '', ''])
        ws2.append(['SV3', 3333333, 'Velho Aposentado', '', '', 'Docente', '', '', 'Aposentado', '', None,
                    '', '11.01.17.13', '', '', '11.01.17.13', '', ''])
        ws2.append(['SV4', 4444444, 'Estela Estagiária', '', '', 'Estagiário', '', '', 'Ativo Permanente', '', None,
                    '', '11.01.17.13', '', '', '11.01.17.13', '', ''])
        f = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
        wb.save(f.name)
        f.close()
        return f.name

    def test_importa_pessoas_pela_localizacao(self):
        call_command('importar_inventario', self._planilha(), stdout=io.StringIO())
        marcio = PerfilUsuario.objects.get(matricula='2222222')
        self.assertEqual(marcio.setor, self.lab)
        self.assertEqual(marcio.perfil_tipo, 'respondente')
        self.assertTrue(marcio.trocar_senha)
        self.assertEqual(marcio.usuario.username, '2222222')
        self.assertTrue(marcio.usuario.check_password('2222222Márcio'))
        self.assertFalse(PerfilUsuario.objects.filter(matricula__in=['3333333', '4444444']).exists())
        # responsável do departamento vira chefia e continua respondendo pelo laboratório
        ana = PerfilUsuario.objects.get(matricula='1111111')
        self.assertEqual((ana.perfil_tipo, ana.setor), ('aprovador_setor', self.depto))
        self.assertIn(self.lab, ana.setores_adicionais.all())
        self.assertEqual(Setor.objects.get(codigo='11.01.17.40').tipo, 'coordenacao_pg')

    def test_simulacao_nao_grava_e_reimportar_nao_duplica(self):
        arq = self._planilha()
        call_command('importar_inventario', arq, '--simular', stdout=io.StringIO())
        self.assertFalse(PerfilUsuario.objects.filter(matricula='2222222').exists())
        call_command('importar_inventario', arq, stdout=io.StringIO())
        call_command('importar_inventario', arq, stdout=io.StringIO())
        self.assertEqual(User.objects.filter(username='2222222').count(), 1)


class PrimeiroAcessoTests(Base):
    def setUp(self):
        super().setUp()
        self.u = User.objects.create_user('2222222', '', None)
        self.u.set_password('2222222Márcio')
        self.u.save()
        PerfilUsuario.objects.create(usuario=self.u, nome_completo='Márcio Souza', matricula='2222222',
                                     setor=self.lab, trocar_senha=True)

    def test_login_pelo_siape_sem_acento_e_troca_obrigatoria(self):
        r = self.client.post(reverse('login'), {'username': '2222222', 'password': '2222222marcio'})
        self.assertEqual(r.status_code, 302)
        r = self.client.get(reverse('irp_list'))
        self.assertRedirects(r, reverse('password_change'))
        r = self.client.post(reverse('password_change'),
                             {'new_password1': 'Minha-Senha-Nova-77', 'new_password2': 'Minha-Senha-Nova-77'})
        self.assertRedirects(r, reverse('selecionar_modulo'), fetch_redirect_response=False)
        self.u.perfil.refresh_from_db()
        self.assertFalse(self.u.perfil.trocar_senha)
        # depois da troca a senha inicial não vale mais
        self.client.logout()
        self.assertFalse(self.client.login(username='2222222', password='2222222Márcio'))
        self.assertTrue(self.client.login(username='2222222', password='Minha-Senha-Nova-77'))

    def test_limite_de_tentativas(self):
        from django.core.cache import cache
        cache.clear()
        for _ in range(8):
            self.client.post(reverse('login'), {'username': '2222222', 'password': 'errada'})
        r = self.client.post(reverse('login'), {'username': '2222222', 'password': '2222222Márcio'})
        self.assertContains(r, 'Muitas tentativas')
        cache.clear()


class RespostaPorSetorTests(Base):
    def setUp(self):
        super().setUp()
        self.irp = irp_em('respostas')
        self.item = Item.objects.create(irp=self.irp, numero=1, unidade='un', descricao='Caneta azul',
                                        preco_estimado=Decimal('2'))
        self.a = criar_usuario('a', 'respondente', self.lab)
        self.b = criar_usuario('b', 'respondente', self.lab)

    def test_abrir_a_tela_nao_cria_resposta(self):
        self.client.force_login(self.a)
        self.client.get(reverse('irp_responder', args=[self.irp.pk]))
        self.assertFalse(Resposta.objects.filter(irp=self.irp).exists())

    def test_mostra_o_que_o_colega_do_setor_ja_pediu(self):
        resp = Resposta.objects.create(irp=self.irp, usuario=self.a, setor=self.lab, respondida_em=timezone.now())
        RespostaItem.objects.create(resposta=resp, item=self.item, quantidade=Decimal('7'), observacao='aulas')
        self.client.force_login(self.b)
        r = self.client.get(reverse('irp_responder', args=[self.irp.pk]))
        self.assertContains(r, 'já enviou as intenções')
        self.assertContains(r, 'Caneta azul')

    def test_departamento_responde(self):
        u = criar_usuario('docente', 'respondente', self.depto)
        self.assertEqual(u.perfil.setores_resposta(), [self.depto])


class HomologacaoRegrasTests(Base):
    def setUp(self):
        super().setUp()
        self.chefe = criar_usuario('chefe', 'aprovador_setor', self.depto)
        self.irp = irp_em('homologacao')
        self.item = Item.objects.create(irp=self.irp, numero=1, unidade='un', descricao='Caneta',
                                        preco_estimado=Decimal('2'))
        u = criar_usuario('r', 'respondente', self.lab)
        resp = Resposta.objects.create(irp=self.irp, usuario=u, setor=self.lab, respondida_em=timezone.now())
        RespostaItem.objects.create(resposta=resp, item=self.item, quantidade=Decimal('10'))

    def _hom(self, **dados):
        self.client.force_login(self.chefe)
        return self.client.post(reverse('homologar_setor', args=[self.irp.pk]), dados)

    def test_em_branco_aprova_o_intencionado(self):
        self._hom(status='homologada', **{f'qty_{self.item.pk}': ''})
        hi = HomologacaoSetorItem.objects.get(item=self.item)
        self.assertEqual(hi.quantidade_aprovada, Decimal('10'))

    def test_quantidade_negativa_recusada(self):
        self._hom(status='homologada', **{f'qty_{self.item.pk}': '-3'})
        self.assertEqual(HomologacaoSetor.objects.get(irp=self.irp).status, 'pendente')

    def test_fora_da_fase_recusada(self):
        self.irp.prazo = timezone.now() + timedelta(days=2)
        self.irp.save()
        self._hom(status='homologada', **{f'qty_{self.item.pk}': '5'})
        self.assertFalse(HomologacaoSetor.objects.filter(irp=self.irp, status='homologada').exists())

    def test_licitacao_ignora_grupo_que_rejeitou(self):
        self._hom(status='rejeitada')
        self.irp.prazo_homologacao = timezone.now() - timedelta(hours=1)
        self.irp.save()
        admin = criar_usuario('adm', 'admin', self.dc)
        self.client.force_login(admin)
        r = self.client.get(reverse('licitacao_detalhe', args=[self.irp.pk]))
        self.assertEqual(r.context['itens_data'][0]['total_qty'], 0)

    def test_laboratorio_sob_pos_graduacao_e_homologado_pela_direcao(self):
        ppg = Setor.objects.create(codigo='11.01.17.40', nome='PPG', tipo='coordenacao_pg', pai=self.ct)
        lab = Setor.objects.create(codigo='11.01.17.40.01', nome='Lab PPG', tipo='laboratorio', pai=ppg)
        self.assertEqual(raiz_homologacao(lab), self.dc)
        self.assertIn(lab, setores_do_grupo(self.dc))
        self.assertEqual(raiz_homologacao(self.lab), self.depto)


class ItensTravadosTests(Base):
    def test_item_com_intencao_nao_apaga_nem_muda_preco(self):
        irp = irp_em('respostas')
        item = Item.objects.create(irp=irp, numero=1, unidade='un', descricao='Caneta', preco_estimado=Decimal('2'))
        u = criar_usuario('r', 'respondente', self.lab)
        resp = Resposta.objects.create(irp=irp, usuario=u, setor=self.lab, respondida_em=timezone.now())
        RespostaItem.objects.create(resposta=resp, item=item, quantidade=Decimal('3'))
        gestor = criar_usuario('g', 'gestor_irp', self.dc)
        self.client.force_login(gestor)
        self.client.post(reverse('gestao_item_delete', args=[item.pk]))
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())
        self.client.post(reverse('gestao_item_apagar_lote', args=[irp.pk]), {'item_ids': [item.pk]})
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())


class FotoTests(TestCase):
    def test_arquivo_com_extensao_de_imagem_mas_sem_ser_imagem(self):
        from django import forms as djforms
        from core.forms import _validar_foto
        falsa = SimpleUploadedFile('foto.png', b'<?php echo 1; ?>' * 4)
        with self.assertRaises(djforms.ValidationError):
            _validar_foto(falsa)
        png = SimpleUploadedFile('foto.png', b'\x89PNG\r\n\x1a\n' + b'0' * 20)
        self.assertEqual(_validar_foto(png), png)


class PaginaInicialTests(Base):
    def test_raiz_e_login_levam_ao_menu_de_modulos(self):
        u = criar_usuario('resp', 'respondente', self.lab)
        r = self.client.post(reverse('login'), {'username': 'resp', 'password': 'Senha-Forte-123!'})
        self.assertRedirects(r, reverse('selecionar_modulo'))
        self.assertRedirects(self.client.get('/'), reverse('selecionar_modulo'))
        # quem só tem um módulo também vê o menu (não é mais redirecionado)
        self.assertEqual(self.client.get(reverse('selecionar_modulo')).status_code, 200)


class PdiPorExercicioTests(Base):
    """Cadastro do PDI no módulo de Gestão, com vigência por exercício."""

    def setUp(self):
        super().setUp()
        from orcamento.models import Pdi
        self.Pdi = Pdi
        self.fin = criar_usuario('fin', 'gestor_financeiro', self.dc)
        self.client.force_login(self.fin)

    def _novo(self, nome='PDI 2024–2028', ini=2024, fim=2028, **extra):
        return self.client.post(reverse('gestao_pdi_create'),
                                {'nome': nome, 'ano_inicio': ini, 'ano_fim': fim, **extra})

    def test_cria_pdi_e_bloqueia_exercicio_repetido(self):
        r = self._novo()
        pdi = self.Pdi.objects.get()
        self.assertRedirects(r, reverse('gestao_pdi_detail', args=[pdi.pk]))
        self.assertEqual(pdi.exercicios, [2024, 2025, 2026, 2027, 2028])
        r = self._novo('Outro', 2028, 2032)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'se sobrepõem')
        self.assertEqual(self.Pdi.objects.count(), 1)
        self.assertEqual(self.Pdi.do_exercicio(2026), pdi)
        self.assertIsNone(self.Pdi.do_exercicio(2030))

    def test_estrutura_com_metas_por_exercicio_e_copia(self):
        from orcamento.models import PdiIndicador, PdiMeta
        self._novo()
        pdi = self.Pdi.objects.get()
        self.client.post(reverse('gestao_pdi_perspectiva_create', args=[pdi.pk]),
                         {'nome': 'Eficiência Orçamentária', 'codigo': '', 'ordem': 1})
        persp = pdi.perspectivas.get()
        self.client.post(reverse('gestao_pdi_objetivo_create', args=[pdi.pk]),
                         {'perspectiva': persp.pk, 'codigo': 'OE.01', 'nome': 'Gestão eficiente', 'ordem': 1})
        obj = persp.objetivos.get()
        r = self.client.post(reverse('gestao_pdi_indicador_create', args=[pdi.pk]), {
            'objetivo': obj.pk, 'codigo': 'OE.01.I3', 'nome': 'Restos a pagar inscritos',
            'unidade_medida': '%', 'meta': 'Reduzir para 35%.',
            'meta_2024': '40%', 'meta_2025': '37,5%', 'meta_2026': '35%'})
        self.assertRedirects(r, reverse('gestao_pdi_detail', args=[pdi.pk]))
        ind = PdiIndicador.objects.get()
        self.assertEqual(PdiMeta.objects.get(indicador=ind, ano=2025).valor_previsto, Decimal('37.5'))
        self.assertEqual(ind.metas.count(), 3)
        r = self.client.get(reverse('gestao_pdi_detail', args=[pdi.pk]))
        self.assertContains(r, '37,5%')
        # Apagar a meta de um ano deixando o campo vazio
        self.client.post(reverse('gestao_pdi_indicador_edit', args=[ind.pk]), {
            'objetivo': obj.pk, 'codigo': 'OE.01.I3', 'nome': 'Restos a pagar inscritos',
            'unidade_medida': '%', 'meta': '', 'meta_2024': '40%', 'meta_2025': '', 'meta_2026': '35%'})
        self.assertEqual(ind.metas.count(), 2)
        # Novo PDI copiando a estrutura (sem as metas)
        self._novo('PDI 2029–2033', 2029, 2033, copiar_de=pdi.pk)
        novo = self.Pdi.objects.get(ano_inicio=2029)
        self.assertEqual(PdiIndicador.objects.filter(objetivo__perspectiva__pdi=novo).count(), 1)
        self.assertEqual(PdiMeta.objects.filter(indicador__objetivo__perspectiva__pdi=novo).count(), 0)

    def test_importa_planilha_com_colunas_de_exercicio(self):
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        from orcamento.models import PdiIndicador
        self._novo()
        pdi = self.Pdi.objects.get()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Perspectiva', 'Objetivo Estratégico', 'Indicador', 'Meta para o período', '2024', '2025', '2031'])
        ws.append(['Eficiência Orçamentária', 'OE.01 - Gestão eficiente', 'OE.01.I2 - Taxa de execução (TEO)',
                   'Atingir 100%.', '100%', '100%', '99%'])
        ws.append(['Eficiência Orçamentária', 'OE.02 - Captação externa', 'OE.02.I1 - Parcerias', '', 33, 36, ''])
        buf = io.BytesIO()
        wb.save(buf)
        arq = SimpleUploadedFile('pdi.xlsx', buf.getvalue())
        self.client.post(reverse('gestao_pdi_importar', args=[pdi.pk]), {'arquivo': arq})
        teo = PdiIndicador.objects.get(codigo='OE.01.I2')
        self.assertEqual(teo.nome, 'Taxa de execução (TEO)')
        self.assertEqual(teo.objetivo.codigo, 'OE.01')
        self.assertEqual(teo.meta, 'Atingir 100%.')
        self.assertEqual(sorted(teo.metas.values_list('ano', flat=True)), [2024, 2025])  # 2031 fora da vigência
        self.assertEqual(PdiIndicador.objects.get(codigo='OE.02.I1').metas.get(ano=2025).descricao, '36')
        # A planilha do PDI sai no mesmo formato
        r = self.client.get(reverse('gestao_pdi_planilha', args=[pdi.pk]))
        self.assertEqual(r.status_code, 200)
        ws2 = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertEqual(ws2.cell(1, 5).value, '2024')
        self.assertEqual(ws2.cell(2, 3).value, 'OE.01.I2 - Taxa de execução (TEO)')

    def test_exporta_planilha_e_reimporta_igual(self):
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        from orcamento import pdi_oficial
        self._novo()
        pdi = self.Pdi.objects.get()
        pdi_oficial.carregar({'perspectivas': [{'codigo': '', 'nome': 'Eficiência Orçamentária', 'objetivos': [
            {'codigo': 'OE.01', 'nome': 'Gestão eficiente', 'area': 'Orçamento', 'descricao': 'Executar bem.',
             'indicadores': [{'codigo': 'OE.01.I1', 'nome': 'TEO', 'meta': 'Atingir 100%.',
                              'metas': {'2024': '90%', '2026': '100%'}}]},
            {'codigo': 'OE.02', 'nome': 'Sem indicador ainda', 'indicadores': []}]}]}, pdi=pdi)
        r = self.client.get(reverse('gestao_pdi_detail', args=[pdi.pk]))
        self.assertContains(r, 'Exportar planilha')
        r = self.client.get(reverse('gestao_pdi_planilha', args=[pdi.pk]))
        self.assertEqual(r.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ['Itens', 'Sobre'])
        ws = wb['Itens']
        cab = [c.value for c in ws[1]]
        self.assertEqual(cab[:5], ['Perspectiva', 'Objetivo Estratégico', 'Indicador', 'Meta para o período', '2024'])
        self.assertEqual(cab[-2:], ['Área do objetivo', 'Descrição do objetivo'])
        self.assertEqual(ws.max_row, 3)  # um indicador e um objetivo sem indicador
        # Reimportada num PDI vazio, a planilha reproduz os itens
        self._novo('PDI 2029–2033', 2029, 2033)
        outro = self.Pdi.objects.get(ano_inicio=2029)
        outro.ano_inicio, outro.ano_fim = 2024, 2028
        self.Pdi.objects.filter(pk=pdi.pk).update(ano_inicio=2034, ano_fim=2038)
        outro.save()
        self.client.post(reverse('gestao_pdi_importar', args=[outro.pk]),
                         {'arquivo': SimpleUploadedFile('pdi.xlsx', r.content)})
        self.assertEqual(pdi_oficial.estrutura(outro)['perspectivas'], pdi_oficial.estrutura(pdi)['perspectivas'])

    def test_nao_apaga_pdi_com_despesa_vinculada(self):
        from orcamento.models import Despesa, PdiPerspectiva
        self._novo()
        pdi = self.Pdi.objects.get()
        persp = PdiPerspectiva.objects.create(pdi=pdi, nome='Eficiência Orçamentária')
        d = Despesa.objects.create(data_despesa=timezone.now().date(), discriminacao='Teste',
                                   quantidade=1, valor_unitario=10, valor_comprometido=10, natureza='Custeio',
                                   pdi_vinculos=[{'perspectiva_id': persp.pk, 'perspectiva_nome': persp.nome}])
        r = self.client.post(reverse('gestao_pdi_delete', args=[pdi.pk]), follow=True)
        self.assertContains(r, 'não pode ser apagado')
        self.assertTrue(self.Pdi.objects.exists())
        d.delete()
        self.client.post(reverse('gestao_pdi_delete', args=[pdi.pk]))
        self.assertFalse(self.Pdi.objects.exists())

    def test_formulario_de_despesa_recebe_os_pdis_por_vigencia(self):
        import json
        from orcamento.views import _contexto_despesa
        self._novo()
        self._novo('PDI 2019–2023', 2019, 2023)
        pdis = json.loads(_contexto_despesa(2025)['pdis_json'])
        self.assertEqual(sorted((p['ano_inicio'], p['ano_fim']) for p in pdis), [(2019, 2023), (2024, 2028)])

    def test_acesso_e_menu(self):
        r = self.client.get(reverse('gestao_pdi_list'))
        self.assertContains(r, reverse('gestao_pdi_create'))
        self.assertRedirects(self.client.get('/orcamento/pdi/'), reverse('gestao_pdi_list'))
        resp = criar_usuario('resp', 'respondente', self.lab)
        self.client.force_login(resp)
        self.assertRedirects(self.client.get(reverse('gestao_pdi_list')), reverse('selecionar_modulo'))

    def test_carga_do_documento_oficial(self):
        from orcamento import pdi_oficial
        dados = {'nome': 'PDI teste', 'ano_inicio': 2024, 'ano_fim': 2028, 'perspectivas': [
            {'nome': 'Eficiência Orçamentária', 'objetivos': [
                {'codigo': 'OE.01', 'nome': 'Gestão eficiente', 'indicadores': [
                    {'codigo': 'OE.01.I1', 'nome': 'TPO', 'metas': {'2024': '100%', '2030': '1'}}]}]}]}
        pdi, cont = pdi_oficial.carregar(dados)
        self.assertEqual(cont, {'perspectivas': 1, 'objetivos': 1, 'indicadores': 1, 'metas': 1})
        _, cont = pdi_oficial.carregar(dados, pdi=pdi)  # repetir não duplica
        self.assertEqual(sum(cont.values()), 0)
