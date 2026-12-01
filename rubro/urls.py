from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import AdminRubroOrdenView, AdminRubroViewSet, RubroViewSet, SugerirRubroView

router = DefaultRouter()
router.register(r'', RubroViewSet, basename='rubro')

admin_router = DefaultRouter()
admin_router.register(r'', AdminRubroViewSet, basename='admin-rubro')

urlpatterns = [
    path('sugerir/', SugerirRubroView.as_view(), name='rubro-sugerir'),
    path('admin/orden/', AdminRubroOrdenView.as_view(), name='admin-rubro-orden'),
    path('admin/', include(admin_router.urls)),
    path('', include(router.urls)),
]
