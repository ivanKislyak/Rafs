from datetime import timedelta

from celery import shared_task
from django.utils import timezone
from datetime import timedelta
from .models import Notification


@shared_task(ignore_result=True)
def cleanup_read_notifications(days=90):
    cutoff = timezone.now() - timedelta(days=days)
    return Notification.objects.filter(is_read=True, created_at__lt=cutoff).delete()[0]
