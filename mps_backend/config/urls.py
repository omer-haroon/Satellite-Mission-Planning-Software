from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/assistant/", include("assistant.urls")),  # before "api/" so the prefix is matched first
    path("api/", include("telemetry.urls")),
]
