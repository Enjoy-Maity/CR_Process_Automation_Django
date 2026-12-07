from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static

urlpatterns = [
    # Django's model CRUD admin lives under /admin/models/; /admin/ itself is
    # the custom operations dashboard (dashboard.urls: admin_dashboard_view).
    path('admin/models/', admin.site.urls),
    path('', include('dashboard.urls')),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
