from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from ledger import receiving, views

urlpatterns = [path("admin/", admin.site.urls), path("health/", views.health),
               path("receiving/", receiving.dashboard),
               path("receiving/ready/", receiving.ready),
               path("receiving/api/chrome/", receiving.chrome_api),
               path("receiving/api/photos/", receiving.photos_api),
               path("receiving/api/orders/", receiving.orders_api),
               path("receiving/api/orders/<str:number>/", receiving.orders_api),
               path("receiving/api/orders/<str:number>/review/", receiving.review_api),
               path("receiving/api/orders/<str:number>/approve/", receiving.approve_api),
               path("login/", views.sign_in), path("logout/", views.sign_out),
               path("account/password/", auth_views.PasswordChangeView.as_view(template_name="password.html", success_url="/")),
               path("bl-cost/", include("ledger.urls")), path("", include("ledger.urls"))]
