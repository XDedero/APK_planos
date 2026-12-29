"""Stage private Drive photos before attaching them to a submitted repair."""
from datetime import timedelta
import logging

from django.db import transaction
from django.utils import timezone

from .maintenance_storage import EvidenceDrive, EvidenceUnavailable, InvalidEvidenceId
from .models import RepairEvidence


def stage_evidence(images):
    if not images:
        return []
    drive = EvidenceDrive()
    ids = drive.reserve(len(images))
    expires = timezone.now() + timedelta(hours=1)
    photos = RepairEvidence.objects.bulk_create([
        RepairEvidence(drive_id=file_id, maintenance=maintenance, cleanup_after=expires)
        for file_id, (maintenance, _) in zip(ids, images, strict=True)
    ])
    try:
        for photo, (_, image) in zip(photos, images, strict=True):
            drive.upload(photo.drive_id, image)
    except EvidenceUnavailable:
        RepairEvidence.objects.filter(pk__in=[photo.pk for photo in photos]).update(cleanup_after=timezone.now())
        raise
    return [photo.pk for photo in photos]


def release_evidence(task):
    task.photos.update(repair=None, cleanup_after=timezone.now())


def cleanup_repair_evidence():
    expired = RepairEvidence.objects.filter(repair__isnull=True, cleanup_after__lte=timezone.now())
    ids = list(expired.order_by('cleanup_after').values_list('pk', flat=True)[:20])
    if not ids:
        return
    try:
        drive = EvidenceDrive()
        for pk in ids:
            with transaction.atomic():
                photo = expired.select_for_update().filter(pk=pk).first()
                if not photo:
                    continue
                try:
                    drive.delete(photo.drive_id)
                except InvalidEvidenceId:
                    logging.getLogger(__name__).warning('Se descartó una referencia inválida de evidencia temporal (%s).', pk)
                photo.delete()
    except EvidenceUnavailable:
        logging.getLogger(__name__).warning('Se reintentará eliminar la evidencia temporal del arreglo.')
