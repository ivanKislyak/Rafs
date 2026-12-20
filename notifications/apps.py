from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class NotificationsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'notifications'
    verbose_name = _("Notifications")

    def ready(self):
        from . import signals  # noqa: F401 – importing the module registers its signal receivers
