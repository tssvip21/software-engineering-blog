from django.urls import path

from care.views import crosspet

urlpatterns = [
    path("spaces/today/", crosspet.overview, name="crosspet_today"),
    path("spaces/today/state/", crosspet.overview_state, name="crosspet_state"),
    path("rooms/<uuid:room_id>/notices/preferences/", crosspet.preferences, name="notice_preferences"),
    path("rooms/<uuid:room_id>/notices/<slug:kind>/<uuid:pk>/", crosspet.open_notice, name="open_notice"),
]
