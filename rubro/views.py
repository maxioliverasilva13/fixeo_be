from django.db import transaction
from django.db.models import Count, Q
from rest_framework import status, viewsets
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Rubro
from .serializers import AdminRubroSerializer, OrdenItemSerializer, RubroSerializer
from .utils import sugerir_rubros


class RubroViewSet(viewsets.ReadOnlyModelViewSet):
    """Rubros activos, ordenados. Públicos: el registro los necesita sin sesión."""

    queryset = Rubro.objects.filter(activo=True)
    serializer_class = RubroSerializer
    permission_classes = [AllowAny]
    pagination_class = None
    filter_backends = []


class SugerirRubroView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        texto = (request.query_params.get('texto') or '')[:200]
        return Response(sugerir_rubros(texto))


class AdminRubroViewSet(viewsets.ModelViewSet):
    serializer_class = AdminRubroSerializer
    permission_classes = [IsAuthenticated, IsAdminUser]
    pagination_class = None
    filter_backends = []

    def get_queryset(self):
        return Rubro.objects.annotate(
            cantidad_comercios_anot=Count(
                'empresas', filter=Q(empresas__is_deleted=False), distinct=True
            )
        ).order_by('orden', 'nombre')

    def destroy(self, request, *args, **kwargs):
        rubro = self.get_object()
        en_empresas = rubro.empresas.filter(is_deleted=False).exists()
        from trabajos.models import AlertaProductoUrgente
        en_alertas = AlertaProductoUrgente.all_objects.filter(rubro=rubro).exists()
        if en_empresas or en_alertas:
            return Response(
                {
                    'error': (
                        'No se puede borrar un rubro en uso. '
                        'Desactivalo para ocultarlo sin perder los datos.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        rubro.hard_delete()
        return Response({'message': 'Rubro eliminado correctamente'}, status=status.HTTP_200_OK)


class AdminRubroOrdenView(APIView):
    """PATCH [{id, orden}, ...] para reordenar el catálogo."""

    permission_classes = [IsAuthenticated, IsAdminUser]

    @transaction.atomic
    def patch(self, request):
        serializer = OrdenItemSerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        items = serializer.validated_data
        ids = [i['id'] for i in items]
        existentes = {r.id: r for r in Rubro.objects.filter(id__in=ids)}
        if len(existentes) != len(set(ids)):
            return Response(
                {'error': 'Hay rubros que no existen.'}, status=status.HTTP_400_BAD_REQUEST
            )
        for item in items:
            rubro = existentes[item['id']]
            rubro.orden = item['orden']
            rubro.save(update_fields=['orden', 'updated_at'])
        return Response(
            AdminRubroSerializer(
                Rubro.objects.order_by('orden', 'nombre'), many=True
            ).data
        )
