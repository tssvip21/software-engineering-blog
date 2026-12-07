from django.urls import path

from care.views import accounts

urlpatterns = [
    path("", accounts.manage, name="account_manage"),
    path("close/", accounts.close, name="account_close"),
    path("rooms/<uuid:room_id>/restore/", accounts.restore, name="account_restore"),
    path("rooms/<uuid:room_id>/transfer/<uuid:target_id>/", accounts.transfer, name="account_transfer"),
]
