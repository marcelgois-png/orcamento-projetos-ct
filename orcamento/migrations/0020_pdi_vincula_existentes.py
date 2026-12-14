"""Liga ao PDI 2024–2028 as perspectivas cadastradas antes de o PDI ter vigência,
remove metas repetidas (mesmo indicador e ano) e torna o PDI obrigatório."""
import django.db.models.deletion
from django.db import migrations, models


def vincular(apps, schema_editor):
    Pdi = apps.get_model('orcamento', 'Pdi')
    Perspectiva = apps.get_model('orcamento', 'PdiPerspectiva')
    PdiMeta = apps.get_model('orcamento', 'PdiMeta')
    soltas = Perspectiva.objects.filter(pdi__isnull=True)
    if soltas.exists():
        pdi = (Pdi.objects.filter(ano_inicio__lte=2024, ano_fim__gte=2024).first()
               or Pdi.objects.create(nome='PDI UFPB 2024–2028', ano_inicio=2024, ano_fim=2028,
                                     observacoes='Criado automaticamente com o cadastro anterior '
                                                 'à vigência por exercício.'))
        soltas.update(pdi=pdi)
    vistos = set()
    for meta in PdiMeta.objects.order_by('indicador_id', 'ano', '-pk'):
        chave = (meta.indicador_id, meta.ano)
        if chave in vistos:
            meta.delete()
        else:
            vistos.add(chave)


class Migration(migrations.Migration):

    dependencies = [
        ('orcamento', '0019_pdi_por_exercicio'),
    ]

    operations = [
        migrations.RunPython(vincular, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='pdiperspectiva',
            name='pdi',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                    related_name='perspectivas', to='orcamento.pdi', verbose_name='PDI'),
        ),
        migrations.AlterUniqueTogether(
            name='pdimeta',
            unique_together={('indicador', 'ano')},
        ),
    ]
