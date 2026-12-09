from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('mobileApp', '0055_defect_repair_assignments')]

    operations = [
        migrations.AlterField(
            model_name='maintenancenotification',
            name='kind',
            field=models.CharField(max_length=9, choices=[
                ('alert', 'Mantención vencida'),
                ('reminder', 'Mantención próxima'),
                ('reply', 'Mensaje de administración'),
                ('general', 'Notificación general'),
                ('retry', 'Mantención por completar'),
                ('confirmed', 'Mantención confirmada'),
                ('review', 'Mantención realizada'),
                ('defect', 'Desperfecto de mantención'),
                ('repair', 'Arreglo asignado'),
                ('inspect', 'Arreglo por validar'),
                ('update', 'Nueva actualización disponible'),
            ]),
        ),
    ]
