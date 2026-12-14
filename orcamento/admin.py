from django import forms
from django.contrib import admin, messages
from .models import (
    Pdi, PdiPerspectiva, PdiObjetivoEstrategico, PdiIndicador, PdiMeta,
    RecursoOrcamentario, Transferencia, Despesa,
    SituacaoDespesa,
)


@admin.register(Pdi)
class PdiAdmin(admin.ModelAdmin):
    list_display = ['nome', 'ano_inicio', 'ano_fim']


@admin.register(PdiPerspectiva)
class PdiPerspectivaAdmin(admin.ModelAdmin):
    list_display = ['codigo', 'nome', 'pdi', 'ordem']
    list_filter = ['pdi']
    search_fields = ['nome', 'codigo']


@admin.register(PdiObjetivoEstrategico)
class PdiObjetivoAdmin(admin.ModelAdmin):
    list_display = ['codigo', 'nome', 'perspectiva', 'ordem']
    list_filter = ['perspectiva__pdi', 'perspectiva']
    search_fields = ['nome', 'codigo']


@admin.register(PdiIndicador)
class PdiIndicadorAdmin(admin.ModelAdmin):
    list_display = ['codigo', 'nome', 'objetivo', 'unidade_medida']
    list_filter = ['objetivo__perspectiva__pdi', 'objetivo__perspectiva']
    search_fields = ['nome', 'codigo']


@admin.register(RecursoOrcamentario)
class RecursoOrcamentarioAdmin(admin.ModelAdmin):
    list_display = ['ano_fiscal', 'setor', 'origem_recurso', 'natureza', 'rubrica', 'valor_orcamentario']
    list_filter = ['ano_fiscal', 'natureza', 'rubrica']
    search_fields = ['origem_recurso', 'setor__nome']
    raw_id_fields = ['setor']


class TransferenciaAdminForm(forms.ModelForm):
    class Meta:
        model = Transferencia
        fields = '__all__'

    def clean(self):
        cleaned = super().clean()
        inst = self.instance
        if inst.pk:
            erro = inst.erro_saldo_destino(
                novo_destino=cleaned.get('destino'),
                novo_valor=cleaned.get('valor'),
                novo_status=cleaned.get('status'),
            )
            if erro:
                raise forms.ValidationError(f'Alteração bloqueada. {erro}')
        return cleaned


@admin.register(Transferencia)
class TransferenciaAdmin(admin.ModelAdmin):
    form = TransferenciaAdminForm
    list_display = ['data', 'origem', 'destino', 'valor', 'status']
    list_filter = ['status']

    def has_delete_permission(self, request, obj=None):
        # Excluir uma transferência realizada estorna o valor do destino: bloqueia
        # quando o destino já gastou o que recebeu (ficaria com saldo negativo).
        if obj is not None and obj.erro_saldo_destino():
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        # Acumula o estorno por destino: várias exclusões juntas podem negativar
        # um destino mesmo que cada uma, isolada, não negative.
        bloqueadas, estorno = [], {}
        for t in queryset.select_related('destino').order_by('pk'):
            if t.status != 'realizada':
                continue
            acumulado = estorno.get(t.destino_id, 0) + t.valor
            if t.destino.saldo_atual - acumulado < 0:
                bloqueadas.append(t)
            else:
                estorno[t.destino_id] = acumulado
        if bloqueadas:
            self.message_user(
                request,
                f'{len(bloqueadas)} transferência(s) não excluída(s): o destino ficaria com saldo '
                f'negativo ({", ".join(f"#{t.pk}" for t in bloqueadas[:10])}).',
                level=messages.ERROR,
            )
            queryset = queryset.exclude(pk__in=[t.pk for t in bloqueadas])
        super().delete_queryset(request, queryset)


@admin.register(Despesa)
class DespesaAdmin(admin.ModelAdmin):
    list_display = ['data_despesa', 'discriminacao', 'setor', 'valor_comprometido', 'situacao', 'nota_empenho']
    list_filter = ['situacao', 'natureza', 'rubrica']
    search_fields = ['discriminacao', 'nota_empenho', 'requisicao']
    raw_id_fields = ['setor', 'recurso']


@admin.register(SituacaoDespesa)
class SituacaoDespesaAdmin(admin.ModelAdmin):
    list_display = ['nome', 'chave', 'ordem', 'ativo', 'impacta_saldo', 'badge']
    list_filter = ['ativo', 'impacta_saldo']
    search_fields = ['nome', 'chave']
