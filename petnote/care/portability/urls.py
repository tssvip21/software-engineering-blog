from django.urls import path

from . import views

urlpatterns = [
    path("rooms/<uuid:room_id>/data/", views.data_page, name="data_portability"),
    path("rooms/<uuid:room_id>/data/records.csv", views.csv_file, name="data_csv"),
    path("rooms/<uuid:room_id>/data/backup.json", views.backup_file, name="data_backup"),
    path("data/restore/", views.restore_file, name="data_restore"),
    path("rooms/<uuid:room_id>/records/<uuid:activity_id>/recover/", views.recover_record, name="record_recover"),
]
