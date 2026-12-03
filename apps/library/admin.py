from django.contrib import admin
from apps.library.models import (
    AttendeeSessionAllocation,
    BookingPolicy,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
    SeatClosure,
)

admin.site.register(LibraryZone)
admin.site.register(LibrarySeat)
admin.site.register(LibrarySession)
admin.site.register(SeatClosure)
admin.site.register(BookingPolicy)
admin.site.register(Reservation)
admin.site.register(AttendeeSessionAllocation)
