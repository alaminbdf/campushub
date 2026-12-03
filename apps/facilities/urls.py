from django.urls import path
from apps.facilities import views

app_name = "facilities"

urlpatterns = [
    path("", views.index_view, name="index"),
    path("submit/", views.submit_ticket_view, name="submit_ticket"),
    path("<uuid:ticket_id>/update/", views.update_ticket_view, name="update_ticket"),
    path("<uuid:ticket_id>/assignment/", views.respond_assignment_view, name="respond_assignment"),
    path("<uuid:ticket_id>/attachment/", views.download_ticket_attachment_view, name="ticket_attachment"),
    path("transition/<int:transition_id>/attachment/", views.download_transition_attachment_view, name="transition_attachment"),
]
