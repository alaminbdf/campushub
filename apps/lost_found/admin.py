from django.contrib import admin
from apps.lost_found.models import (
    ItemHandover,
    LostFoundReport,
    LostFoundTransition,
    OwnershipClaim,
    PotentialMatch,
)

admin.site.register(LostFoundReport)
admin.site.register(PotentialMatch)
admin.site.register(OwnershipClaim)
admin.site.register(ItemHandover)
admin.site.register(LostFoundTransition)
