from django.urls import path
from . import views

urlpatterns = [path("", views.index), path("api/status/", views.status), path("api/reports/", views.reports), path("api/batches/", views.batches),
               path("api/bulk-lookups/", views.bulk_lookups),
               path("api/exchange-rates/", views.exchange_rates),
               path("work-check/", views.report_page, {"mode": "work-check"}),
               path("dashboard/", views.report_page, {"mode": "dashboard"}),
               path("api/batches/<uuid:pk>/", views.batch_detail),
               path("api/batches/<uuid:pk>/invoice-references/", views.batch_invoice_references),
               path("api/batches/<uuid:pk>/product-image/<path:order_id>/", views.batch_product_image),
               path("api/batches/<uuid:pk>/<str:action>/", views.batch_action)]
