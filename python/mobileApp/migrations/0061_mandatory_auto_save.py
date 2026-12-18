from django.db import migrations, models


def enable_mandatory_auto_save(apps, schema_editor):
    PdfPlan = apps.get_model('mobileApp', 'PdfPlan')
    Plan = apps.get_model('mobileApp', 'Plan')
    LivePlanState = apps.get_model('mobileApp', 'LivePlanState')
    SavedProject = apps.get_model('mobileApp', 'SavedProject')

    for model, fk_name, has_cloud in (
        (PdfPlan, 'pdf_plan_id', True),
        (Plan, 'cad_plan_id', False),
    ):
        model.objects.filter(draft_of__isnull=False).delete()
        model.objects.filter(draft_of__isnull=True, auto_save=False).update(auto_save=True)

        published = list(model.objects.filter(draft_of__isnull=True))
        existing_live = set(
            LivePlanState.objects.filter(**{f'{fk_name}__isnull': False}).values_list(fk_name, flat=True)
        )
        existing_saved = set(
            SavedProject.objects.filter(**{f'{fk_name}__isnull': False}).values_list(fk_name, flat=True)
        )

        missing_live = [
            LivePlanState(**{fk_name: plan.pk, 'revision': 1, 'archived_revision': 1})
            for plan in published if plan.pk not in existing_live
        ]
        if missing_live:
            LivePlanState.objects.bulk_create(missing_live, ignore_conflicts=True)

        missing_saved = [
            SavedProject(
                **{
                    fk_name: plan.pk,
                    'name': plan.name,
                    'content': '',
                    'saved_by_id': plan.imported_by_id,
                    'cloud_status': 'synced' if (has_cloud and getattr(plan, 'cloud_origin', '')) else 'local',
                }
            )
            for plan in published if plan.pk not in existing_saved
        ]
        if missing_saved:
            SavedProject.objects.bulk_create(missing_saved, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0060_spare_parts_inventory'),
    ]

    operations = [
        migrations.AlterField(
            model_name='plan',
            name='auto_save',
            field=models.BooleanField(default=True),
        ),
        migrations.AlterField(
            model_name='pdfplan',
            name='auto_save',
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(enable_mandatory_auto_save, migrations.RunPython.noop),
    ]
