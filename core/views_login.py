"""Tela de login com o resumo dos painéis públicos (IRP e Execução Orçamentária)."""
from decimal import Decimal

from django.contrib.auth import views as auth_views
from django.core.cache import cache
from django.db.models import DecimalField, F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .autenticacao import LoginForm
from .models import IRP, Resposta, RespostaItem

CHAVE_CACHE = 'login:resumo-paineis'


def resumo_paineis():
    """Números já públicos nos dois painéis, guardados por 5 minutos para o login abrir rápido."""
    resumo = cache.get(CHAVE_CACHE)
    if resumo is not None:
        return resumo
    agora = timezone.now()
    ano = agora.year

    abertas = list(IRP.objects.filter(liberada=True, prazo__gt=agora).order_by('prazo')[:3])
    irps_ano = IRP.objects.filter(liberada=True, criada_em__year=ano)
    em_homologacao = sum(1 for irp in IRP.precarregar_fases(
        IRP.objects.filter(liberada=True, prazo__lte=agora).order_by('-prazo')[:30])
        if irp.fase_atual == 'homologacao')
    enviadas = Resposta.objects.filter(irp__in=irps_ano, respondida_em__isnull=False)
    valor = RespostaItem.objects.filter(
        resposta__in=enviadas, quantidade__gt=0,
    ).aggregate(t=Coalesce(Sum(F('quantidade') * F('item__preco_estimado'),
                               output_field=DecimalField(max_digits=18, decimal_places=2)),
                           Decimal('0')))['t']
    irp = {
        'abertas': [{'titulo': i.titulo, 'prazo': i.prazo} for i in abertas],
        'n_abertas': IRP.objects.filter(liberada=True, prazo__gt=agora).count(),
        'em_homologacao': em_homologacao,
        'setores': enviadas.values('setor').distinct().count(),
        'valor': valor,
        'ano': ano,
    }

    orc = None
    try:
        from orcamento.models import RecursoOrcamentario
        from orcamento.views import _totais_recursos
        anos = RecursoOrcamentario.objects.values_list('ano_fiscal', flat=True)
        ano_orc = ano if ano in set(anos) else (max(anos) if anos else None)
        if ano_orc:
            t = _totais_recursos(list(RecursoOrcamentario.objects.filter(ano_fiscal=ano_orc)))
            pct = int(round(100 * t['comprometido'] / t['orcado'])) if t['orcado'] else 0
            orc = {'ano': ano_orc, 'orcado': t['orcado'], 'comprometido': t['comprometido'],
                   'saldo': t['saldo'], 'pct': max(0, min(pct, 100)), 'pct_real': pct}
    except Exception:  # noqa: BLE001 — o login nunca deve cair por causa do resumo
        orc = None

    resumo = {'irp': irp, 'orc': orc}
    cache.set(CHAVE_CACHE, resumo, 300)
    return resumo


class LoginCTView(auth_views.LoginView):
    template_name = 'registration/login.html'
    authentication_form = LoginForm

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        try:
            ctx['paineis'] = resumo_paineis()
        except Exception:  # noqa: BLE001
            ctx['paineis'] = None
        return ctx
