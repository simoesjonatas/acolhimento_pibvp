from django.db import migrations, models


class Migration(migrations.Migration):
    """Indices e a restricao de telefone unico (separado do preenchimento das chaves)."""

    dependencies = [
        ('acolhimento', '0038_telefone_chave'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='primeirocontato',
            index=models.Index(fields=['status'], name='pessoa_status_idx'),
        ),
        migrations.AddIndex(
            model_name='primeirocontato',
            index=models.Index(fields=['-criado_em'], name='pessoa_criado_idx'),
        ),
        migrations.AddConstraint(
            model_name='primeirocontato',
            constraint=models.UniqueConstraint(condition=models.Q(('telefone_chave', ''), _negated=True), fields=('telefone_chave',), name='pessoa_telefone_unico', violation_error_message='Este número de WhatsApp já está cadastrado.'),
        ),
    ]
