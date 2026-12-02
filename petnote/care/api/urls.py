"""Stable names and paths used by same-origin PetNote clients."""
from django.urls import re_path

from . import members, records, rooms, routines, session, statistics, supplies, today
from .common import error

app_name = "api_v1"


def missing(request):
    return error(404, "not_found", "요청한 주소를 찾을 수 없어요.")


urlpatterns = [
    *session.urlpatterns, *rooms.urlpatterns, *members.urlpatterns, *today.urlpatterns,
    *records.urlpatterns, *routines.urlpatterns, *supplies.urlpatterns, *statistics.urlpatterns,
    re_path(r"^.*$", missing),
]
