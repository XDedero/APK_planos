from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0057_project_sync_receipt'),
    ]

    operations = [
        migrations.AlterField(
            model_name='motor',
            name='name',
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AlterField(
            model_name='planeditgrant',
            name='level',
            field=models.CharField(
                choices=[('add', 'Solo agregar'), ('sector', 'Solo en sector'), ('full', 'Edición total')],
                default='add',
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name='planeditgrant',
            name='sector_id',
            field=models.CharField(blank=True, default='', max_length=36),
        ),
    ]
