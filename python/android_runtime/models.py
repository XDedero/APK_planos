from django.db import models
from uuid import uuid4

class PendingOperationQuerySet(models.QuerySet):
    def publishable(self):
        # Earlier APKs queued catalog writes without a mobile publication endpoint.
        return self.exclude(kind='catalog')


class PendingOperation(models.Model):
    objects = PendingOperationQuerySet.as_manager()
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    entity = models.CharField(max_length=160)
    kind = models.CharField(max_length=30)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    attempts = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=20, default='pending')
    error = models.CharField(max_length=240, blank=True)
    class Meta:
        ordering = ['created_at']

class RemoteReference(models.Model):
    project_key = models.CharField(max_length=128, primary_key=True)
    revision = models.CharField(max_length=192, blank=True)
    metadata = models.JSONField(default=dict)
