from localizacion.utils import calcular_distancia_km, reverse_geocode_country
from rest_framework import viewsets, status, generics
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated, IsAdminUser, BasePermission
from rest_framework_simplejwt.tokens import RefreshToken
from django.contrib.auth import authenticate
from django.db import transaction
from usuario.authentication import touch_token_activity
from usuario.models import Usuario, PasswordResetToken, HistorialBusqueda
from usuario.utils import obtener_localizacion_usuario, foto_usuario_api
from usuario.email_verification import (
    request_email_verification_code,
    confirm_email_verification_code,
    consume_email_verification_token,
)
from usuario_localizacion.models import UsuarioLocalizacion
from usuario_profesion.models import UsuarioProfesion
from usuario.serializers import (
    UsuarioSerializer, UsuarioCreateSerializer,
    ChangePasswordSerializer, LoginSerializer, RegistroSerializer,
    UpdateRangoMapaSerializer, FilterUsersMapaSerializer, UsuarioInMapaSerializer,
    UpdateUsuarioSerializer, ValidateEmailExistSerializer, SocialLoginSerializer,
    RequestPasswordResetSerializer, ConfirmPasswordResetSerializer,
    AdminUsuarioSerializer, AdminUsuarioUpdateSerializer,
    EnviarCodigoEmailSerializer, VerificarCodigoEmailSerializer,
    BusquedaAgregadaSerializer, HistorialBusquedaDetalleSerializer,
    RegistroBaseSerializer,
)
from localizacion.models import Localizacion
from empresas.models import Empresa
from empresas.utils import crear_empresa, validar_nombre_empresa_unico
from suscripciones.models import Subscripcion
# Columna real en BD para admin_id (p. ej. admin_id_id); el SQL evita suposiciones.
_EMPRESA_ADMIN_FK_COL = Empresa._meta.get_field("admin_id").column
from profesion.utils import obtener_profesion_por_id, get_or_create_vendedor_profesion
from decimal import Decimal 
from django.shortcuts import get_object_or_404
from django.db.models import Q, F
from decimal import Decimal
import math
import firebase_admin
from firebase_admin import credentials, auth as firebase_auth
from django.conf import settings
from django.db import connection
from django.db.models import Min
from usuario.search_service import buscar_unificado, recomendados_cercanos

def _precio_para_filtro(r: dict) -> float | None:
    if r.get('tipo') == 'producto':
        p = r.get('precio')
    else:
        p = r.get('precio_servicio') or r.get('precio')
    return float(p) if p is not None else None


from suscripciones.temporadas import user_badge_efectivo
from usuario.mapa_helpers import (
    batch_visibility_data as _batch_visibility_data,
    es_elegible_en_busqueda as _es_elegible_en_busqueda,
    es_visible_en_mapa as _es_visible_en_mapa,
    flag_mal_calificado as _flag_mal_calificado,
    plan_rank_tuple_from_sub as _plan_rank_tuple_from_sub,
    plan_rank_precio_from_sub as _plan_rank_precio_from_sub,
    resolve_map_users_from_bounds,
    resolve_map_users_national,
    serialize_usuarios_mapa,
)


def _mapa_audiencia_from_request(request) -> str:
    """Solo staff puede pedir usuarios comunes / todos en endpoints de mapa."""
    raw = (request.query_params.get('audiencia') or 'empresas').strip().lower()
    if raw not in ('empresas', 'usuarios', 'todos'):
        return 'empresas'
    if raw == 'empresas':
        return 'empresas'
    user = request.user
    if user and user.is_authenticated and (user.is_staff or user.is_superuser):
        return raw
    return 'empresas'


def _search_plan_fields(sub) -> dict:
    """plan_rank numérico (mismo criterio que el mapa) + marca del plan activo."""
    precio = _plan_rank_precio_from_sub(sub)
    plan = getattr(sub, 'plan_id', None) if sub is not None else None
    return {
        'plan_rank': int(precio * 1000),
        'plan_nombre': getattr(plan, 'nombre', None),
        'plan_user_badge_url': user_badge_efectivo(
            getattr(plan, 'id', None), getattr(plan, 'user_badge_url', None)
        ),
        'plan_color': getattr(plan, 'color', None),
        'plan_slogan': getattr(plan, 'slogan', None),
    }


def _sort_search_results(results: list, sort_by: str | None) -> None:
    """Orden del buscador.

    Primero el mejor plan (el que no paga queda al final). Dentro de cada grupo
    de plan manda la calificación, y un profesional mal calificado (3+ reseñas y
    promedio < 2.5) queda último de su propio grupo; la relevancia del texto se
    usa como desempate. Con `mas_cercanos` o `mejor_precio` manda lo que pidió el
    cliente y la calificación no interviene.
    """

    def key(x: dict) -> tuple:
        plan = -(int(x.get('plan_rank') or 0))
        text_rank = -float(x.get('rank') or 0)
        if sort_by == 'mas_cercanos':
            # Distancia real se calcula en FE; acá plan + relevancia de texto.
            return (plan, text_rank)
        if sort_by == 'mejor_precio':
            p = _precio_para_filtro(x)
            return (plan, p is None, p if p is not None else 0, text_rank)
        # Por defecto y "mejor valorados": calificación primero, texto como desempate.
        return (
            plan,
            _flag_mal_calificado(x.get('rating'), x.get('cant_calif')),
            -float(x.get('rating') or 0),
            text_rank,
        )

    results.sort(key=key)

SQL_QUERY = f"""
SELECT *
FROM (
    SELECT
        'usuario' AS tipo,
        u.id,
        CASE
            WHEN e.id IS NOT NULL THEN e.nombre
            ELSE NULLIF(
                TRIM(CONCAT_WS(' ', NULLIF(TRIM(u.nombre), ''), NULLIF(TRIM(u.apellido), ''))),
                ''
            )
        END AS titulo,
        string_agg(DISTINCT p.nombre, ', ') AS extra,
        u.foto_url,
        u.rounded_foto_url,
        NULL::numeric AS precio,
        NULL::text AS codigo,
        NULL::text AS foto_producto,
        CASE WHEN e.id IS NOT NULL THEN e.nombre ELSE NULL::text END AS empresa_nombre,
        e.id AS empresa_id,
        COALESCE(e.ubicacion, loc.city) AS ciudad,
        NULL::text AS pais,
        COALESCE(e.latitud, loc.latitud) AS latitud,
        COALESCE(e.longitud, loc.longitud) AS longitud,
        GREATEST(
            similarity(u.nombre, %s),
            similarity(u.apellido, %s),
            similarity(TRIM(CONCAT_WS(' ', u.nombre, u.apellido)), %s),
            CASE WHEN e.id IS NOT NULL THEN
                GREATEST(
                    similarity(e.nombre, %s),
                    COALESCE(similarity(e.descripcion, %s), 0),
                    COALESCE(similarity(e.ubicacion, %s), 0)
                )
            ELSE 0 END,
            COALESCE(MAX(similarity(p.nombre, %s)), 0)
        ) AS rank,
        u.rating,
        EXISTS(
            SELECT 1 FROM trabajo t
            WHERE t.profesional_id = u.id AND t."esUrgente" = true
        ) AS es_urgente,
        array_agg(DISTINCT p.id) FILTER (WHERE p.id IS NOT NULL) AS profesion_ids,
        NULL::numeric AS precio_servicio,
        NULL::integer AS producto_id,
        u.cant_calif,
        COALESCE(e.compartir_ubicacion_mapa, true) AS compartir_ubicacion_mapa,
        CASE WHEN e.id IS NOT NULL THEN e.nombre ELSE NULL::text END AS business_name
    FROM usuario u
    LEFT JOIN LATERAL (
        SELECT
            e0.id,
            e0.nombre,
            e0.descripcion,
            e0.ubicacion,
            e0.latitud,
            e0.longitud,
            e0.compartir_ubicacion_mapa
        FROM empresa e0
        WHERE e0.{_EMPRESA_ADMIN_FK_COL} = u.id
          AND NOT COALESCE(e0.is_deleted, false)
          AND COALESCE(e0.activa, true)
        ORDER BY e0.id
        LIMIT 1
    ) e ON TRUE
    LEFT JOIN usuario_localizacion ul ON ul.usuario_id = u.id AND ul.es_principal = true
    LEFT JOIN localizacion loc ON loc.id = ul.localizacion_id
    LEFT JOIN usuario_profesion up ON up.usuario_id = u.id
    LEFT JOIN profesion p ON p.id = up.profesion_id
    WHERE
        u.id != %s
        AND u.is_active = true
        AND (
            u.nombre %% %s
            OR u.nombre ILIKE %s
            OR u.apellido %% %s
            OR u.apellido ILIKE %s
            OR TRIM(CONCAT_WS(' ', u.nombre, u.apellido)) %% %s
            OR TRIM(CONCAT_WS(' ', u.nombre, u.apellido)) ILIKE %s
            OR (
                e.id IS NOT NULL
                AND (
                    e.nombre %% %s
                    OR e.nombre ILIKE %s
                    OR e.descripcion %% %s
                    OR e.descripcion ILIKE %s
                    OR e.ubicacion %% %s
                    OR e.ubicacion ILIKE %s
                )
            )
            OR p.nombre %% %s
            OR p.nombre ILIKE %s
        )
    GROUP BY u.id, u.foto_url, u.rounded_foto_url, u.nombre, u.apellido, u.cant_calif,
        e.id, e.nombre, e.descripcion, e.ubicacion, e.latitud, e.longitud, e.compartir_ubicacion_mapa,
        loc.latitud, loc.longitud, loc.city

    UNION ALL

    SELECT
        'producto' AS tipo,
        u.id,
        pr.nombre AS titulo,
        pr.descripcion AS extra,
        NULL,
        NULL,
        pr.precio,
        pr.codigo,
        pr.foto,
        e.nombre,
        e.id,
        NULL::text AS ciudad,
        NULL::text AS pais,
        e.latitud,
        e.longitud,
        GREATEST(
            similarity(pr.nombre, %s),
            COALESCE(similarity(pr.descripcion, %s), 0)
        ) AS rank,
        0::numeric AS rating,
        false AS es_urgente,
        NULL::integer[] AS profesion_ids,
        NULL::numeric AS precio_servicio,
        pr.id AS producto_id,
        0::integer AS cant_calif,
        COALESCE(e.compartir_ubicacion_mapa, true) AS compartir_ubicacion_mapa,
        e.nombre AS business_name
    FROM producto pr
    JOIN empresa e ON e.id = pr.empresa_id AND NOT COALESCE(e.is_deleted, false) AND COALESCE(e.activa, true)
    JOIN usuario u ON u.id = e.{_EMPRESA_ADMIN_FK_COL}
    WHERE
        u.id != %s
        AND (
            pr.nombre %% %s
            OR pr.descripcion %% %s
            OR pr.codigo %% %s
            OR pr.nombre ILIKE %s
            OR pr.descripcion ILIKE %s
            OR pr.codigo ILIKE %s
        )
) combined
ORDER BY rank DESC
LIMIT %s;
"""

# Feed de recomendados: MISMA forma de fila que SQL_QUERY (para reusar el shape en el
# front), pero SIN filtro de texto y separado por categoría (profesionales / productos /
# servicios) para no mezclar todo. El orden final por cercanía se calcula en Python.
# Las 3 consultas devuelven exactamente las mismas columnas y en el mismo orden.

SQL_REC_PROFESIONALES = f"""
SELECT
    'usuario' AS tipo,
    u.id,
    CASE
        WHEN e.id IS NOT NULL THEN e.nombre
        ELSE NULLIF(
            TRIM(CONCAT_WS(' ', NULLIF(TRIM(u.nombre), ''), NULLIF(TRIM(u.apellido), ''))),
            ''
        )
    END AS titulo,
    string_agg(DISTINCT p.nombre, ', ') AS extra,
    u.foto_url,
    u.rounded_foto_url,
    NULL::numeric AS precio,
    NULL::text AS codigo,
    NULL::text AS foto_producto,
    CASE WHEN e.id IS NOT NULL THEN e.nombre ELSE NULL::text END AS empresa_nombre,
    e.id AS empresa_id,
    COALESCE(e.ubicacion, loc.city) AS ciudad,
    NULL::text AS pais,
    COALESCE(e.latitud, loc.latitud) AS latitud,
    COALESCE(e.longitud, loc.longitud) AS longitud,
    COALESCE(u.rating, 0) AS rank,
    u.rating,
    EXISTS(
        SELECT 1 FROM trabajo t
        WHERE t.profesional_id = u.id AND t."esUrgente" = true
    ) AS es_urgente,
    array_agg(DISTINCT p.id) FILTER (WHERE p.id IS NOT NULL) AS profesion_ids,
    NULL::numeric AS precio_servicio,
    NULL::integer AS producto_id,
    u.cant_calif,
    COALESCE(e.compartir_ubicacion_mapa, true) AS compartir_ubicacion_mapa,
    CASE WHEN e.id IS NOT NULL THEN e.nombre ELSE NULL::text END AS business_name
FROM usuario u
LEFT JOIN LATERAL (
    SELECT e0.id, e0.nombre, e0.descripcion, e0.ubicacion, e0.latitud, e0.longitud, e0.compartir_ubicacion_mapa
    FROM empresa e0
    WHERE e0.{_EMPRESA_ADMIN_FK_COL} = u.id
      AND NOT COALESCE(e0.is_deleted, false)
      AND COALESCE(e0.activa, true)
    ORDER BY e0.id
    LIMIT 1
) e ON TRUE
LEFT JOIN usuario_localizacion ul ON ul.usuario_id = u.id AND ul.es_principal = true
LEFT JOIN localizacion loc ON loc.id = ul.localizacion_id
LEFT JOIN usuario_profesion up ON up.usuario_id = u.id
LEFT JOIN profesion p ON p.id = up.profesion_id
WHERE
    u.id != %s
    AND u.is_active = true
    AND e.id IS NOT NULL
GROUP BY u.id, u.foto_url, u.rounded_foto_url, u.nombre, u.apellido, u.cant_calif, u.rating,
    e.id, e.nombre, e.descripcion, e.ubicacion, e.latitud, e.longitud, e.compartir_ubicacion_mapa,
    loc.latitud, loc.longitud, loc.city
ORDER BY rank DESC
LIMIT %s;
"""

SQL_REC_PRODUCTOS = f"""
SELECT
    'producto' AS tipo,
    u.id,
    pr.nombre AS titulo,
    pr.descripcion AS extra,
    NULL::text AS foto_url,
    NULL::text AS rounded_foto_url,
    pr.precio,
    pr.codigo,
    pr.foto AS foto_producto,
    e.nombre AS empresa_nombre,
    e.id AS empresa_id,
    NULL::text AS ciudad,
    NULL::text AS pais,
    e.latitud,
    e.longitud,
    0::numeric AS rank,
    0::numeric AS rating,
    false AS es_urgente,
    NULL::integer[] AS profesion_ids,
    NULL::numeric AS precio_servicio,
    pr.id AS producto_id,
    0::integer AS cant_calif,
    COALESCE(e.compartir_ubicacion_mapa, true) AS compartir_ubicacion_mapa,
    e.nombre AS business_name
FROM producto pr
JOIN empresa e ON e.id = pr.empresa_id AND NOT COALESCE(e.is_deleted, false) AND COALESCE(e.activa, true)
JOIN usuario u ON u.id = e.{_EMPRESA_ADMIN_FK_COL}
WHERE
    u.id != %s
    AND NOT COALESCE(pr.is_deleted, false)
ORDER BY pr.id DESC
LIMIT %s;
"""

SQL_REC_SERVICIOS = f"""
SELECT
    'servicio' AS tipo,
    u.id,
    s.nombre AS titulo,
    NULLIF(s.notas, '') AS extra,
    u.foto_url,
    u.rounded_foto_url,
    s.precio,
    NULL::text AS codigo,
    NULLIF(s.foto, '') AS foto_producto,
    CASE WHEN e.id IS NOT NULL THEN e.nombre ELSE NULL::text END AS empresa_nombre,
    e.id AS empresa_id,
    COALESCE(e.ubicacion, loc.city) AS ciudad,
    NULL::text AS pais,
    COALESCE(e.latitud, loc.latitud) AS latitud,
    COALESCE(e.longitud, loc.longitud) AS longitud,
    COALESCE(u.rating, 0) AS rank,
    u.rating,
    false AS es_urgente,
    ARRAY[s.profesion_id]::integer[] AS profesion_ids,
    s.precio AS precio_servicio,
    NULL::integer AS producto_id,
    u.cant_calif,
    COALESCE(e.compartir_ubicacion_mapa, true) AS compartir_ubicacion_mapa,
    CASE WHEN e.id IS NOT NULL THEN e.nombre ELSE NULL::text END AS business_name
FROM usuario_servicios s
JOIN usuario u ON u.id = s.usuario_id AND u.is_active = true
LEFT JOIN LATERAL (
    SELECT e0.id, e0.nombre, e0.ubicacion, e0.latitud, e0.longitud, e0.compartir_ubicacion_mapa
    FROM empresa e0
    WHERE e0.{_EMPRESA_ADMIN_FK_COL} = u.id
      AND NOT COALESCE(e0.is_deleted, false)
      AND COALESCE(e0.activa, true)
    ORDER BY e0.id
    LIMIT 1
) e ON TRUE
LEFT JOIN usuario_localizacion ul ON ul.usuario_id = u.id AND ul.es_principal = true
LEFT JOIN localizacion loc ON loc.id = ul.localizacion_id
WHERE
    u.id != %s
    AND NOT COALESCE(s.is_deleted, false)
ORDER BY rank DESC
LIMIT %s;
"""

# Mapea el parámetro ?tipo= del front a la consulta correspondiente.
SQL_REC_POR_TIPO = {
    'profesional': SQL_REC_PROFESIONALES,
    'producto': SQL_REC_PRODUCTOS,
    'servicio': SQL_REC_SERVICIOS,
}

class IsSelfOrAdmin(BasePermission):
    """
    Permiso de objeto: solo el propio usuario o un admin pueden
    modificar/eliminar un Usuario vía los endpoints genéricos del ViewSet.
    Sin esto, cualquier usuario autenticado podía editar/borrar cualquier
    otra cuenta llamando PATCH/DELETE /api/usuarios/{id}/.
    """

    def has_object_permission(self, request, view, obj):
        user = request.user
        return bool(
            user and user.is_authenticated
            and (user.id == obj.id or user.is_staff or user.is_superuser)
        )


class UsuarioViewSet(viewsets.ModelViewSet):
    queryset = Usuario.objects.all()
    serializer_class = UsuarioSerializer

    # Endpoints públicos de auth/registro (sin login).
    # Security: rate-limit / OTP / firebase / cooldown — no JWT.
    PUBLIC_AUTH_ACTIONS = frozenset({
        'create',
        'login',
        'registro',
        'registro_base',
        'validate_email',
        'enviar_codigo_verificacion',
        'verificar_codigo_email',
        'social_login',
        'request_reset_password',
        'confirm_reset_password',
    })

    PUBLIC_READ_ACTIONS = frozenset({
        'filter_users_mapa',
        'search',
        'recomendados',
        'top_nacionales',
        'top_zona',
        'retrieve',
    })

    def get_serializer_class(self):
        if self.action == 'create':
            return UsuarioCreateSerializer
        if self.action in ('update', 'partial_update'):
            # Allowlist de campos: evita que update/partial_update (generico)
            # permita escalar privilegios (is_staff, is_superuser, rol, etc.)
            # incluso cuando el propio dueño edita su cuenta.
            return UpdateUsuarioSerializer
        if self.action == 'retrieve':
            user = getattr(self.request, 'user', None)
            if not user or not user.is_authenticated:
                from .serializers import UsuarioPublicoSerializer
                return UsuarioPublicoSerializer
        return UsuarioSerializer

    def get_permissions(self):
        # Nota: get_permissions pisa permission_classes del @action; hay que listar acá.
        if self.action in self.PUBLIC_AUTH_ACTIONS or self.action in self.PUBLIC_READ_ACTIONS:
            return [AllowAny()]
        if self.action in ('update', 'partial_update', 'destroy'):
            return [IsAuthenticated(), IsSelfOrAdmin()]
        return [IsAuthenticated()]

    def destroy(self, request, *args, **kwargs):
        # Soft-delete (consistente con delete_me/AdminUsuarioViewSet) en vez
        # de un hard-delete: evita perder datos relacionados por error o abuso.
        from django.utils import timezone

        usuario = self.get_object()
        usuario.is_deleted = True
        usuario.is_active = False
        usuario.deleted_at = timezone.now()
        usuario.save(update_fields=['is_deleted', 'is_active', 'deleted_at'])
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_authenticators(self):
        # Patrón recomendado para pre-auth: no exigir/validar JWT.
        # Evita 401 si el cliente manda un Bearer viejo/inválido en registro.
        if getattr(self, 'action', None) in self.PUBLIC_AUTH_ACTIONS:
            return []
        return super().get_authenticators()

    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)

        usuario = self.get_object()
        es_dueño = request.user.is_authenticated and request.user.id == usuario.id
        if usuario.is_owner_empresa and not es_dueño:
            from suscripciones.utils import tiene_subscripcion_activa
            from usuario.utils import registrar_visita_perfil

            if not tiene_subscripcion_activa(usuario):
                registrar_visita_perfil(usuario, request)

        return response

    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='validate-email')
    def validate_email(self, request):
        serializer = ValidateEmailExistSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        emailExist = Usuario.objects.filter(correo=serializer.validated_data['email']).exists()
        if emailExist:
            return Response(
                {'error': 'El correo ya está registrado'},
                status=status.HTTP_400_BAD_REQUEST
            )
        return Response(
            {'message': 'Correo disponible'},
            status=status.HTTP_200_OK
        )

    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='enviar-codigo-verificacion')
    def enviar_codigo_verificacion(self, request):
        """Envía OTP al correo antes de crear la cuenta (registro email/password)."""
        serializer = EnviarCodigoEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = request_email_verification_code(serializer.validated_data['email'])
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='verificar-codigo-email')
    def verificar_codigo_email(self, request):
        """Valida el OTP y devuelve email_verification_token para el registro."""
        serializer = VerificarCodigoEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = confirm_email_verification_code(
            serializer.validated_data['email'],
            serializer.validated_data['codigo'],
        )
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], permission_classes=[AllowAny])
    def registro(self, request):
        import logging
        logger = logging.getLogger(__name__)

        serializer = RegistroSerializer(data=request.data)
        if not serializer.is_valid():
            logger.warning(
                'Registro 400: errors=%s keys=%s email=%s has_otp=%s has_firebase=%s',
                serializer.errors,
                list(request.data.keys()) if hasattr(request.data, 'keys') else type(request.data),
                request.data.get('email'),
                bool(request.data.get('email_verification_token')),
                bool(request.data.get('firebase_token')),
            )
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data

        try:
            with transaction.atomic():
                es_empresa = bool(data.get('es_empresa', False))
                lat = data.get('latitude')
                lng = data.get('longitude')

                if es_empresa and (lat is None or lng is None):
                    raise ValueError('Las coordenadas son requeridas para crear una empresa')

                rango_mapa = data.get('rango_mapa_km')
                if es_empresa and rango_mapa is None:
                    rango_mapa = Decimal('10.00')
                if rango_mapa is None:
                    rango_mapa = Decimal('10.00')

                from rol.models import Rol
                rol = Rol.objects.filter(
                    nombre='profesional' if es_empresa else 'usuario'
                ).first()

                usuario = Usuario.objects.create_user(
                    correo=data['email'],
                    password=data['password'],
                    nombre=data['nombre'],
                    apellido=data['apellido'],
                    foto_url=data.get('foto_url') or '',
                    trabajo_domicilio=bool(data.get('trabajo_domicilio', False)),
                    trabajo_local=bool(data.get('trabajo_local', False)),
                    telefono=data.get('telefono') or '',
                    is_owner_empresa=es_empresa,
                    rol=rol,
                    rounded_foto_url=data.get('rounded_foto_url') or '',
                    rango_mapa_km=rango_mapa,
                    invitado_por=data.get('invitador'),
                )

                if data.get('email_verified_via') == 'otp':
                    consume_email_verification_token(
                        data['email'],
                        data.get('email_verification_token') or '',
                    )

                pais_nombre = ''
                if lat is not None and lng is not None:
                    # País de la dirección principal (lat/lng del signup) por
                    # reverse geocoding — no se le pide el país al usuario.
                    pais_nombre = reverse_geocode_country(lat, lng)
                    localizacion = Localizacion.objects.create(
                        ubicacion=data.get('direction_name') or '',
                        latitud=lat,
                        longitud=lng,
                        address=data.get('direction_name') or '',
                        city='',
                        country=pais_nombre,
                        county='',
                        state='',
                        isPrimary=True,
                    )

                    UsuarioLocalizacion.objects.create(
                        usuario=usuario,
                        localizacion=localizacion,
                        es_principal=True,
                    )

                for profesion_id in data.get('profesion_ids') or []:
                    profesion = obtener_profesion_por_id(profesion_id)
                    if profesion:
                        UsuarioProfesion.objects.create(
                            usuario=usuario,
                            profesion=profesion,
                        )

                if es_empresa and (
                    data.get('vende_productos', False)
                    or data.get('vende_menu_diario', False)
                ):
                    vendedor = get_or_create_vendedor_profesion()
                    UsuarioProfesion.objects.get_or_create(
                        usuario=usuario,
                        profesion=vendedor,
                    )

                if es_empresa:
                    localizacion_empresa = UsuarioLocalizacion.objects.filter(usuario=usuario).first()
                    nombre_empresa = (data.get('nombre_empresa') or '').strip()
                    if not nombre_empresa:
                        nombre_empresa = f"{usuario.nombre} {usuario.apellido}".strip()
                    if not validar_nombre_empresa_unico(nombre_empresa):
                        raise ValueError(
                            f"Ya existe una empresa con el nombre '{nombre_empresa}'"
                        )
                    pais_codigo = Empresa.COUNTRY_NAME_TO_CODE.get(pais_nombre.strip().lower()) if pais_nombre else None
                    empresa_creada = crear_empresa(
                        nombre=nombre_empresa,
                        ubicacion=data.get('direction_name') or '',
                        latitud=lat,
                        longitud=lng,
                        admin_id=usuario,
                        descripcion='',
                        unipersonal=True,
                        localizacion=localizacion_empresa.localizacion if localizacion_empresa else None,
                        vende_productos=data.get('vende_productos', False),
                        vende_servicios=data.get('vende_servicios', True),
                        vende_menu_diario=data.get('vende_menu_diario', False),
                        compartir_ubicacion_mapa=data.get('compartir_ubicacion_mapa', True),
                        pais=pais_codigo,
                    )
                    if data.get('rubros'):
                        empresa_creada.rubros.set(data['rubros'])

                usuario_id = usuario.id

            # Tokens + serialize fuera del atomic: si falla el serializer, la cuenta ya quedó creada.
            usuario = Usuario.objects.get(pk=usuario_id)
            touch_token_activity(usuario)

            # Bienvenida a profesionales (empresa): mensaje de chat + email con promo.
            # Nunca bloquear el registro si Redis/Celery está caído.
            if es_empresa:
                def _enqueue_bienvenida(uid=usuario_id):
                    try:
                        from notificaciones.tasks import enviar_bienvenida_profesional
                        enviar_bienvenida_profesional.delay(uid)
                    except Exception as exc:
                        logger.warning(
                            'No se pudo encolar bienvenida profesional (usuario=%s): %s',
                            uid,
                            exc,
                        )

                transaction.on_commit(_enqueue_bienvenida)

            # Premio de invitación al profesional que invitó (si vino con un código válido).
            # Nunca bloquear el registro si esto falla.
            if usuario.invitado_por_id:
                def _otorgar_premio(invitador_id=usuario.invitado_por_id):
                    try:
                        from suscripciones.services.referidos_service import otorgar_premio_invitacion
                        invitador = Usuario.objects.get(pk=invitador_id)
                        otorgar_premio_invitacion(invitador)
                    except Exception as exc:
                        logger.warning(
                            'No se pudo otorgar premio de invitación (invitador=%s): %s',
                            invitador_id,
                            exc,
                        )

                transaction.on_commit(_otorgar_premio)

            refresh = RefreshToken.for_user(usuario)
            try:
                user_data = UsuarioSerializer(usuario, context={'request': request}).data
            except Exception:
                user_data = {
                    'id': usuario.id,
                    'correo': usuario.correo,
                    'nombre': usuario.nombre,
                    'apellido': usuario.apellido,
                    'telefono': usuario.telefono,
                    'foto_url': usuario.foto_url or '',
                    'rounded_foto_url': usuario.rounded_foto_url or '',
                    'is_owner_empresa': usuario.is_owner_empresa,
                    'trabajo_domicilio': usuario.trabajo_domicilio,
                    'trabajo_local': usuario.trabajo_local,
                    'rango_mapa_km': str(usuario.rango_mapa_km),
                }

            return Response({
                'user': user_data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                },
            }, status=status.HTTP_201_CREATED)
        except ValueError as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as e:
            return Response(
                {'error': f'Error al crear el usuario: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='registro-base')
    def registro_base(self, request):
        """Alta "base" de un profesional inactivo a partir de un negocio de Google Places.

        Pensado para el alta masiva desde la web de prospección: por cada negocio
        que devuelve Places se crea una cuenta `is_active=False` con la info
        disponible + plan base + servicios/horarios base + localización + empresa
        unipersonal. Idempotente por `place_id` (o por correo derivado del nombre):
        si ya existe la cuenta, responde 200 `created=false` sin duplicar.
        """
        import logging
        import secrets
        import re
        import unicodedata
        from datetime import time as dtime
        from django.utils import timezone

        from suscripciones.models import Plan, SubscripcionStatus
        from empresas.models import Horarios
        from profesion.models import Profesion
        from servicios.models import Servicio
        from servicios.base_catalog import (
            servicios_base_para,
            foto_base_para,
            BASE_HORARIOS,
            BASE_DIVISA,
        )

        logger = logging.getLogger(__name__)

        serializer = RegistroBaseSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data

        # Resolver profesión (por id o por nombre).
        profesion = None
        if data.get('profesion_id'):
            profesion = obtener_profesion_por_id(data['profesion_id'])
        if profesion is None and (data.get('profesion_nombre') or '').strip():
            profesion = Profesion.objects.filter(
                nombre__iexact=data['profesion_nombre'].strip()
            ).first()
        if profesion is None:
            return Response(
                {'error': 'Profesión no encontrada'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Correo determinístico para idempotencia.
        def _slug(texto):
            s = unicodedata.normalize('NFKD', texto or '')
            s = ''.join(c for c in s if not unicodedata.combining(c)).lower()
            s = re.sub(r'[^a-z0-9]+', '-', s).strip('-')
            return s[:60] or 'negocio'

        place_id = (data.get('place_id') or '').strip()
        slug = _slug(place_id or data['nombre'])
        correo = f"base-{slug}@fixeo.local"

        existente = Usuario.objects.filter(correo__iexact=correo).first()
        if existente:
            return Response(
                {'created': False, 'usuario_id': existente.id, 'correo': correo},
                status=status.HTTP_200_OK,
            )

        lat = data.get('latitude')
        lng = data.get('longitude')

        try:
            with transaction.atomic():
                usuario = Usuario.objects.create_user(
                    correo=correo,
                    password=secrets.token_urlsafe(24),
                    nombre=data['nombre'][:100],
                    apellido='',
                    telefono=data.get('telefono') or '',
                    is_owner_empresa=True,
                    is_configured=False,
                )
                # Cuenta base: inactiva hasta que el profesional real la reclame/active.
                usuario.is_active = False
                usuario.save(update_fields=['is_active'])

                UsuarioProfesion.objects.create(usuario=usuario, profesion=profesion)

                # Plan base = el activo más barato. Suscripción opcional (no romper si no hay planes).
                plan = Plan.objects.filter(activo=True).order_by('precio').first()
                if plan:
                    Subscripcion.objects.create(
                        user_id=usuario,
                        plan_id=plan,
                        expiracion=timezone.now() + plan.duracion,
                        jobs_restantes=plan.cantidad_jobs,
                        status=SubscripcionStatus.ACTIVE,
                    )

                localizacion = None
                if lat is not None and lng is not None:
                    localizacion = Localizacion.objects.create(
                        ubicacion=data.get('direccion') or '',
                        latitud=lat,
                        longitud=lng,
                        address=data.get('direccion') or '',
                        city='',
                        country='',
                        county='',
                        state='',
                        isPrimary=True,
                    )
                    UsuarioLocalizacion.objects.create(
                        usuario=usuario,
                        localizacion=localizacion,
                        es_principal=True,
                    )

                # Empresa unipersonal (necesaria para colgar los horarios). El nombre
                # debe ser único: si choca, sufijar con el slug del place/negocio.
                nombre_empresa = data['nombre'][:200]
                if not validar_nombre_empresa_unico(nombre_empresa):
                    nombre_empresa = f"{nombre_empresa[:180]} ({slug[:12]})"
                empresa = None
                try:
                    empresa = crear_empresa(
                        nombre=nombre_empresa,
                        ubicacion=data.get('direccion') or '',
                        latitud=lat if lat is not None else Decimal('0'),
                        longitud=lng if lng is not None else Decimal('0'),
                        admin_id=usuario,
                        descripcion='',
                        unipersonal=True,
                        localizacion=localizacion,
                        vende_productos=False,
                        vende_servicios=True,
                        vende_menu_diario=False,
                        compartir_ubicacion_mapa=True,
                    )
                    # La empresa base nace DESACTIVADA, en coherencia con el usuario
                    # inactivo: no aparece en búsquedas/mapa y el admin la muestra
                    # como inactiva (botón "Activar", no "Desactivar"). Se reactiva
                    # cuando el profesional real reclame la cuenta.
                    empresa.activa = False
                    empresa.save(update_fields=['activa'])
                except ValueError:
                    # Nombre de empresa duplicado pese al sufijo: seguimos sin empresa/horarios.
                    empresa = None

                if empresa is not None:
                    Horarios.objects.bulk_create([
                        Horarios(
                            empresa=empresa,
                            dia_semana=h['dia_semana'],
                            hora_inicio=dtime.fromisoformat(h['hora_inicio']),
                            hora_fin=dtime.fromisoformat(h['hora_fin']),
                            enabled=True,
                        )
                        for h in BASE_HORARIOS
                    ])

                servicios_def = servicios_base_para(profesion.nombre)
                foto_profesion = foto_base_para(profesion.nombre) or (profesion.logo_svg_url or '')
                servicios = Servicio.objects.bulk_create([
                    Servicio(
                        usuario=usuario,
                        profesion=profesion,
                        nombre=s['nombre'][:200],
                        precio=s['precio'],
                        divisa=s.get('divisa', BASE_DIVISA),
                        tiempo=s['tiempo'],
                        foto=(s.get('foto') or foto_profesion)[:500],
                        acepta_domicilio=True,
                        acepta_retiro=True,
                    )
                    for s in servicios_def
                ])

                usuario_id = usuario.id
                empresa_id = empresa.id if empresa else None
                servicios_creados = len(servicios)

            return Response(
                {
                    'created': True,
                    'usuario_id': usuario_id,
                    'empresa_id': empresa_id,
                    'correo': correo,
                    'servicios': servicios_creados,
                    'is_active': False,
                },
                status=status.HTTP_201_CREATED,
            )
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception('registro_base fallo para %s: %s', correo, e)
            return Response(
                {'error': f'Error al crear la cuenta base: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @action(detail=False, methods=['post'], permission_classes=[AllowAny])
    def login(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        user = authenticate(
            username=serializer.validated_data['correo'],
            password=serializer.validated_data['password']
        )
        
        if user is None:
            return Response(
                {'error': 'Credenciales inválidas'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        if user.is_deleted or not user.is_active:
            return Response(
                {'error': 'Esta cuenta fue eliminada'},
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        touch_token_activity(user)
        refresh = RefreshToken.for_user(user)
        user_data = UsuarioSerializer(user).data
        
        return Response({
            'user': user_data,
            'tokens': {
                'refresh': str(refresh),
                'access': str(refresh.access_token),
            }
        })

    @action(detail=False, methods=['post'], permission_classes=[IsAuthenticated])
    def logout(self, request):
        try:
            refresh_token = request.data.get('refresh_token')
            token = RefreshToken(refresh_token)
            token.blacklist()

            device_token = request.data.get('device_token')
            if device_token:
                from notificaciones.device_token_service import deactivate_device_token_for_user
                deactivate_device_token_for_user(request.user, device_token)

            return Response({'message': 'Logout exitoso'}, status=status.HTTP_200_OK)
        except Exception:
            return Response({'error': 'Token inválido'}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated])
    def me(self, request):
        if request.user.is_deleted or not request.user.is_active:
            return Response(
                {'error': 'Esta cuenta fue eliminada'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        serializer = self.get_serializer(request.user)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated], url_path='admin/buscar')
    def admin_buscar_usuarios(self, request):
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Sin permisos'}, status=status.HTTP_403_FORBIDDEN)

        q = request.query_params.get('q', '').strip()
        if not q:
            return Response({'error': 'Parámetro q requerido'}, status=status.HTTP_400_BAD_REQUEST)

        from suscripciones.models import Subscripcion
        from django.utils import timezone

        filtro = Q(nombre__icontains=q) | Q(apellido__icontains=q) | Q(correo__icontains=q)
        if q.isdigit():
            filtro |= Q(id=int(q))

        usuarios = Usuario.objects.filter(filtro).select_related('rol')[:20]

        resultado = []
        for u in usuarios:
            sub = (
                Subscripcion.objects
                .filter(user_id=u, cancelada=False, expiracion__gt=timezone.now())
                .select_related('plan_id')
                .order_by('-created_at')
                .first()
            )
            resultado.append({
                'id': u.id,
                'nombre': u.nombre,
                'apellido': u.apellido,
                'correo': u.correo,
                'rol': u.rol.nombre if u.rol else ('owner' if u.is_owner_empresa else 'usuario'),
                'fecha_registro': u.created_at,
                'suscripcion': {
                    'activa': True,
                    'plan': sub.plan_id.nombre if sub and sub.plan_id else None,
                    'fecha_vencimiento': sub.expiracion,
                } if sub else None,
            })

        return Response(resultado)


    @action(detail=True, methods=['get'], permission_classes=[IsAuthenticated], url_path='admin/stats')
    def admin_usuario_stats(self, request, pk=None):
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Sin permisos'}, status=status.HTTP_403_FORBIDDEN)

        from suscripciones.models import Subscripcion
        from django.utils import timezone

        u = get_object_or_404(Usuario.objects.select_related('rol'), pk=pk)
        sub = (
            Subscripcion.objects
            .filter(user_id=u, cancelada=False, expiracion__gt=timezone.now())
            .select_related('plan_id')
            .order_by('-created_at')
            .first()
        )

        return Response({
            'id': u.id,
            'nombre': u.nombre,
            'apellido': u.apellido,
            'correo': u.correo,
            'rol': u.rol.nombre if u.rol else ('owner' if u.is_owner_empresa else 'usuario'),
            'fecha_registro': u.created_at,
            'suscripcion': {
                'activa': True,
                'plan': sub.plan_id.nombre if sub and sub.plan_id else None,
                'fecha_vencimiento': sub.expiracion,
            } if sub else None,
        })


    @action(detail=False, methods=['post'], permission_classes=[IsAuthenticated], url_path='admin/extender-suscripcion')
    def admin_extender_suscripcion(self, request):
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Sin permisos'}, status=status.HTTP_403_FORBIDDEN)

        from suscripciones.models import Subscripcion
        from django.utils import timezone
        from datetime import timedelta

        usuario_id = request.data.get('usuario_id')
        dias       = int(request.data.get('dias', 30))

        if not usuario_id:
            return Response({'error': 'usuario_id requerido'}, status=status.HTTP_400_BAD_REQUEST)

        u = get_object_or_404(Usuario, pk=usuario_id)
        sub = (
            Subscripcion.objects
            .filter(user_id=u, cancelada=False, expiracion__gt=timezone.now())
            .order_by('-created_at')
            .first()
        )

        if not sub:
            return Response({'error': 'El usuario no tiene suscripción activa'}, status=status.HTTP_404_NOT_FOUND)

        base = sub.expiracion if sub.expiracion > timezone.now() else timezone.now()
        sub.expiracion = base + timedelta(days=dias)
        sub.save(update_fields=['expiracion'])

        return Response({
            'message': f'Suscripción extendida {dias} días',
            'nueva_expiracion': sub.expiracion,
        })

    @action(detail=False, methods=['patch', 'put'], permission_classes=[IsAuthenticated], url_path='update_me')
    def update_me(self, request):
        usuario = request.user

        serializer = UpdateUsuarioSerializer(
            usuario,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        user_data = UsuarioSerializer(usuario).data

        return Response({
            'message': 'Información actualizada exitosamente',
            'user': user_data
        })

    @action(detail=False, methods=['post'], permission_classes=[IsAuthenticated], url_path='delete_me')
    def delete_me(self, request):
        from django.utils import timezone
        from notificaciones.models import DeviceToken

        usuario = request.user

        if usuario.is_deleted or not usuario.is_active:
            return Response(
                {'error': 'La cuenta ya fue eliminada'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        refresh_token = request.data.get('refresh_token')
        if refresh_token:
            try:
                RefreshToken(refresh_token).blacklist()
            except Exception:
                pass

        usuario.is_deleted = True
        usuario.is_active = False
        usuario.deleted_at = timezone.now()
        usuario.save(update_fields=['is_deleted', 'is_active', 'deleted_at'])

        DeviceToken.objects.filter(usuario=usuario).delete()

        return Response(
            {'message': 'Cuenta eliminada exitosamente'},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['post'], permission_classes=[IsAuthenticated])
    def change_password(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        user = request.user
        if not user.check_password(serializer.validated_data['old_password']):
            return Response(
                {'error': 'Contraseña actual incorrecta'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        user.set_password(serializer.validated_data['new_password'])
        user.save()
        
        return Response({'message': 'Contraseña cambiada exitosamente'})

    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='request-reset-password')
    def request_reset_password(self, request):
        from notificaciones.email_service import send_password_reset_email

        serializer = RequestPasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = (serializer.validated_data['email'] or '').strip().lower()
        usuario = Usuario.objects.filter(correo__iexact=email, is_deleted=False).first()

        # Misma respuesta siempre (no filtrar existencia de cuentas).
        if usuario:
            PasswordResetToken.objects.filter(usuario=usuario, used=False).update(used=True)
            reset_token = PasswordResetToken.objects.create(usuario=usuario)
            frontend = (getattr(settings, 'FRONTEND_URL', None) or 'http://localhost:8081').rstrip('/')
            reset_url = f"{frontend}/resetPassword?token={reset_token.token}"

            send_result = send_password_reset_email(
                to_email=usuario.correo,
                reset_url=reset_url,
                usuario_nombre=usuario.nombre or '',
                hours_valid=1,
            )
            if not send_result.get('success'):
                return Response(
                    {
                        'error': 'No se pudo enviar el correo. Probá de nuevo en unos minutos.',
                        'detail': send_result.get('error'),
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

        return Response(
            {'message': 'Si el correo existe, recibirás un enlace.'},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='confirm-reset-password')
    def confirm_reset_password(self, request):
        serializer = ConfirmPasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        token_value = serializer.validated_data['token']
        new_password = serializer.validated_data['new_password']

        try:
            reset_token = PasswordResetToken.objects.select_related('usuario').get(token=token_value)
        except PasswordResetToken.DoesNotExist:
            return Response({'error': 'Token inválido o expirado.'}, status=status.HTTP_400_BAD_REQUEST)

        if not reset_token.is_valid():
            return Response(
                {'error': 'El enlace expiró. Solicitá uno nuevo.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        usuario = reset_token.usuario
        if usuario.is_deleted or not usuario.is_active:
            return Response(
                {'error': 'Token inválido o expirado.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        usuario.set_password(new_password)
        usuario.save(update_fields=['password', 'updated_at'])

        reset_token.used = True
        reset_token.save(update_fields=['used'])

        # Invalidar otros tokens pendientes del mismo usuario
        PasswordResetToken.objects.filter(usuario=usuario, used=False).exclude(pk=reset_token.pk).update(used=True)

        return Response({'message': 'Contraseña actualizada exitosamente.'}, status=status.HTTP_200_OK)


    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated])
    def mis_profesiones(self, request):
        """
        Obtiene las profesiones del usuario logueado
        """
        from profesion.serializers import ProfesionSerializer
        
        usuario_profesiones = request.user.usuario_profesiones.all()
        profesiones = [up.profesion for up in usuario_profesiones]
        
        serializer = ProfesionSerializer(profesiones, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated])
    def update_rango_mapa(self, request):
        """
        Actualiza el rango del mapa en kilómetros para el usuario logueado
        """
        serializer = UpdateRangoMapaSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        usuario = request.user
        usuario.rango_mapa_km = serializer.validated_data['rango_mapa_km']
        usuario.save()
        
        return Response({
            'message': 'Rango del mapa actualizado exitosamente',
            'rango_mapa_km': float(usuario.rango_mapa_km)
        })

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated], url_path='rango-mapa')
    def filter_users_mapa(self, request):
            serializer = FilterUsersMapaSerializer(data=request.query_params)
            serializer.is_valid(raise_exception=True)
            try:
                limit = int(request.query_params.get('limit', 50))
            except (TypeError, ValueError):
                limit = 50
            limit = max(1, min(limit, 100))

            north = Decimal(request.query_params['north'])
            south = Decimal(request.query_params['south'])
            east  = Decimal(request.query_params['east'])
            west  = Decimal(request.query_params['west'])

            profesion_id  = request.query_params.get('profesion_id')
            sort_by       = request.query_params.get('sort_by', 'mejor_valorados')
            max_price     = request.query_params.get('max_price')
            is_urgent     = request.query_params.get('is_urgent')
            audiencia = _mapa_audiencia_from_request(request)

            usuarios = resolve_map_users_from_bounds(
                north=north,
                south=south,
                east=east,
                west=west,
                limit=limit,
                sort_by=sort_by,
                profesion_id=profesion_id,
                max_price=max_price,
                is_urgent=is_urgent,
                audiencia=audiencia,
            )
            return Response(serialize_usuarios_mapa(usuarios))
    
    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated], url_path='mi-invitacion')
    def mi_invitacion(self, request):
        usuario = request.user
        if not usuario.is_owner_empresa:
            return Response(
                {'error': 'Solo los usuarios profesionales pueden invitar.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        from suscripciones.services.referidos_service import beneficio_texto
        from django.conf import settings

        frontend_url = getattr(settings, 'FRONTEND_URL', '').rstrip('/')
        codigo = usuario.codigo_invitacion
        return Response({
            'codigo_invitacion': codigo,
            'link_invitacion': f"{frontend_url}/register?ref={codigo}" if frontend_url else None,
            'beneficio_texto': beneficio_texto(usuario),
        })

    @action(detail=False, methods=['get'], url_path='search')
    def search(self, request):
        q = request.query_params.get("q", "").strip()
        if not q:
            return Response({"error": "Parámetro q es requerido"}, status=400)

        user_id = request.user.id if request.user and request.user.is_authenticated else 0
        results = buscar_unificado(
            q,
            exclude_id=user_id,
            profesion_id=request.query_params.get('profesion_id'),
            max_price=request.query_params.get('max_price'),
            is_urgent=request.query_params.get('is_urgent'),
            sort_by=request.query_params.get('sort_by'),
            limit=int(request.query_params.get("limit", 50)),
        )

        try:
            HistorialBusqueda.objects.create(
                query=q.lower(),
                usuario=request.user if request.user and request.user.is_authenticated else None,
                resultados_count=len(results),
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception('No se pudo registrar HistorialBusqueda para q=%r', q)

        return Response(results)

    @action(detail=False, methods=['get'], url_path='recomendados')
    def recomendados(self, request):
        """
        Feed de recomendados (sin búsqueda de texto), con la MISMA forma de fila
        que /search para reusar el shape en el front. Devuelve UNA categoría por vez
        (?tipo=profesional|producto|servicio, default profesional) y la ordena por
        cercanía a lat/lng (si el cliente los envía), priorizando plan.
        """
        try:
            limit = int(request.query_params.get("limit", 10))
        except (TypeError, ValueError):
            limit = 10
        try:
            offset = int(request.query_params.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0

        user_id = request.user.id if request.user and request.user.is_authenticated else 0
        results = recomendados_cercanos(
            tipo=request.query_params.get('tipo') or 'profesional',
            exclude_id=user_id,
            profesion_id=request.query_params.get('profesion_id'),
            limit=limit,
            offset=offset,
            lat=request.query_params.get('lat'),
            lng=request.query_params.get('lng'),
        )
        return Response(results)

    @action(detail=True, methods=['get'], url_path='from-me')
    def from_me(self, request, pk=None):
        """
        Devuelve la distancia en KM entre el usuario logueado
        y otro usuario
        """
        usuario_origen = request.user
        usuario_destino = get_object_or_404(Usuario, pk=pk)

        loc_origen = obtener_localizacion_usuario(usuario_origen)
        loc_destino = obtener_localizacion_usuario(usuario_destino)

        if not loc_origen:
            return Response(
                {'error': 'El usuario logueado no tiene localización'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not loc_destino:
            return Response(
                {'error': 'El usuario destino no tiene localización'},
                status=status.HTTP_400_BAD_REQUEST
            )

        distancia = calcular_distancia_km(
            float(loc_origen.latitud),
            float(loc_origen.longitud),
            float(loc_destino.latitud),
            float(loc_destino.longitud),
        )

        return Response({
            'from_user': usuario_origen.id,
            'to_user': usuario_destino.id,
            'distance_km': distancia,
            'from_location': {
                'city': loc_origen.city,
                'country': loc_origen.country,
            },
            'to_location': {
                'city': loc_destino.city,
                'country': loc_destino.country,
            }
        })
    
    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated], url_path='top-nacionales')
    def top_nacionales(self, request):
        try:
            limit = int(request.query_params.get('limit', 25))
        except (TypeError, ValueError):
            limit = 25
        limit = max(1, min(limit, 100))

        sort_by = request.query_params.get('sort_by', 'mejor_valorados')
        audiencia = _mapa_audiencia_from_request(request)
        usuarios = resolve_map_users_national(
            limit=limit, sort_by=sort_by, audiencia=audiencia
        )
        return Response(serialize_usuarios_mapa(usuarios))

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated], url_path='top-zona')
    def top_zona(self, request):
        """Top usuarios dentro de bounds, con límite"""
        north = Decimal(request.query_params['north'])
        south = Decimal(request.query_params['south'])
        east  = Decimal(request.query_params['east'])
        west  = Decimal(request.query_params['west'])
        try:
            limit = int(request.query_params.get('limit', 50))
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 100))
        sort_by = request.query_params.get('sort_by', 'mejor_valorados')
        audiencia = _mapa_audiencia_from_request(request)

        usuarios = resolve_map_users_from_bounds(
            north=north,
            south=south,
            east=east,
            west=west,
            limit=limit,
            sort_by=sort_by,
            audiencia=audiencia,
        )
        return Response(serialize_usuarios_mapa(usuarios))
    
    @action(detail=False, methods=['post'], permission_classes=[AllowAny], url_path='social-login')
    def social_login(self, request):
        serializer = SocialLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        firebase_token = serializer.validated_data['firebase_token']
        nombre = serializer.validated_data.get('nombre', '')
        foto_url = serializer.validated_data.get('foto_url', '')

        try:
            decoded = firebase_auth.verify_id_token(firebase_token)
        except Exception:
            return Response(
                {'error': 'Token de Firebase inválido'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Email del token es la fuente de verdad (Google / Facebook / Apple, incl. Hide My Email).
        email = (
            (decoded.get('email') or '').strip()
            or (serializer.validated_data.get('email') or '').strip()
        ).lower()
        if not email:
            return Response(
                {
                    'error': (
                        'No se pudo obtener el email del proveedor social. '
                        'Con Apple, autorizá el acceso al correo o desactivá «Ocultar mi correo».'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        usuario = Usuario.objects.filter(correo__iexact=email).first()

        if usuario:
            if usuario.is_deleted or not usuario.is_active:
                return Response(
                    {'error': 'Esta cuenta fue eliminada'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            touch_token_activity(usuario)
            refresh = RefreshToken.for_user(usuario)
            return Response({
                'user': UsuarioSerializer(usuario).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                }
            })
        else:
            return Response(
                {
                    'error': 'Usuario no registrado',
                    'isNewUser': True,
                    'email': email,
                    'nombre': nombre,
                    'foto_url': foto_url,
                    'firebase_uid': decoded.get('uid'),
                    'sign_in_provider': (decoded.get('firebase') or {}).get('sign_in_provider'),
                },
                status=status.HTTP_404_NOT_FOUND
            )


class AdminUsuarioViewSet(viewsets.ModelViewSet):
    queryset = Usuario.objects.all().select_related('rol').prefetch_related('empresas_administradas')
    serializer_class = AdminUsuarioSerializer
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get_queryset(self):
        from fixeo_project.admin_filters import apply_created_at_filters, apply_ordering

        queryset = Usuario.objects.all().select_related('rol').prefetch_related('empresas_administradas')

        is_active = self.request.query_params.get('is_active')
        is_staff = self.request.query_params.get('is_staff')
        is_owner_empresa = self.request.query_params.get('is_owner_empresa')
        is_deleted = self.request.query_params.get('is_deleted')
        rol_id = self.request.query_params.get('rol_id')
        search = self.request.query_params.get('search')

        if is_active is not None:
            queryset = queryset.filter(is_active=is_active.lower() == 'true')
        if is_staff is not None:
            queryset = queryset.filter(is_staff=is_staff.lower() == 'true')
        if is_owner_empresa is not None:
            queryset = queryset.filter(is_owner_empresa=is_owner_empresa.lower() == 'true')
        elif self.action == 'list':
            # Default solo para el listado: mostrar no-owners. En acciones de
            # detalle (retrieve/update/partial_update/destroy) NO se filtra,
            # para que get_object() encuentre al owner de una empresa
            # (ej. PATCH /usuarios/admin/<id>/ para setear correo/contraseña).
            queryset = queryset.filter(is_owner_empresa=False)
        if is_deleted is not None:
            queryset = queryset.filter(is_deleted=is_deleted.lower() == 'true')
        if rol_id:
            queryset = queryset.filter(rol_id=rol_id)
        if search:
            queryset = queryset.filter(
                Q(nombre__icontains=search) |
                Q(apellido__icontains=search) |
                Q(correo__icontains=search) |
                Q(id__iexact=search)
            )

        queryset = apply_created_at_filters(queryset, self.request.query_params)
        queryset = apply_ordering(
            queryset,
            self.request.query_params,
            allowed={
                'created_at', '-created_at', 'nombre', '-nombre',
                'apellido', '-apellido', 'correo', '-correo', 'id', '-id',
            },
            default='-created_at',
        )
        return queryset

    def get_serializer_class(self):
        if self.action in ['update', 'partial_update']:
            return AdminUsuarioUpdateSerializer
        return AdminUsuarioSerializer

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        usuario = serializer.save()
        return Response({
            'ok': True,
            'message': 'Operación exitosa',
            'data': AdminUsuarioSerializer(usuario).data,
        })

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        usuario = self.get_object()
        usuario.is_deleted = True
        usuario.is_active = False
        from django.utils import timezone
        usuario.deleted_at = timezone.now()
        usuario.save(update_fields=['is_deleted', 'is_active', 'deleted_at'])
        return Response({'message': 'Usuario eliminado correctamente'}, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Admin: historial de búsquedas
# ---------------------------------------------------------------------------

class AdminBusquedaListView(generics.ListAPIView):
    """
    GET /api/usuarios/admin/busquedas/
    Términos buscados, agregados por texto, ordenados alfabéticamente por
    defecto (?sort_by=ocurrencias para ordenar por más buscado). ?q= filtra
    por substring.
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = BusquedaAgregadaSerializer

    def get_queryset(self):
        from django.db.models import Count, Max

        queryset = HistorialBusqueda.objects.all()
        q = self.request.query_params.get('q')
        if q:
            queryset = queryset.filter(query__icontains=q.strip().lower())

        queryset = queryset.values('query').annotate(
            ocurrencias=Count('id'),
            usuarios_unicos=Count('usuario', distinct=True),
            ultima_busqueda=Max('created_at'),
        )

        sort_by = self.request.query_params.get('sort_by')
        order = self.request.query_params.get('order', 'desc')
        if sort_by == 'ocurrencias':
            campo = 'ocurrencias' if order == 'asc' else '-ocurrencias'
            queryset = queryset.order_by(campo, 'query')
        else:
            queryset = queryset.order_by('query')

        return queryset


class AdminBusquedaDetalleView(generics.ListAPIView):
    """
    GET /api/usuarios/admin/busquedas/detalle/?q=<term>
    Cada búsqueda individual hecha con ese término exacto (quién y cuándo).
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = HistorialBusquedaDetalleSerializer

    def get_queryset(self):
        q = (self.request.query_params.get('q') or '').strip().lower()
        if not q:
            return HistorialBusqueda.objects.none()
        return (
            HistorialBusqueda.objects
            .filter(query=q)
            .select_related('usuario')
            .order_by('-created_at')
        )