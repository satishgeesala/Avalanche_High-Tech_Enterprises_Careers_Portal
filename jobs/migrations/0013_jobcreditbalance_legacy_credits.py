
from django.db import migrations, models


def copy_existing_balances_to_legacy(apps, schema_editor):
    JobCreditBalance = apps.get_model('jobs', 'JobCreditBalance')

    JobCreditBalance.objects.all().update(
        legacy_credits=models.F('available_credits')
    )


class Migration(migrations.Migration):

    dependencies = [
        ('jobs', '0012_payment_credit_tracking_enabled'),
    ]

    operations = [
        migrations.AddField(
            model_name='jobcreditbalance',
            name='legacy_credits',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.RunPython(
            copy_existing_balances_to_legacy,
            migrations.RunPython.noop,
        ),
    ]
