from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('mobileApp', '0056_android_update_notice')]

    operations = [
        migrations.CreateModel(
            name='ProjectSyncReceipt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('token', models.UUIDField()),
                ('kind', models.CharField(blank=True, max_length=3)),
                ('plan_id', models.PositiveBigIntegerField(null=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('user', 'token'), name='unique_project_sync_token')]},
        ),
    ]
