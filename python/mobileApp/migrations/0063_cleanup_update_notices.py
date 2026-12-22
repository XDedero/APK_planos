# Split data cleanup from schema migration 0062 so PostgreSQL creates the
# deferred created_at index without pending trigger events on DELETE.
from django.db import migrations


def cleanup_legacy_update_notices(apps, schema_editor):
    MaintenanceNotification = apps.get_model('mobileApp', 'MaintenanceNotification')
    MaintenanceNotification.objects.filter(kind='update').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0062_delete_plan_permission_and_notification_ttl'),
    ]

    operations = [
        migrations.RunPython(cleanup_legacy_update_notices, migrations.RunPython.noop),
    ]
