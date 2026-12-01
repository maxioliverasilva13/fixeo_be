from rest_framework import serializers

from .models import Rubro
from .utils import normalizar

# Las palabras clave se guardan tal cual las escribe el admin, pero con límite.
MAX_PALABRAS_CLAVE = 60


class RubroSerializer(serializers.ModelSerializer):
    class Meta:
        model = Rubro
        fields = ['id', 'nombre', 'descripcion', 'icono', 'es_generalista']
        read_only_fields = fields


class RubroResumenSerializer(serializers.ModelSerializer):
    """Versión corta para tarjetas y bloques anidados (empresa, alerta)."""

    class Meta:
        model = Rubro
        fields = ['id', 'nombre', 'icono']
        read_only_fields = fields


class AdminRubroSerializer(serializers.ModelSerializer):
    cantidad_comercios = serializers.SerializerMethodField()
    palabras_clave = serializers.ListField(
        child=serializers.CharField(max_length=40, allow_blank=False),
        required=False,
        allow_empty=True,
        max_length=MAX_PALABRAS_CLAVE,
    )

    class Meta:
        model = Rubro
        fields = [
            'id', 'nombre', 'descripcion', 'icono', 'palabras_clave',
            'es_generalista', 'orden', 'activo', 'cantidad_comercios',
        ]
        read_only_fields = ['id', 'cantidad_comercios']

    def get_cantidad_comercios(self, obj):
        annotated = getattr(obj, 'cantidad_comercios_anot', None)
        if annotated is not None:
            return annotated
        return obj.empresas.filter(is_deleted=False).count()

    def validate_nombre(self, value):
        nombre = (value or '').strip()
        if not nombre:
            raise serializers.ValidationError('El nombre es obligatorio.')
        qs = Rubro.all_objects.filter(nombre__iexact=nombre)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Ya existe un rubro con ese nombre.')
        return nombre

    def validate_palabras_clave(self, value):
        limpias = []
        vistas = set()
        for kw in value:
            kw = kw.strip()
            clave = normalizar(kw)
            if clave and clave not in vistas:
                vistas.add(clave)
                limpias.append(kw)
        return limpias


class OrdenItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    orden = serializers.IntegerField(min_value=0, max_value=32767)
