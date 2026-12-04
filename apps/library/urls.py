from django.urls import path
from apps.library import views

app_name = "library"

urlpatterns = [
    path("", views.index_view, name="index"),
    path("my-bookings/", views.my_bookings_view, name="my_bookings"),
    path("operations/", views.operations_view, name="operations"),
    path("book/individual/", views.book_individual_view, name="book_individual"),
    path("book/group/", views.book_group_view, name="book_group"),
    path("invite/<uuid:reservation_id>/respond/", views.respond_invite_view, name="respond_invite"),
    path("reservation/<uuid:reservation_id>/modify/", views.modify_reservation_view, name="modify"),
    path("reservation/<uuid:reservation_id>/cancel/", views.cancel_reservation_view, name="cancel"),
    path("allocation/<uuid:allocation_id>/checkin/", views.checkin_view, name="checkin"),
    path("ops/identify-noshows/", views.identify_noshows_view, name="identify_noshows"),
    path("ops/release-noshows/", views.release_noshows_view, name="release_noshows"),
    path("ops/allocation/<uuid:allocation_id>/hold/", views.toggle_hold_exception_view, name="toggle_hold"),
    path("ops/close-seat/", views.close_seat_view, name="close_seat"),
    path("ops/reopen-seat/<int:closure_id>/", views.reopen_seat_view, name="reopen_seat"),
    path("ops/zone-closure/", views.toggle_zone_closure_view, name="zone_closure"),
    path("ops/supervisor-override/", views.supervisor_override_view, name="supervisor_override"),
]
