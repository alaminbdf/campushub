from django.contrib import admin
from apps.facilities.models import FacilityTicket, TicketTransition

admin.site.register(FacilityTicket)
admin.site.register(TicketTransition)
