"""
URL configuration for Online_Store project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path

from .media_views import serve_media

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("landing_page.urls")),
    path("accounts/", include("allauth.urls")),
    path("users/", include("users.urls")),
    path("products/", include("products.urls")),
    path("notifications/", include("notifications.urls")),
    path("orders/", include("orders.urls")),
    path("shopper/", include("shopper_interface.urls")),
    path("merchant/", include("merchant_interface.urls")),
    path("chat/", include("chat.urls")),
    path("fulfillment/", include("fulfillment.urls")),
     path("delivery/", include("delivery.urls")),
    path("warehouse/", include("warehouse.urls")),
    path("payments/", include("payments.urls")),
    path("returns/", include("returns.urls")),
]

# Serve media in development *and* production (32). Static files are served
# by WhiteNoiseMiddleware in production. Chat attachments under chat/direct/
# and chat/announcements/ are refused here and only served by the
# permission-checked download views in chat/urls.py.
_media_prefix = (settings.MEDIA_URL or "/media/").strip("/") or "media"
urlpatterns += [
    re_path(rf"^{_media_prefix}/(?P<path>.*)$", serve_media, name="serve_media"),
]