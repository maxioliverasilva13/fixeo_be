from decimal import Decimal

from rest_framework import serializers
from django.contrib.auth.password_validation import validate_password
from .models import Usuario, HistorialBusqueda
from .utils import foto_usuario_api
from rol.serializers import RolSerializer
from django.db.models import Prefetch
from empresas.serializers import EmpresaSerializer
from localizacion.models import Localizacion
from django.db import transaction
from empresas.models import Horarios

class UsuarioFotoApiMixin:
    """foto_url y rounded_foto_url siempre como string; vacío si el usuario no tiene foto."""

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if 'foto_url' in data:
            data['foto_url'] = foto_usuario_api(data.get('foto_url'))
        if 'rounded_foto_url' in data:
            data['rounded_foto_url'] = foto_usuario_api(data.get('rounded_foto_url'))
        return data


class UsuarioSortSerializer(UsuarioFotoApiMixin, serializers.ModelSerializer):
    rol_detalle = RolSerializer(source='rol', read_only=True)
    empresa = serializers.SerializerMethodField()
    localizacion_principal = serializers.SerializerMethodField()

    class Meta:
        model = Usuario
        fields = ['id', 'correo', 'nombre', 'apellido', 'telefono', 'foto_url', 'rounded_foto_url', 
                  'trabajo_domicilio', 'trabajo_local', 'is_owner_empresa', 
                  'is_active', 'is_staff', 'empresa', 'rango_mapa_km', 'created_at', 'updated_at', 'rol', 'rol_detalle',
                  'is_configured', 'auto_aprobacion_trabajos', 'localizacion_principal',
                  'recibir_notificaciones', 'recibir_correos']
        read_only_fields = ['id', 'created_at', 'updated_at']


    def get_empresa(self, obj):
        if not obj.is_owner_empresa:
            return None

        empresa = obj.empresas_administradas.first()
        if not empresa:
            return None

        return EmpresaSerializer(empresa).data
    def get_localizacion_principal(self, obj):
            relacion = obj.localizaciones.filter(localizacion__isPrimary=True).select_related('localizacion').first()
            
            if not relacion:
                return None
            
            from usuario_localizacion.serializers import LocalizacionSerializer
            return LocalizacionSerializer(relacion.localizacion).data


class UsuarioSerializer(UsuarioFotoApiMixin, serializers.ModelSerializer):
    profesiones = serializers.SerializerMethodField()
    localizaciones = serializers.SerializerMethodField()
    servicios = serializers.SerializerMethodField()
    empresa = serializers.SerializerMethodField()
    rol_detalle = RolSerializer(source='rol', read_only=True)
    foto_map_url = serializers.SerializerMethodField()
    localizacion_principal = serializers.SerializerMethodField()
    device_tokens = serializers.SerializerMethodField()
    subscripcion_activa = serializers.SerializerMethodField()
    es_visible_en_mapa = serializers.SerializerMethodField()
    advertencias_mapa = serializers.SerializerMethodField()
    esta_abierta = serializers.SerializerMethodField()
    horarios_semana = serializers.SerializerMethodField()
    rating_cliente = serializers.SerializerMethodField()
    cant_calif_cliente = serializers.SerializerMethodField()
    zonas_no_trabajo = serializers.SerializerMethodField()
    cantidad_servicios = serializers.SerializerMethodField()
    cantidad_productos = serializers.SerializerMethodField()
    perfil_disponible = serializers.SerializerMethodField()

    class Meta:
        model = Usuario
        fields = ['id', 'correo', 'nombre', 'apellido', 'telefono', 'foto_url', 'rounded_foto_url', 'foto_map_url',
                  'trabajo_domicilio','esta_abierta','trabajo_local', 'is_owner_empresa',
                  'is_active', 'is_staff', 'defaultMessageReservation', 'rango_mapa_km', 'created_at', 'updated_at', 'rol', 'rol_detalle', 'empresa',
                  'profesiones', 'localizaciones', 'localizacion_principal', 'servicios',
                  'cantidad_servicios', 'cantidad_productos', 'is_configured',
                  'auto_aprobacion_trabajos', 'device_tokens', 'horarios_semana', 'zonas_no_trabajo',
                  'subscripcion_activa', 'rating','cant_calif', 'rating_cliente', 'cant_calif_cliente',
                  'es_visible_en_mapa', 'advertencias_mapa', 'perfil_disponible',
                  'recibir_notificaciones', 'recibir_correos', 'activar_agente']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def _es_vista_publica(self, obj):
        """True si quien pide el perfil es distinto del dueño (o anónimo)."""
        request = self.context.get('request')
        if not request:
            return False
        return not (request.user.is_authenticated and request.user.id == obj.id)

    def _perfil_disponible(self, obj):
        """
        False solo cuando un tercero (no el dueño) mira el perfil de un
        profesional sin suscripción activa: en ese caso servicios/productos
        se ocultan, pero el perfil sigue existiendo/visible en el mapa.
        """
        if not obj.is_owner_empresa or not self._es_vista_publica(obj):
            return True
        from suscripciones.utils import tiene_subscripcion_activa
        return tiene_subscripcion_activa(obj)

    def get_perfil_disponible(self, obj):
        return self._perfil_disponible(obj)

    def _puede_ver_rating_cliente(self):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return request.user.is_owner_empresa

    def get_rating_cliente(self, obj):
        request = self.context.get('request')
        if (
            obj.is_owner_empresa
            or not self._puede_ver_rating_cliente()
            or (request and request.user.id == obj.id)
        ):
            return None
        return obj.rating_cliente

    def get_cant_calif_cliente(self, obj):
        request = self.context.get('request')
        if (
            obj.is_owner_empresa
            or not self._puede_ver_rating_cliente()
            or (request and request.user.id == obj.id)
        ):
            return None
        return obj.cant_calif_cliente

    def get_subscripcion_activa(self, obj):
        if not obj.is_owner_empresa:
            return None

        from django.utils import timezone
        from suscripciones.models import Subscripcion
        from suscripciones.serializers import UsuarioSubscripcionActivaSerializer

        subscripcion = (
            Subscripcion.objects
            .filter(
                user_id=obj,
                cancelada=False,
                expiracion__gt=timezone.now(),
            )
            .select_related('plan_id')
            .order_by('-created_at')
            .first()
        )

        if not subscripcion:
            return None

        return UsuarioSubscripcionActivaSerializer(subscripcion).data

    def _get_empresa_visibilidad(self, obj):
        """
        Devuelve (es_visible, [advertencias]).
        Solo aplica a propietarios de empresa; devuelve (None, []) para el resto.
        """
        if not obj.is_owner_empresa:
            return None, []

        empresa = obj.empresas_administradas.first()
        if not empresa:
            return False, ['No tenés empresa configurada']

        # MercadoPago disponible
        has_mp = empresa.acepta_tarjeta and empresa.is_mercadopago_vinculado
        has_efectivo = bool(empresa.acepta_efectivo)

        if has_mp or has_efectivo:
            return True, []

        return False, ['No tenés ningún método de pago disponible']

    def get_es_visible_en_mapa(self, obj):
        if not hasattr(self, '_visibilidad_cache'):
            self._visibilidad_cache = {}
        if obj.id not in self._visibilidad_cache:
            self._visibilidad_cache[obj.id] = self._get_empresa_visibilidad(obj)
        visible, _ = self._visibilidad_cache[obj.id]
        return visible

    def get_advertencias_mapa(self, obj):
        if not hasattr(self, '_visibilidad_cache'):
            self._visibilidad_cache = {}
        if obj.id not in self._visibilidad_cache:
            self._visibilidad_cache[obj.id] = self._get_empresa_visibilidad(obj)
        _, advertencias = self._visibilidad_cache[obj.id]
        return advertencias
    
    def get_profesiones(self, obj):
        from profesion.serializers import ProfesionSerializer
        usuario_profesiones = obj.usuario_profesiones.all()
        return [ProfesionSerializer(up.profesion).data for up in usuario_profesiones]

    def get_foto_map_url(self, obj):
        return foto_usuario_api(obj.rounded_foto_url or obj.foto_url)

    def get_localizaciones(self, obj):
        from usuario_localizacion.serializers import UsuarioLocalizacionSerializer
        usuario_localizaciones = obj.localizaciones.select_related('localizacion').all()
        return UsuarioLocalizacionSerializer(usuario_localizaciones, many=True).data

    def get_servicios(self, obj):
        if not obj.is_owner_empresa:
            return []
        if not self._perfil_disponible(obj):
            return []
        from servicios.serializers import ServicioSerializer
        servicios = obj.servicios.select_related('profesion').all()
        return ServicioSerializer(servicios, many=True).data

    def get_cantidad_servicios(self, obj):
        """Cantidad de servicios publicados. Coincide con len(get_servicios)."""
        if not obj.is_owner_empresa:
            return 0
        return obj.servicios.count()

    def get_cantidad_productos(self, obj):
        """Cantidad de productos de la empresa del profesional.

        Cuenta todos los productos vigentes, incluso los agotados: para decidir si
        el profesional "tiene catálogo" alcanza con que exista alguno. El frontend
        filtra los agotados aparte al listar.
        """
        if not obj.is_owner_empresa:
            return 0
        from empresas.models import Producto
        empresa = obj.empresas_administradas.first()
        if not empresa:
            return 0
        return Producto.objects.filter(empresa=empresa).count()

    def get_empresa(self, obj):
        if not obj.is_owner_empresa:
            return None
        from empresas.serializers import EmpresaSerializer
        empresa = obj.empresas_administradas.first()
        if not empresa:
            return None
        return EmpresaSerializer(empresa).data

    def get_localizacion_principal(self, obj):
        from usuario_localizacion.serializers import UsuarioLocalizacionSerializer
        loc_principal = (
            obj.localizaciones
            .select_related('localizacion')
            .filter(localizacion__isPrimary=True)
            .first()
        )
        if not loc_principal:
            return None
        return UsuarioLocalizacionSerializer(loc_principal).data

    def get_device_tokens(self, obj):
        return list(
            obj.device_tokens
            .filter(enabled=True)
            .values_list('device_token', flat=True)
        )

    def get_esta_abierta(self, obj):
        import datetime
        from django.utils import timezone
        empresa = obj.empresas_administradas.first()
        if not empresa:
            return None

        now = timezone.localtime()
        dia_semana = str(now.weekday() + 1)

        horarios = empresa.horarios.filter(dia_semana=dia_semana, enabled=True).values(
            'hora_inicio', 'hora_fin'
        )

        if not horarios.exists():
            return None

        hoy = now.date()
        tz = now.tzinfo

        return [
            {
                'hora_inicio': datetime.datetime.combine(hoy, h['hora_inicio']).replace(tzinfo=tz).isoformat(),
                'hora_fin': datetime.datetime.combine(hoy, h['hora_fin']).replace(tzinfo=tz).isoformat(),
            }
            for h in horarios
        ]

    def get_horarios_semana(self, obj):
        empresa = obj.empresas_administradas.first()
        if not empresa:
            return None

        horarios = empresa.horarios.filter(enabled=True).values(
            'dia_semana', 'hora_inicio', 'hora_fin'
        ).order_by('dia_semana', 'hora_inicio')

        if not horarios.exists():
            return None

        result = {}
        for h in horarios:
            dia = str(h['dia_semana'])
            if dia not in result:
                result[dia] = []
            result[dia].append({
                'hora_inicio': h['hora_inicio'].strftime('%H:%M'),
                'hora_fin': h['hora_fin'].strftime('%H:%M'),
            })

        return result

    def get_zonas_no_trabajo(self, obj):
        return [
            {
                'id': z.id,
                'nombre': z.nombre or f'Zona {i + 1}',
                'latitud': float(z.latitud),
                'longitud': float(z.longitud),
                'radio_km': float(z.radio_km),
            }
            for i, z in enumerate(
                obj.zonas_no_trabajo.filter(activa=True).order_by('nombre', 'id')
            )
        ]


class UsuarioPublicoSerializer(UsuarioSerializer):
    """Perfil público para guest: sin datos de contacto ni tokens."""

    class Meta(UsuarioSerializer.Meta):
        fields = [
            'id', 'nombre', 'apellido', 'foto_url', 'rounded_foto_url', 'foto_map_url',
            'trabajo_domicilio', 'esta_abierta', 'trabajo_local', 'is_owner_empresa',
            'rango_mapa_km', 'rol', 'rol_detalle', 'empresa',
            'profesiones', 'localizaciones', 'localizacion_principal', 'servicios',
            'cantidad_servicios', 'cantidad_productos',
            'horarios_semana', 'zonas_no_trabajo', 'rating', 'cant_calif',
            'es_visible_en_mapa', 'perfil_disponible',
        ]


class UsuarioBasicInformationSerializer(UsuarioFotoApiMixin, serializers.ModelSerializer):
    localizacion = serializers.SerializerMethodField()
    rating_cliente = serializers.SerializerMethodField()
    cant_calif_cliente = serializers.SerializerMethodField()

    class Meta:
        model = Usuario
        fields = [
            'id', 'nombre', 'cant_calif', 'rating', 'apellido', 'foto_url', 'rounded_foto_url',
            'telefono', 'localizacion', 'rating_cliente', 'cant_calif_cliente', 'is_owner_empresa',
        ]

    def _puede_ver_rating_cliente(self):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return request.user.is_owner_empresa

    def get_rating_cliente(self, obj):
        request = self.context.get('request')
        if (
            obj.is_owner_empresa
            or not self._puede_ver_rating_cliente()
            or (request and request.user.id == obj.id)
        ):
            return None
        return obj.rating_cliente

    def get_cant_calif_cliente(self, obj):
        request = self.context.get('request')
        if (
            obj.is_owner_empresa
            or not self._puede_ver_rating_cliente()
            or (request and request.user.id == obj.id)
        ):
            return None
        return obj.cant_calif_cliente

    def get_localizacion(self, obj):
        from usuario_localizacion.serializers import UsuarioLocalizacionSerializer

        usuario_localizacion = (
            obj.localizaciones
            .filter(localizacion__isPrimary=True)
            .select_related('localizacion')
            .first()
        )

        if usuario_localizacion:
            return UsuarioLocalizacionSerializer(usuario_localizacion).data

        return None

class UsuarioCreateSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=True, validators=[validate_password])
    password2 = serializers.CharField(write_only=True, required=True)

    latitude = serializers.FloatField(required=False, allow_null=True)
    longitude = serializers.FloatField(required=False, allow_null=True)
    direction_name = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = Usuario
        fields = [
            'correo',
            'password',
            'password2',
            'nombre',
            'apellido',
            'telefono',
            'rounded_foto_url',
            'is_owner_empresa',
            'latitude',
            'longitude',
            'direction_name'
        ]

    def validate(self, attrs):
        if attrs['password'] != attrs['password2']:
            raise serializers.ValidationError({"password": "Las contraseñas no coinciden."})
        return attrs

    def create(self, validated_data):
        validated_data.pop('password2')

        lat = validated_data.pop('latitude', None)
        lng = validated_data.pop('longitude', None)
        direction_name = validated_data.pop('direction_name', '')

        with transaction.atomic():
            from usuario_localizacion.models import UsuarioLocalizacion
            user = Usuario.objects.create_user(**validated_data)

            if lat is not None and lng is not None:
                localizacion = Localizacion.objects.create(
                    ubicacion=direction_name,
                    latitud=lat,
                    longitud=lng,
                    address=direction_name,
                    city='',
                    country='',
                    county='',
                    state='',
                    isPrimary=True
                )

                UsuarioLocalizacion.objects.create(
                    usuario=user,
                    localizacion=localizacion
                )

        return user

class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(required=True)
    new_password = serializers.CharField(required=True, validators=[validate_password])
    new_password2 = serializers.CharField(required=True)

    def validate(self, attrs):
        if attrs['new_password'] != attrs['new_password2']:
            raise serializers.ValidationError({"new_password": "Las contraseñas no coinciden."})
        return attrs


class LoginSerializer(serializers.Serializer):
    correo = serializers.EmailField(required=True)
    password = serializers.CharField(required=True, write_only=True)


class UpdateRangoMapaSerializer(serializers.Serializer):
    rango_mapa_km = serializers.DecimalField(max_digits=5, decimal_places=2, required=True)
    
    def validate_rango_mapa_km(self, value):
        if value < 0.5:
            raise serializers.ValidationError("El rango mínimo es 0.5 km")
        if value > 50:
            raise serializers.ValidationError("El rango máximo es 50 km (tamaño de una ciudad grande)")
        return value

class ValidateEmailExistSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)

class RegistroSerializer(serializers.Serializer):
    foto_url = serializers.URLField(required=False, allow_blank=True, max_length=500)
    rounded_foto_url = serializers.URLField(required=False, allow_blank=True, max_length=500)
    nombre = serializers.CharField(required=True, max_length=100)
    apellido = serializers.CharField(required=True, max_length=100)
    email = serializers.EmailField(required=True)
    password = serializers.CharField(required=True, write_only=True, validators=[validate_password])
    es_empresa = serializers.BooleanField(required=False, default=False)
    nombre_empresa = serializers.CharField(required=False, allow_blank=True, max_length=200)
    trabajo_domicilio = serializers.BooleanField(required=False, default=False)
    telefono = serializers.CharField(required=False, allow_blank=True, max_length=20)
    trabajo_local = serializers.BooleanField(required=False, default=False)
    # FloatField: el GPS del FE manda >7 decimales y DecimalField(decimal_places=7) lo rechaza antes del validate_*.
    latitude = serializers.FloatField(required=False, allow_null=True)
    longitude = serializers.FloatField(required=False, allow_null=True)
    direction_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    profesion_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=True,
        default=list,
    )
    vende_productos = serializers.BooleanField(required=False, default=False)
    vende_servicios = serializers.BooleanField(required=False, default=True)
    vende_menu_diario = serializers.BooleanField(required=False, default=False)
    # Rubros de venta (1 a 10). Obligatorio si la empresa vende productos.
    rubro_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=True,
        default=list,
    )
    rango_mapa_km = serializers.FloatField(required=False, allow_null=True)
    compartir_ubicacion_mapa = serializers.BooleanField(required=False, allow_null=True)
    # Registro email/password: token emitido tras verificar el código OTP.
    # Registro social: se puede omitir si se envía firebase_token válido.
    email_verification_token = serializers.CharField(required=False, allow_blank=True)
    firebase_token = serializers.CharField(required=False, allow_blank=True, write_only=True)
    codigo_invitacion = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def validate_compartir_ubicacion_mapa(self, value):
        if value is None:
            return True
        return bool(value)

    def validate_email(self, value):
        email = (value or '').strip().lower()
        if Usuario.objects.filter(correo__iexact=email).exists():
            raise serializers.ValidationError("Ya existe un usuario con este correo electrónico.")
        return email

    def validate_foto_url(self, value):
        return (value or '').strip()

    def validate_rounded_foto_url(self, value):
        return (value or '').strip()

    def validate_telefono(self, value):
        phone = (value or '').strip()
        if len(phone) > 20:
            raise serializers.ValidationError('El teléfono es demasiado largo.')
        return phone

    def validate_latitude(self, value):
        if value is None or value == '':
            return None
        # GPS del FE suele traer muchos decimales; el modelo guarda 7.
        return Decimal(str(value)).quantize(Decimal('0.0000001'))

    def validate_longitude(self, value):
        if value is None or value == '':
            return None
        return Decimal(str(value)).quantize(Decimal('0.0000001'))

    def validate_rango_mapa_km(self, value):
        if value is None or value == '':
            return None
        quantized = Decimal(str(value)).quantize(Decimal('0.01'))
        if quantized < Decimal('0.5'):
            raise serializers.ValidationError('El rango mínimo es 0.5 km')
        if quantized > Decimal('500'):
            raise serializers.ValidationError('El rango máximo es 500 km')
        return quantized

    def validate(self, attrs):
        lat = attrs.get('latitude')
        lng = attrs.get('longitude')
        if lat is not None and lng is None:
            raise serializers.ValidationError({"longitude": "La longitud es requerida cuando se proporciona la latitud."})
        if lng is not None and lat is None:
            raise serializers.ValidationError({"latitude": "La latitud es requerida cuando se proporciona la longitud."})

        if attrs.get('es_empresa'):
            vende_productos = attrs.get('vende_productos', False)
            vende_servicios = attrs.get('vende_servicios', True)
            vende_menu_diario = attrs.get('vende_menu_diario', False)
            if not vende_productos and not vende_servicios and not vende_menu_diario:
                raise serializers.ValidationError(
                    'La empresa debe vender productos, servicios y/o menú diario.'
                )
            if lat is None or lng is None:
                raise serializers.ValidationError({
                    'latitude': 'La ubicación es obligatoria para registrar una empresa.',
                })
            rubro_ids = attrs.get('rubro_ids') or []
            if vende_productos:
                from rubro.utils import validar_rubro_ids
                try:
                    attrs['rubros'] = validar_rubro_ids(rubro_ids)
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({'rubro_ids': exc.detail})
            else:
                attrs['rubros'] = []
            if attrs.get('rango_mapa_km') is None:
                attrs['rango_mapa_km'] = Decimal('10.00')
            if attrs.get('compartir_ubicacion_mapa') is None:
                raw = self.initial_data.get('compartir_ubicacion_mapa')
                if raw is False or str(raw).lower() in ('false', '0', 'no'):
                    attrs['compartir_ubicacion_mapa'] = False
                else:
                    attrs['compartir_ubicacion_mapa'] = True

        firebase_token = (attrs.get('firebase_token') or '').strip()
        email_verification_token = (attrs.get('email_verification_token') or '').strip()
        email = attrs.get('email') or ''

        if firebase_token:
            from firebase_admin import auth as firebase_auth
            try:
                decoded = firebase_auth.verify_id_token(firebase_token)
            except Exception as exc:
                raise serializers.ValidationError({
                    'firebase_token': f'Token social (Google/Facebook/Apple) inválido: {exc}',
                }) from exc
            firebase_email = (decoded.get('email') or '').strip().lower()
            if not firebase_email or firebase_email != email.strip().lower():
                raise serializers.ValidationError({
                    'firebase_token': 'El correo del proveedor social no coincide con el registro.',
                })
            # Apple Hide My Email / private relay son válidos.
            attrs['email_verified_via'] = 'firebase'
            attrs['sign_in_provider'] = (decoded.get('firebase') or {}).get('sign_in_provider')
        else:
            from usuario.email_verification import get_valid_email_verification_challenge
            # Solo valida; el consume se hace en la vista al crear la cuenta con éxito.
            get_valid_email_verification_challenge(email, email_verification_token)
            attrs['email_verified_via'] = 'otp'
            attrs['email_verification_token'] = email_verification_token

        codigo_invitacion = (attrs.pop('codigo_invitacion', '') or '').strip()
        # Un código inválido o de un link viejo no debe bloquear el registro: se ignora en silencio.
        attrs['invitador'] = Usuario.resolver_invitador(codigo_invitacion) if codigo_invitacion else None

        return attrs


class RegistroBaseSerializer(serializers.Serializer):
    """Alta "base" de un profesional a partir de un negocio de Google Places.

    No hay persona real detrás: la cuenta se crea `is_active=False` con la info
    que se pudo extraer de Places y un catálogo de servicios/horarios base. Sin
    password ni OTP (se autogeneran). La usa `UsuarioViewSet.registro_base`.
    """
    profesion_id = serializers.IntegerField(required=False, allow_null=True)
    profesion_nombre = serializers.CharField(required=False, allow_blank=True, max_length=100)
    nombre = serializers.CharField(required=True, max_length=200)
    telefono = serializers.CharField(required=False, allow_blank=True, max_length=20)
    direccion = serializers.CharField(required=False, allow_blank=True, max_length=255)
    web = serializers.CharField(required=False, allow_blank=True, max_length=500)
    rating = serializers.FloatField(required=False, allow_null=True)
    # FloatField: Places manda >7 decimales y DecimalField(decimal_places=7) lo rechazaría.
    latitude = serializers.FloatField(required=False, allow_null=True)
    longitude = serializers.FloatField(required=False, allow_null=True)
    place_id = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate_nombre(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('El nombre del negocio es obligatorio.')
        return value

    def validate_telefono(self, value):
        return (value or '').strip()[:20]

    def _quantize(self, value):
        if value is None or value == '':
            return None
        return Decimal(str(value)).quantize(Decimal('0.0000001'))

    def validate_latitude(self, value):
        return self._quantize(value)

    def validate_longitude(self, value):
        return self._quantize(value)

    def validate(self, attrs):
        if not attrs.get('profesion_id') and not (attrs.get('profesion_nombre') or '').strip():
            raise serializers.ValidationError(
                'Se requiere profesion_id o profesion_nombre.'
            )
        lat = attrs.get('latitude')
        lng = attrs.get('longitude')
        if (lat is None) != (lng is None):
            raise serializers.ValidationError(
                'latitude y longitude deben enviarse juntas.'
            )
        return attrs


class EnviarCodigoEmailSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)


class VerificarCodigoEmailSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    codigo = serializers.CharField(required=True, max_length=6, min_length=4)

class FilterUsersMapaSerializer(serializers.Serializer):
    north      = serializers.DecimalField(max_digits=20, decimal_places=15)
    south      = serializers.DecimalField(max_digits=20, decimal_places=15)
    east       = serializers.DecimalField(max_digits=20, decimal_places=15)
    west       = serializers.DecimalField(max_digits=20, decimal_places=15)
    profesion_id = serializers.IntegerField(required=False, allow_null=True)
    sort_by      = serializers.ChoiceField(
        choices=['mejor_valorados', 'mas_cercanos', 'mejor_precio'],
        required=False,
        default='mejor_valorados'
    )
    max_price    = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    is_urgent    = serializers.BooleanField(required=False, default=False)


class UpdateUsuarioSerializer(UsuarioFotoApiMixin, serializers.ModelSerializer):
    """
    Serializer para actualizar la información del usuario logueado
    """
    telefono = serializers.CharField(required=False, allow_blank=True, max_length=20)
    foto_url = serializers.URLField(required=False, allow_blank=True, max_length=500)
    defaultMessageReservation = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    
    class Meta:
        model = Usuario
        fields = [
            'nombre', 
            'apellido', 
            'telefono', 
            'foto_url', 
            'rounded_foto_url',
            'trabajo_domicilio', 
            'trabajo_local',
            'rango_mapa_km',
            'auto_aprobacion_trabajos',
            'defaultMessageReservation',
            'recibir_notificaciones',
            'recibir_correos',
            'activar_agente',
        ]

    def validate_rango_mapa_km(self, value):
        if (value is None or value == ''):
            return None
        if value and value < 0.5:
            raise serializers.ValidationError("El rango mínimo es 0.5 km")
        if value and value > 500:
            raise serializers.ValidationError("El rango máximo es 500 km")
        return value
    
class UsuarioInMapaSerializer(UsuarioFotoApiMixin, serializers.ModelSerializer):
    profesiones = serializers.SerializerMethodField()
    localizacion = serializers.SerializerMethodField()
    esta_abierta = serializers.SerializerMethodField()
    vende_productos = serializers.SerializerMethodField()
    vende_servicios = serializers.SerializerMethodField()
    vende_menu_diario = serializers.SerializerMethodField()
    plan_rank = serializers.SerializerMethodField()
    badge_mapa_url = serializers.SerializerMethodField()
    plan_user_badge_url = serializers.SerializerMethodField()
    plan_color = serializers.SerializerMethodField()
    plan_slogan = serializers.SerializerMethodField()
    plan_nombre = serializers.SerializerMethodField()

    class Meta:
        model = Usuario
        fields = ['id', 'nombre', 'apellido', 'foto_url', 'rounded_foto_url', 'trabajo_domicilio',
                  'trabajo_local', 'rango_mapa_km', 'profesiones', 'localizacion', 'esta_abierta',
                  'is_owner_empresa', 'vende_productos', 'vende_servicios', 'vende_menu_diario',
                  'plan_rank',
                  'badge_mapa_url', 'plan_user_badge_url', 'plan_color', 'plan_slogan', 'plan_nombre',
                  'rating', 'cant_calif']
        read_only_fields = ['id', 'nombre', 'apellido', 'foto_url', 'rounded_foto_url',
                            'trabajo_domicilio', 'trabajo_local',
                            'rango_mapa_km', 'esta_abierta', 'is_owner_empresa']
        
    def get_profesiones(self, obj):
        from profesion.serializers import ProfesionSerializer
        usuario_profesiones = list(obj.usuario_profesiones.all())
        return [ProfesionSerializer(up.profesion).data for up in usuario_profesiones]

    def get_localizacion(self, obj):
        from usuario_localizacion.serializers import UsuarioLocalizacionSerializer

        primarias = getattr(obj, 'localizaciones_primarias', None)
        if primarias:
            usuario_localizacion = primarias[0]
        else:
            usuario_localizacion = (
                obj.localizaciones.filter(localizacion__isPrimary=True)
                .select_related('localizacion')
                .first()
            )

        if usuario_localizacion:
            return UsuarioLocalizacionSerializer(usuario_localizacion).data

        # Fallback: el candidato puede haber entrado al mapa por las coordenadas de
        # su EMPRESA (ver collect_bounds_map_candidates). Sin esto el pin llega al
        # frontend con `localizacion` en null y no se puede dibujar.
        empresa = self._get_empresa(obj)
        if empresa is None or empresa.latitud is None or empresa.longitud is None:
            return None

        detalle = None
        if empresa.localizacion_id:
            from localizacion.serializers import LocalizacionSerializer
            detalle = LocalizacionSerializer(empresa.localizacion).data

        if detalle is None:
            ubicacion = empresa.ubicacion or ''
            detalle = {
                'id': None,
                'ubicacion': ubicacion,
                'latitud': str(empresa.latitud),
                'longitud': str(empresa.longitud),
                'address': ubicacion,
                'notas': None,
                'interior_door': None,
                'city': ubicacion,
                'country': '',
                'county': '',
                'state': '',
                'isPrimary': True,
            }

        return {
            'id': None,
            'usuario': obj.id,
            'localizacion': None,
            'localizacion_detalle': detalle,
            'es_principal': True,
        }

    def _get_empresa(self, obj):
        if not hasattr(obj, '_cached_empresa_mapa'):
            obj._cached_empresa_mapa = obj.empresas_administradas.first()
        return obj._cached_empresa_mapa

    def get_vende_productos(self, obj):
        empresa = self._get_empresa(obj)
        return empresa.vende_productos if empresa else False

    def get_vende_servicios(self, obj):
        empresa = self._get_empresa(obj)
        return empresa.vende_servicios if empresa else False

    def get_vende_menu_diario(self, obj):
        empresa = self._get_empresa(obj)
        return bool(empresa and empresa.vende_menu_diario)

    def get_plan_rank(self, obj):
        from usuario.mapa_helpers import plan_rank_precio_from_usuario
        precio = plan_rank_precio_from_usuario(obj)
        return int(precio * 1000)

    def get_badge_mapa_url(self, obj):
        from suscripciones.temporadas import badge_mapa_efectivo
        return badge_mapa_efectivo(
            getattr(obj, 'active_plan_id', None), getattr(obj, 'active_plan_badge_mapa', None)
        )

    def get_plan_user_badge_url(self, obj):
        from suscripciones.temporadas import user_badge_efectivo
        return user_badge_efectivo(
            getattr(obj, 'active_plan_id', None), getattr(obj, 'active_plan_user_badge', None)
        )

    def get_plan_color(self, obj):
        return getattr(obj, 'active_plan_color', None)

    def get_plan_slogan(self, obj):
        return getattr(obj, 'active_plan_slogan', None)

    def get_plan_nombre(self, obj):
        return getattr(obj, 'active_plan_nombre', None)

    def get_esta_abierta(self, obj):
        empresa = self._get_empresa(obj)
        if not empresa:
            return None

        horarios_cache = self.context.get('horarios_por_empresa')
        if horarios_cache is not None:
            return horarios_cache.get(empresa.id) or None

        import datetime
        from django.utils import timezone

        now = timezone.localtime()
        dia_semana = str(now.weekday() + 1)

        horarios = empresa.horarios.filter(dia_semana=dia_semana, enabled=True).values(
            'hora_inicio', 'hora_fin'
        )

        if not horarios.exists():
            return None

        hoy = now.date()
        tz = now.tzinfo

        return [
            {
                'hora_inicio': datetime.datetime.combine(hoy, h['hora_inicio']).replace(tzinfo=tz).isoformat(),
                'hora_fin': datetime.datetime.combine(hoy, h['hora_fin']).replace(tzinfo=tz).isoformat(),
            }
            for h in horarios
        ]

class SocialLoginSerializer(serializers.Serializer):
    firebase_token = serializers.CharField(required=True)
    # Opcional: el email se toma preferentemente del token Firebase (Apple/Google/Facebook).
    email = serializers.EmailField(required=False, allow_blank=True, default='')
    nombre = serializers.CharField(required=False, allow_blank=True, default='')
    foto_url = serializers.CharField(required=False, allow_blank=True, default='')

class RequestPasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField()

class ConfirmPasswordResetSerializer(serializers.Serializer):
    token        = serializers.UUIDField()
    new_password = serializers.CharField(min_length=8)

class AdminUsuarioSerializer(UsuarioFotoApiMixin, serializers.ModelSerializer):
    """Serializer para el panel de admin de usuarios."""
    rol_detalle = RolSerializer(source='rol', read_only=True)
    empresa = serializers.SerializerMethodField()
    subscripcion_activa = serializers.SerializerMethodField()

    class Meta:
        model = Usuario
        fields = [
            'id', 'correo', 'nombre', 'apellido', 'telefono', 'foto_url', 'rounded_foto_url',
            'trabajo_domicilio', 'trabajo_local', 'is_owner_empresa',
            'is_active', 'is_staff', 'is_deleted', 'deleted_at',
            'rango_mapa_km', 'created_at', 'updated_at', 'rol', 'rol_detalle',
            'empresa', 'subscripcion_activa', 'rating', 'cant_calif',
            'rating_cliente', 'cant_calif_cliente', 'auto_aprobacion_trabajos',
            'defaultMessageReservation'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'deleted_at']

    def get_empresa(self, obj):
        if not obj.is_owner_empresa:
            return None
        from empresas.serializers import EmpresaSerializer
        empresa = obj.empresas_administradas.first()
        if not empresa:
            return None
        return EmpresaSerializer(empresa).data

    def get_subscripcion_activa(self, obj):
        if not obj.is_owner_empresa:
            return None
        from django.utils import timezone
        from suscripciones.models import Subscripcion
        from suscripciones.serializers import UsuarioSubscripcionActivaSerializer

        subscripcion = (
            Subscripcion.objects
            .filter(
                user_id=obj,
                cancelada=False,
                expiracion__gt=timezone.now(),
            )
            .select_related('plan_id')
            .order_by('-created_at')
            .first()
        )
        if not subscripcion:
            return None
        return UsuarioSubscripcionActivaSerializer(subscripcion).data


class AdminUsuarioUpdateSerializer(serializers.ModelSerializer):
    correo = serializers.EmailField(required=False)
    # Solo el admin puede setear la contraseña de una cuenta desde el panel
    # (write-only: nunca se devuelve). Vacío/omitido = no se cambia.
    password = serializers.CharField(
        required=False,
        allow_blank=True,
        write_only=True,
        min_length=6,
        max_length=128,
    )

    class Meta:
        model = Usuario
        fields = [
            'nombre',
            'apellido',
            'correo',
            'telefono',
            'foto_url',
            'rounded_foto_url',
            'trabajo_domicilio',
            'trabajo_local',
            'is_owner_empresa',
            'is_active',
            'is_staff',
            'rango_mapa_km',
            'rol',
            'auto_aprobacion_trabajos',
            'defaultMessageReservation',
            'password',
        ]

    def validate_correo(self, value):
        value = (value or '').strip().lower()
        usuario_actual = self.instance
        if Usuario.objects.filter(correo__iexact=value).exclude(pk=usuario_actual.pk).exists():
            raise serializers.ValidationError('Este correo ya está en uso.')
        return value

    def validate_password(self, value):
        # El campo permite blank (= no cambiar); si viene con contenido,
        # exigimos que no sea sólo espacios.
        if value is not None and value.strip() == '' and value != '':
            raise serializers.ValidationError('La contraseña no puede ser sólo espacios.')
        return value

    def update(self, instance, validated_data):
        # La contraseña se hashea con set_password; nunca se guarda en texto plano.
        password = validated_data.pop('password', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if password:
            instance.set_password(password)
            # Si el admin setea una contraseña para que el dueño pueda entrar,
            # la cuenta debe quedar habilitada: muchas empresas nacen con
            # is_active=False (registro_base) y el login rechaza inactivos
            # (authenticate() devuelve None), dando "Credenciales inválidas"
            # aunque la contraseña sea correcta.
            if not instance.is_deleted and 'is_active' not in validated_data:
                instance.is_active = True
        instance.save()
        return instance


class BusquedaAgregadaSerializer(serializers.Serializer):
    """Fila agregada de HistorialBusqueda.objects.values('query').annotate(...)."""
    query = serializers.CharField()
    ocurrencias = serializers.IntegerField()
    usuarios_unicos = serializers.IntegerField()
    ultima_busqueda = serializers.DateTimeField()
    profesion_sugerida = serializers.SerializerMethodField()

    def get_profesion_sugerida(self, obj):
        """Si el término buscado hace match con una profesión ya cargada, la
        devuelve (para que el admin vea que 'ya tenemos eso en la base')."""
        from django.contrib.postgres.search import TrigramSimilarity
        from profesion.models import Profesion

        query = (obj.get('query') if isinstance(obj, dict) else obj.query) or ''
        match = (
            Profesion.objects
            .annotate(similarity=TrigramSimilarity('nombre', query))
            .filter(similarity__gt=0.3)
            .order_by('-similarity')
            .first()
        )
        if not match:
            return None
        return {'id': match.id, 'nombre': match.nombre}


class HistorialBusquedaUsuarioSerializer(serializers.ModelSerializer):
    class Meta:
        model = Usuario
        fields = ['id', 'nombre', 'apellido', 'correo']


class HistorialBusquedaDetalleSerializer(serializers.ModelSerializer):
    usuario = HistorialBusquedaUsuarioSerializer(read_only=True)

    class Meta:
        model = HistorialBusqueda
        fields = ['id', 'query', 'usuario', 'resultados_count', 'created_at']