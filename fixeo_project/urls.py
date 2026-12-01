from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from usuario.jwt_views import SlidingTokenRefreshView
from suscripciones.urls import planes_urlpatterns, suscripciones_urlpatterns
from fixeo_project.admin_views import AdminEstadisticasView, AdminEstadisticasTrabajosView
from whatsapp.chat_test_views import chat_test_page, chat_test_api


urlpatterns = [
    path('admin/', admin.site.urls),
    # TEMPORAL: chat web para probar el agente de DeepSeek (fuera de /api/ a
    # propósito, para que el StandardizedResponseMiddleware no envuelva el JSON).
    path('chat-test/', chat_test_page, name='chat-test'),
    path('chat-test/mensaje/', chat_test_api, name='chat-test-mensaje'),
    path('api/usuarios/', include('usuario.urls')),
    path('api/roles/', include('rol.urls')),
    path('api/profesiones/', include('profesion.urls')),
    path('api/rubros/', include('rubro.urls')),
    path('api/disponibilidades/', include('disponibilidad.urls')),
    path('api/usuario-profesiones/', include('usuario_profesion.urls')),
    path('api/usuario-localizaciones/', include('usuario_localizacion.urls')),
    path('api/localizaciones/', include('localizacion.urls')),
    path('api/empresas/', include('empresas.urls')),
    path('api/', include('carritos.urls')),
    path('api/horarios/', include('horarios.urls')),
    path('api/trabajos/', include('trabajos.urls')),
    path('api/mensajeria/', include('mensajeria.urls')),
    path('api/notificaciones/', include('notificaciones.urls')),
    path('api/avisos/', include('publicidades.urls')),
    path('api/recursos/', include('recursos.urls')),
    path('api/servicios/', include('servicios.urls')),
    path('api/pagos/', include('pagos.urls')),
    path('api/whatsapp/', include('whatsapp.urls')),
    path('api/token/refresh/', SlidingTokenRefreshView.as_view(), name='token_refresh'),
    path('api/planes/', include(planes_urlpatterns)),
    path('api/suscripciones/', include(suscripciones_urlpatterns)),
    # Alias sin /api/ para Server Notifications de App Store / Google
    # (si en App Store Connect quedó cargada la URL sin prefijo).
    path('suscripciones/', include(suscripciones_urlpatterns)),
    path('api/survey/', include('survey.urls')),
    path('api/moderacion/', include('moderacion.urls')),
    path('api/cupones/', include('cupones.urls')),
    path('api/admin/estadisticas/', AdminEstadisticasView.as_view(), name='admin-estadisticas'),
    path(
        'api/admin/estadisticas/trabajos/',
        AdminEstadisticasTrabajosView.as_view(),
        name='admin-estadisticas-trabajos',
    ),
]


if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

