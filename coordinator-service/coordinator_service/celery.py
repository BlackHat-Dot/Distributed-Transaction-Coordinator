import os

from celery import Celery

# Selects Coordinator's Django settings before Celery imports tasks or reads project configuration.
os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE",
    "coordinator_service.settings",
)

# Creates the worker application used by Coordinator's asynchronous jobs.
app = Celery("coordinator")

# Loads settings prefixed with CELERY_ from the configured Django settings module.
app.config_from_object(
    "django.conf:settings",
    namespace="CELERY",
)

# Discovers task modules in installed Django apps without maintaining a separate task list.
app.autodiscover_tasks()