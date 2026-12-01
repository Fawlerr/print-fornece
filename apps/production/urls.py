from django.urls import path

from . import views

app_name = "production"
urlpatterns = [
    path("", views.KanbanView.as_view(), name="kanban"),
    path("<int:pk>/", views.OrderDetailView.as_view(), name="detail"),
    path("<int:pk>/stage/", views.move_stage, name="move_stage"),
    path("<int:pk>/notes/", views.add_note, name="add_note"),
    path("<int:pk>/attachments/add/", views.add_attachment, name="add_attachment"),
    path("<int:pk>/attachments/<int:attachment_pk>/remove/", views.remove_attachment, name="remove_attachment"),
    path("<int:pk>/finalize/", views.finalize, name="finalize"),
    path("<int:pk>/cancel/", views.cancel, name="cancel"),
    path("<int:pk>/restore/", views.restore, name="restore"),
    path("<int:pk>/mark-notified/", views.mark_whatsapp_notified, name="mark_whatsapp_notified"),
    path("<int:pk>/notify-ready/", views.notify_ready, name="notify_ready"),
    path("<int:pk>/notify-ready/manual/", views.mark_ready_notified_manual, name="mark_ready_notified_manual"),
    path("updates/", views.kanban_updates, name="kanban_updates"),
]

