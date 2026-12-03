from django.contrib import admin
from apps.forecasting.models import ForecastPrediction, ForecastRun

admin.site.register(ForecastRun)
admin.site.register(ForecastPrediction)
