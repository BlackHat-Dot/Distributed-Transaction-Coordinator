from django.conf import settings
from django.urls import path
from inventory.views import (
    event_list,
    seat_list,
    seat_pricing,
    reserve_seat,
    confirm_seat,
    release_seat,
    check_reservation,
    reset_seats,
    sweep_expired_holds,
    health_check,
    ready_check,
    get_session_token,
)

urlpatterns = [
    # Provides browser session identity and event/seat catalog reads.
    path('session/', get_session_token),
    path('seats/session/', get_session_token),
    path('events/', event_list),
    path('seats/', seat_list),
    path('seats/pricing/', seat_pricing),
    # Routes the hold, confirmation, release, and reservation-status operations.
    path('seats/reserve/', reserve_seat),
    path('seats/confirm/', confirm_seat),
    path('seats/release/', release_seat),
    path('seats/check/', check_reservation),
    path('seats/sweep-expired/', sweep_expired_holds),
    path('seats/reset/', reset_seats),
    path('reserve/check/', check_reservation),
    # Separates liveness checks from readiness checks that include dependency availability.
    path('health/', health_check),
    path('ready/', ready_check),
]

# Keeps Django's admin interface and static asset serving out of deployments where DEBUG is disabled.
if settings.DEBUG:
    from django.contrib import admin
    from django.contrib.staticfiles.urls import staticfiles_urlpatterns
    urlpatterns.insert(0, path('admin/', admin.site.urls))
    urlpatterns += staticfiles_urlpatterns()
