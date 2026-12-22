import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0061_mandatory_auto_save'),
    ]

    operations = [
        migrations.AddField(
            model_name='companyaccount',
            name='can_delete_plans',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='maintenancenotification',
            name='created_at',
            field=models.DateTimeField(db_index=True, default=django.utils.timezone.now),
        ),
        migrations.AddField(
            model_name='userprofile',
            name='can_delete_plans',
            field=models.BooleanField(default=False),
        ),
    ]
