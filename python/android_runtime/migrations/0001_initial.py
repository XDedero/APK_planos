from django.db import migrations, models
import uuid

class Migration(migrations.Migration):
    dependencies = [('mobileApp','0042_drive_storage_accounts')]
    operations = [
        migrations.CreateModel(name='PendingOperation', fields=[('id',models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False,serialize=False)),('entity',models.CharField(max_length=160)),('kind',models.CharField(max_length=30)),('payload',models.JSONField()),('created_at',models.DateTimeField(auto_now_add=True)),('attempts',models.PositiveIntegerField(default=0)),('state',models.CharField(max_length=20,default='pending')),('error',models.CharField(max_length=240,blank=True))],options={'ordering':['created_at']}),
        migrations.CreateModel(name='RemoteReference',fields=[('project_key',models.CharField(max_length=128,primary_key=True,serialize=False)),('revision',models.CharField(max_length=192,blank=True)),('metadata',models.JSONField(default=dict))]),
    ]
