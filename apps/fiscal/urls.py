from django.urls import path

from . import views

app_name = "fiscal"
urlpatterns = [
    path("pedido/<int:order_pk>/previa/", views.preview_view, name="preview"),
    path("pedido/<int:order_pk>/emitir/", views.emit_view, name="emit"),
    path("<int:pk>/tentar-de-novo/", views.retry_view, name="retry"),
    path("<int:pk>/consultar/", views.refresh_view, name="refresh"),
    path("<int:pk>/cancelar/", views.cancel_view, name="cancel"),
    path("<int:pk>/enviar-cliente/", views.send_client_view, name="send_client"),
    path("<int:pk>/pdf/", views.download_view, {"kind": "pdf"}, name="pdf"),
    path("<int:pk>/xml/", views.download_view, {"kind": "xml"}, name="xml"),
    path("publico/<uuid:token>/", views.public_pdf_view, name="public_pdf"),
    path("certificado/", views.certificate_view, name="certificate"),
]
