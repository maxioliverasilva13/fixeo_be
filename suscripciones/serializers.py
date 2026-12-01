from rest_framework import serializers
from django.db import transaction
from django.utils import timezone

from .models import Plan, Subscripcion, CampanaMarketing, TemporadaBadges, TemporadaBadgePlan


class PlanSerializer(serializers.ModelSerializer):
    precio_tachado = serializers.SerializerMethodField()
    campana_mensaje = serializers.SerializerMethodField()

    class Meta:
        model = Plan
        fields = '__all__'

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Pines/insignias de la temporada vigente (si hay); el admin usa PlanAdminSerializer (valores base).
        from .temporadas import badge_mapa_efectivo, user_badge_efectivo
        data['badge_mapa_url'] = badge_mapa_efectivo(instance.id, data.get('badge_mapa_url'))
        data['user_badge_url'] = user_badge_efectivo(instance.id, data.get('user_badge_url'))
        return data

    def get_precio_tachado(self, obj):
        campana = self.context.get('campana_activa')
        if campana and campana.plan_id == obj.id:
            return str(obj.precio)
        return None

    def get_campana_mensaje(self, obj):
        campana = self.context.get('campana_activa')
        if not campana or campana.plan_id != obj.id:
            return None
        if campana.mensaje_promocional:
            return campana.mensaje_promocional
        if campana.cupo_usuarios:
            return f"Por ser uno de los primeros {campana.cupo_usuarios} clientes"
        return None


class PlanAdminSerializer(serializers.ModelSerializer):
    """Serializer de escritura para el CRUD de Planes del admin: solo los
    campos reales del modelo (precio_tachado/campana_mensaje son calculados
    por campaña, no se editan acá)."""

    class Meta:
        model = Plan
        fields = [
            'id', 'nombre', 'descripcion', 'precio', 'cantidad_personas',
            'duracion', 'google_play_id', 'appstore_id',
            'caracteristicas', 'activo', 'tiene_landing_page', 'recomendado',
            'badge_mapa_url', 'user_badge_url', 'color', 'slogan',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class CampanaMarketingSerializer(serializers.ModelSerializer):
    esta_vigente = serializers.SerializerMethodField()
    usuarios_inscriptos = serializers.SerializerMethodField()
    plan_detalle = PlanSerializer(source='plan', read_only=True)

    class Meta:
        model = CampanaMarketing
        fields = [
            'id', 'nombre', 'plan', 'plan_detalle', 'fecha_inicio', 'duracion', 'dias_gratis',
            'mensaje_promocional', 'cupo_usuarios', 'activa',
            'esta_vigente', 'usuarios_inscriptos', 'created_at', 'updated_at',
        ]

    def get_esta_vigente(self, obj):
        return obj.esta_vigente()

    def get_usuarios_inscriptos(self, obj):
        return obj.usuarios_inscriptos()

class CampanaUsuarioInscriptoUsuarioSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    nombre = serializers.CharField()
    apellido = serializers.CharField()
    correo = serializers.CharField()


class CampanaUsuarioInscriptoSerializer(serializers.ModelSerializer):
    """Una fila por Subscripcion otorgada por la campaña (usuario + fecha de alta)."""
    usuario = CampanaUsuarioInscriptoUsuarioSerializer(source='user_id', read_only=True)

    class Meta:
        model = Subscripcion
        fields = ['id', 'usuario', 'created_at']


class SubscripcionSerializer(serializers.ModelSerializer):
    plan_detalle = PlanSerializer(source='plan_id', read_only=True)

    class Meta:
        model = Subscripcion
        fields = '__all__'


class SubscripcionCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Subscripcion
        fields = ['plan_id', 'user_id', 'expiracion']

class UsuarioSubscripcionActivaSerializer(serializers.ModelSerializer):
    plan_detalle = PlanSerializer(source='plan_id', read_only=True)
    es_gratuita = serializers.SerializerMethodField()

    class Meta:
        model = Subscripcion
        fields = [
            'id',
            'plan_detalle',
            'expiracion',
            'cancelada',
            'source',
            'status',
            'es_gratuita',
        ]

    def get_es_gratuita(self, obj):
        # `plan_detalle.precio` es el precio de LISTA del plan, no lo que esta
        # suscripción puntual costó: una suscripción otorgada por una campaña
        # de marketing (ej. "3 meses gratis por lanzamiento") en un plan que
        # normalmente es pago quedaba mostrada como "Premium $X/mes" en el
        # frontend, aunque el usuario no está pagando nada.
        return obj.campana_id is not None


class TemporadaBadgePlanSerializer(serializers.ModelSerializer):
    plan_nombre = serializers.CharField(source='plan.nombre', read_only=True)

    class Meta:
        model = TemporadaBadgePlan
        fields = ['id', 'plan', 'plan_nombre', 'badge_mapa_url', 'user_badge_url']
        read_only_fields = ['id', 'plan_nombre']


class TemporadaBadgesSerializer(serializers.ModelSerializer):
    """CRUD admin de temporadas. `badges` se reemplaza completo en cada escritura."""

    badges = TemporadaBadgePlanSerializer(many=True, required=False)
    vigente = serializers.SerializerMethodField()

    class Meta:
        model = TemporadaBadges
        fields = [
            'id', 'nombre', 'fecha_inicio', 'fecha_fin', 'repetir_anualmente',
            'activa', 'prioridad', 'decoracion_buscador_url', 'badges', 'vigente',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'vigente', 'created_at', 'updated_at']

    def get_vigente(self, obj):
        return obj.vigente_en(timezone.localdate())

    def validate(self, attrs):
        ini = attrs.get('fecha_inicio', getattr(self.instance, 'fecha_inicio', None))
        fin = attrs.get('fecha_fin', getattr(self.instance, 'fecha_fin', None))
        anual = attrs.get('repetir_anualmente', getattr(self.instance, 'repetir_anualmente', False))
        if ini and fin and not anual and fin < ini:
            raise serializers.ValidationError({'fecha_fin': 'La fecha de fin no puede ser anterior al inicio.'})
        planes = [b['plan'].id for b in attrs.get('badges', [])]
        if len(planes) != len(set(planes)):
            raise serializers.ValidationError({'badges': 'Cada plan puede aparecer una sola vez.'})
        return attrs

    def _guardar_badges(self, temporada, badges):
        user = self.context['request'].user if 'request' in self.context else None
        TemporadaBadgePlan.objects.filter(temporada=temporada).delete()
        TemporadaBadgePlan.objects.bulk_create([
            TemporadaBadgePlan(
                temporada=temporada,
                plan=b['plan'],
                badge_mapa_url=b.get('badge_mapa_url') or None,
                user_badge_url=b.get('user_badge_url') or None,
                created_by=user if user and user.is_authenticated else None,
            )
            for b in badges
            if b.get('badge_mapa_url') or b.get('user_badge_url')
        ])
        # bulk_create no dispara post_save
        from .temporadas import invalidar_cache
        invalidar_cache()

    @transaction.atomic
    def create(self, validated_data):
        badges = validated_data.pop('badges', [])
        temporada = super().create(validated_data)
        self._guardar_badges(temporada, badges)
        return temporada

    @transaction.atomic
    def update(self, instance, validated_data):
        badges = validated_data.pop('badges', None)
        temporada = super().update(instance, validated_data)
        if badges is not None:
            self._guardar_badges(temporada, badges)
        return temporada
