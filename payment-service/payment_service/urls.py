from django.conf import settings
from django.urls import path
from payments.views import charge_payment, payment_check, refund_payment, void_payment, health_check

urlpatterns = [
    # Exposes liveness independently from payment mutation endpoints.
    path('health/', health_check),
    # Routes internal charge, status-check, refund, and void operations.
    path("payments/charge/", charge_payment),
    path('payments/check/', payment_check),
    path('payments/refund/', refund_payment),
    path('payments/void/', void_payment),
]

# Keeps Django's admin interface and static asset serving out of deployments where DEBUG is disabled.
if settings.DEBUG:
    from django.contrib import admin
    from django.contrib.staticfiles.urls import staticfiles_urlpatterns
    urlpatterns.insert(0, path('admin/', admin.site.urls))
    urlpatterns += staticfiles_urlpatterns()
