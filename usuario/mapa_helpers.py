"""
Consultas optimizadas para pins del mapa (top-zona, rango-mapa, top-nacionales).
Evita listar miles de filas en bbox grande y N+1 en serialización.

Orden por defecto de pins: mejor plan activo (precio del plan),
luego criterio del filtro (rating, distancia o precio).
"""
from __future__ import annotations

import datetime
import math
from decimal import Decimal

from django.db.models import Case, CharField, Count, DecimalField, F, IntegerField, Min, OuterRef, Prefetch, Q, Subquery, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from empresas.models import Empresa, Horarios
from usuario.models import Usuario
from usuario.serializers import UsuarioInMapaSerializer
from usuario_localizacion.models import UsuarioLocalizacion
from usuario_profesion.models import UsuarioProfesion

MAP_BOUNDS_MAX_SCAN_DEFAULT = 400
MAP_BOUNDS_MAX_SCAN_WIDE = 220
MAP_NATIONAL_MAX_SCAN = 1200
MAP_NATIONAL_BATCH_SIZE = 150

# Un promedio bajo sólo se tiene en cuenta con historial suficiente: con 1 o 2
# reseñas el número todavía no es representativo, y un profesional recién
# registrado (0 reseñas) no tiene que quedar castigado por su promedio en 0.
CALIFICACIONES_MINIMAS_PARA_JUZGAR = 3
RATING_MINIMO_ACEPTABLE = 2.5


def es_mal_calificado(rating, cant_calif) -> bool:
    """True si el promedio manda al profesional al final de su grupo de plan."""
    try:
        cantidad = int(cant_calif or 0)
        promedio = float(rating or 0)
    except (TypeError, ValueError):
        return False
    return cantidad >= CALIFICACIONES_MINIMAS_PARA_JUZGAR and promedio < RATING_MINIMO_ACEPTABLE


def flag_mal_calificado(rating, cant_calif) -> int:
    """Mismo criterio que `es_mal_calificado`, como 0/1 para usar en un sort key."""
    return 1 if es_mal_calificado(rating, cant_calif) else 0


PLAN_SIN_SUBSCRIPCION_NOMBRE = 'Básica'


def _active_plan_field_subquery(plan_field: str):
    """Subquery genérica: valor de `plan.<plan_field>` de la suscripción activa más alta."""
    from suscripciones.models import Subscripcion

    now = timezone.now()
    return Subscripcion.objects.filter(
        user_id=OuterRef('pk'),
        cancelada=False,
        expiracion__gt=now,
    ).order_by(
        '-plan_id__precio',
        '-plan_id__cantidad_jobs',
        '-created_at',
    ).values(f'plan_id__{plan_field}')[:1]


def _plan_sin_subscripcion_field_subquery(plan_field: str):
    """Fallback: valor de `plan.<plan_field>` del plan Básica, para usuarios sin
    suscripción activa (se muestran como si tuvieran el plan Básica)."""
    from suscripciones.models import Plan

    return Plan.objects.filter(
        nombre=PLAN_SIN_SUBSCRIPCION_NOMBRE, activo=True,
    ).values(plan_field)[:1]


def _plan_field_with_fallback(plan_field: str, output_field):
    return Coalesce(
        Subquery(_active_plan_field_subquery(plan_field), output_field=output_field),
        Subquery(_plan_sin_subscripcion_field_subquery(plan_field), output_field=output_field),
        output_field=output_field,
    )


def annotate_map_plan_rank(qs):
    """Plan activo más alto por usuario (para ordenar antes de visibilidad/serializar),
    más los campos de marca (imágenes/color/slogan) de ese plan. Si el usuario no
    tiene suscripción activa, se le asignan los campos del plan Básica (se muestra
    igual que un usuario Básica en vez de con el pin/badge genérico)."""
    return qs.annotate(
        active_plan_precio=_plan_field_with_fallback(
            'precio', DecimalField(max_digits=10, decimal_places=2),
        ),
        active_plan_jobs=_plan_field_with_fallback(
            'cantidad_jobs', IntegerField(),
        ),
        # id del plan efectivo: lo usa el serializer para resolver el pin de temporada.
        active_plan_id=_plan_field_with_fallback(
            'id', IntegerField(),
        ),
        active_plan_badge_mapa=_plan_field_with_fallback(
            'badge_mapa_url', CharField(max_length=500),
        ),
        active_plan_user_badge=_plan_field_with_fallback(
            'user_badge_url', CharField(max_length=500),
        ),
        active_plan_color=_plan_field_with_fallback(
            'color', CharField(max_length=7),
        ),
        active_plan_slogan=_plan_field_with_fallback(
            'slogan', CharField(max_length=40),
        ),
        active_plan_nombre=_plan_field_with_fallback(
            'nombre', CharField(max_length=200),
        ),
    )


def plan_rank_precio_from_sub(sub) -> float:
    if not sub:
        return 0.0
    return float(sub.plan_id.precio)


def plan_rank_precio_from_usuario(usuario) -> float:
    precio = getattr(usuario, 'active_plan_precio', None)
    return float(precio) if precio is not None else 0.0


def plan_rank_tuple_from_sub(sub) -> tuple[float, int]:
    """(precio, cantidad_jobs) de la suscripción activa, o (0.0, 0) sin suscripción
    (el llamador debe caer a plan_rank_tuple_from_usuario para el fallback a Básica)."""
    if not sub:
        return (0.0, 0)
    return (float(sub.plan_id.precio), int(sub.plan_id.cantidad_jobs))


def plan_rank_tuple_from_usuario(usuario) -> tuple[float, int]:
    """Mismo criterio que plan_rank_tuple_from_sub, leyendo las anotaciones de
    annotate_map_plan_rank (ya incluyen el fallback a Básica)."""
    precio = getattr(usuario, 'active_plan_precio', None)
    jobs = getattr(usuario, 'active_plan_jobs', None)
    if precio is not None:
        return (float(precio), int(jobs or 0))
    return (0.0, 0)


def sort_map_result_rows(results: list[dict], sort_by: str, subs_map: dict) -> None:
    """
    Orden de pins: (1) mejor plan, (2) sort_by del cliente.

    Por defecto y en `mejor_valorados` manda la calificación dentro del grupo de
    plan, y un profesional mal calificado (3+ reseñas y promedio < 2.5) queda
    último dentro de su propio plan. Con `mas_cercanos` o `mejor_precio` manda lo
    que pidió el cliente y la calificación no interviene.
    """

    def sort_key(row: dict) -> tuple:
        usuario = row['usuario']
        sub = subs_map.get(usuario.id)
        plan_p, plan_j = plan_rank_tuple_from_sub(sub)
        if plan_p == 0.0:
            plan_p, plan_j = plan_rank_tuple_from_usuario(usuario)

        if sort_by == 'mas_cercanos':
            return (-plan_p, -plan_j, row.get('distance_km', 0.0))
        if sort_by == 'mejor_precio':
            mp = row.get('min_price')
            return (-plan_p, -plan_j, mp is None, mp if mp is not None else 0)
        # mejor_valorados (default)
        return (
            -plan_p,
            -plan_j,
            flag_mal_calificado(usuario.rating, usuario.cant_calif),
            -row.get('avg_rating', 0.0),
        )

    results.sort(key=sort_key)


def batch_visibility_data(user_ids: list) -> dict:
    from suscripciones.models import Subscripcion

    if not user_ids:
        return {}

    now = timezone.now()
    subs_map = {}
    for sub in (
        Subscripcion.objects
        .filter(user_id__in=user_ids, cancelada=False, expiracion__gt=now)
        .select_related('plan_id')
        .order_by('-plan_id__precio', '-created_at')
    ):
        uid = sub.user_id_id
        if uid not in subs_map:
            subs_map[uid] = sub

    return subs_map


def es_elegible_en_busqueda(usuario) -> bool:
    """
    Aparece en búsqueda general y trabajos urgentes aunque no comparta ubicación en el mapa.
    Misma lógica de medios de pago que el mapa, sin filtrar por compartir_ubicacion_mapa.
    """
    emps = getattr(usuario, '_prefetched_objects_cache', {}).get('empresas_administradas')
    empresa = emps[0] if emps else usuario.empresas_administradas.first()
    if not empresa:
        return False

    if empresa.acepta_tarjeta and empresa.is_mercadopago_vinculado:
        return True

    return bool(empresa.acepta_efectivo)


def _tiene_profesion_aprobada(usuario) -> bool:
    """Un profesional necesita al menos una profesión aprobada para listarse en
    el mapa: si todas las suyas están pendientes o fueron rechazadas por el
    admin, no aparece (evita listar rubros no revisados/inválidos)."""
    from profesion.models import Profesion

    ups = getattr(usuario, '_prefetched_objects_cache', {}).get('usuario_profesiones')
    if ups is None:
        ups = usuario.usuario_profesiones.select_related('profesion').all()
    return any(up.profesion.estado == Profesion.ESTADO_APROBADA for up in ups)


def es_visible_en_mapa(usuario, subs_map: dict = None, *, permitir_usuarios_comunes: bool = False) -> bool:
    # Usuarios normales (clientes): solo para admin/heatmap con audiencia usuarios|todos.
    if not usuario.is_owner_empresa:
        return bool(permitir_usuarios_comunes and usuario.is_active and not usuario.is_staff)

    # Visible en el mapa si administra una empresa que comparte su ubicación.
    # (El requisito de MP vinculado / suscripción activa quedó deprecado; la
    # suscripción solo se usa para PRIORIZAR el orden, no para ocultar.)
    emps = getattr(usuario, '_prefetched_objects_cache', {}).get('empresas_administradas')
    empresa = emps[0] if emps else usuario.empresas_administradas.first()
    if not empresa:
        return False
    if not empresa.compartir_ubicacion_mapa:
        return False
    if not getattr(empresa, 'activa', True):
        return False
    return _tiene_profesion_aprobada(usuario)


def _prefetch_empresas():
    return Prefetch(
        'empresas_administradas',
        # `localizacion` se usa como respaldo de coordenadas para el pin.
        queryset=Empresa.objects.select_related('localizacion'),
    )


def _prefetch_localizaciones_primarias():
    return Prefetch(
        'localizaciones',
        queryset=UsuarioLocalizacion.objects.filter(
            localizacion__isPrimary=True,
        ).select_related('localizacion'),
        to_attr='localizaciones_primarias',
    )


MAP_USUARIO_PREFETCH = (
    Prefetch(
        'usuario_profesiones',
        queryset=UsuarioProfesion.objects.select_related('profesion'),
    ),
    _prefetch_localizaciones_primarias(),
    _prefetch_empresas(),
)


def max_scan_for_bounds(north, south, east, west, has_filters: bool) -> int:
    lat_span = abs(float(north) - float(south))
    lng_span = abs(float(east) - float(west))
    if lat_span > 6 or lng_span > 6:
        return MAP_BOUNDS_MAX_SCAN_WIDE if has_filters else 280
    if lat_span > 2 or lng_span > 2:
        return 320 if has_filters else MAP_BOUNDS_MAX_SCAN_DEFAULT
    return MAP_BOUNDS_MAX_SCAN_DEFAULT


def usuarios_mapa_queryset(user_ids: list[int]):
    if not user_ids:
        return Usuario.objects.none()
    return annotate_map_plan_rank(
        Usuario.objects.filter(id__in=user_ids).annotate(
            avg_rating=F('rating'),
            min_precio_servicio=Min('servicios__precio'),
        )
    ).prefetch_related(*MAP_USUARIO_PREFETCH)


def build_horarios_por_empresa(empresa_ids: list[int]) -> dict[int, list[dict]]:
    if not empresa_ids:
        return {}

    now = timezone.localtime()
    dia_semana = str(now.weekday() + 1)
    hoy = now.date()
    tz = now.tzinfo

    rows = Horarios.objects.filter(
        empresa_id__in=empresa_ids,
        dia_semana=dia_semana,
        enabled=True,
    ).values('empresa_id', 'hora_inicio', 'hora_fin')

    out: dict[int, list[dict]] = {}
    for h in rows:
        eid = h['empresa_id']
        out.setdefault(eid, []).append({
            'hora_inicio': datetime.datetime.combine(
                hoy, h['hora_inicio'],
            ).replace(tzinfo=tz).isoformat(),
            'hora_fin': datetime.datetime.combine(
                hoy, h['hora_fin'],
            ).replace(tzinfo=tz).isoformat(),
        })
    return out


def serialize_usuarios_mapa(usuarios: list[Usuario]) -> list[dict]:
    if not usuarios:
        return []

    empresa_ids = []
    for u in usuarios:
        emps = getattr(u, '_prefetched_objects_cache', {}).get('empresas_administradas')
        if emps:
            empresa_ids.append(emps[0].id)

    context = {
        'horarios_por_empresa': build_horarios_por_empresa(empresa_ids),
    }
    return UsuarioInMapaSerializer(usuarios, many=True, context=context).data


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlng / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(a))


def bounds_usuarios_loc_qs(
    north,
    south,
    east,
    west,
    *,
    profesion_id=None,
    max_price=None,
    is_urgent=None,
):
    qs = (
        UsuarioLocalizacion.objects.filter(
            es_principal=True,
            localizacion__isPrimary=True,
            localizacion__latitud__lte=north,
            localizacion__latitud__gte=south,
            localizacion__longitud__lte=east,
            localizacion__longitud__gte=west,
            usuario__is_owner_empresa=True,
            usuario__is_active=True,
            usuario__empresas_administradas__compartir_ubicacion_mapa=True,
            usuario__empresas_administradas__activa=True,
        )
        .select_related('usuario', 'localizacion')
    )

    if profesion_id:
        qs = qs.filter(usuario__usuario_profesiones__profesion_id=profesion_id)

    if max_price:
        qs = qs.annotate(
            min_price=Min('usuario__servicios__precio'),
        ).filter(min_price__lte=Decimal(max_price))

    if is_urgent == 'true':
        qs = qs.filter(usuario__trabajos_asignados__esUrgente=True)

    return qs.distinct().order_by('usuario_id')


def bounds_usuarios_comunes_loc_qs(north, south, east, west):
    """Clientes (no empresa) con ubicación principal en el bbox — solo admin/heatmap."""
    return (
        UsuarioLocalizacion.objects.filter(
            es_principal=True,
            localizacion__isPrimary=True,
            localizacion__latitud__lte=north,
            localizacion__latitud__gte=south,
            localizacion__longitud__lte=east,
            localizacion__longitud__gte=west,
            usuario__is_owner_empresa=False,
            usuario__is_active=True,
            usuario__is_staff=False,
            usuario__is_superuser=False,
        )
        .select_related('usuario', 'localizacion')
        .distinct()
        .order_by('usuario_id')
    )


def _empresa_geo_q(north, south, east, west):
    return Q(
        latitud__lte=north,
        latitud__gte=south,
        longitud__lte=east,
        longitud__gte=west,
    )


def _empresas_en_bounds_qs(
    north,
    south,
    east,
    west,
    *,
    profesion_id=None,
    max_price=None,
    is_urgent=None,
):
    """Profesionales cuya empresa cae en el bbox (usa coords de empresa, no solo UL principal)."""
    qs = (
        Empresa.objects.filter(
            is_deleted=False,
            activa=True,
            admin_id__is_owner_empresa=True,
            admin_id__is_active=True,
            compartir_ubicacion_mapa=True,
        )
        .filter(_empresa_geo_q(north, south, east, west))
        .select_related('admin_id', 'localizacion')
    )

    if profesion_id:
        qs = qs.filter(admin_id__usuario_profesiones__profesion_id=profesion_id)

    if max_price:
        qs = qs.annotate(
            min_price=Min('admin_id__servicios__precio'),
        ).filter(min_price__lte=Decimal(max_price))

    if is_urgent == 'true':
        qs = qs.filter(admin_id__trabajos_asignados__esUrgente=True)

    return qs.distinct()


def _coords_para_pin(empresa: Empresa) -> tuple[float, float] | None:
    if empresa.localizacion_id and empresa.localizacion:
        return (
            float(empresa.localizacion.latitud),
            float(empresa.localizacion.longitud),
        )
    if empresa.latitud is not None and empresa.longitud is not None:
        return (float(empresa.latitud), float(empresa.longitud))
    return None


def collect_bounds_map_candidates(
    north,
    south,
    east,
    west,
    *,
    max_scan: int,
    profesion_id=None,
    max_price=None,
    is_urgent=None,
    audiencia: str = 'empresas',
) -> list[dict]:
    """
    Candidatos en bbox: usuario_localizacion principal y, si falta, empresa del admin en zona.
    Evita que un negocio con coords correctas en `empresa` no aparezca por flags UL/localizacion desalineados.

    audiencia:
      - empresas (default): solo profesionales/empresas
      - usuarios: solo clientes (is_owner_empresa=False)
      - todos: empresas + clientes (admin heatmap)
    """
    audiencia = (audiencia or 'empresas').strip().lower()
    if audiencia not in ('empresas', 'usuarios', 'todos'):
        audiencia = 'empresas'

    por_usuario: dict[int, dict] = {}

    if audiencia in ('usuarios', 'todos'):
        for ul in bounds_usuarios_comunes_loc_qs(north, south, east, west)[:max_scan]:
            por_usuario[ul.usuario_id] = {
                'usuario_id': ul.usuario_id,
                'lat': float(ul.localizacion.latitud),
                'lng': float(ul.localizacion.longitud),
                'min_price': None,
            }
            if audiencia == 'usuarios' and len(por_usuario) >= max_scan:
                return list(por_usuario.values())[:max_scan]

    if audiencia == 'usuarios':
        return list(por_usuario.values())[:max_scan]

    restante_scan = max_scan if audiencia == 'empresas' else max(0, max_scan - len(por_usuario))
    if restante_scan <= 0:
        return list(por_usuario.values())[:max_scan]

    for ul in bounds_usuarios_loc_qs(
        north, south, east, west,
        profesion_id=profesion_id,
        max_price=max_price,
        is_urgent=is_urgent,
    )[:restante_scan]:
        if ul.usuario_id in por_usuario:
            continue
        por_usuario[ul.usuario_id] = {
            'usuario_id': ul.usuario_id,
            'lat': float(ul.localizacion.latitud),
            'lng': float(ul.localizacion.longitud),
            'min_price': getattr(ul, 'min_price', None),
        }

    if len(por_usuario) >= max_scan:
        return list(por_usuario.values())[:max_scan]

    restante = max_scan - len(por_usuario)
    for empresa in _empresas_en_bounds_qs(
        north, south, east, west,
        profesion_id=profesion_id,
        max_price=max_price,
        is_urgent=is_urgent,
    )[:restante]:
        uid = empresa.admin_id_id
        if uid in por_usuario:
            continue
        coords = _coords_para_pin(empresa)
        if not coords:
            continue
        por_usuario[uid] = {
            'usuario_id': uid,
            'lat': coords[0],
            'lng': coords[1],
            'min_price': getattr(empresa, 'min_price', None),
        }

    return list(por_usuario.values())[:max_scan]


def _national_scan_order(sort_by: str):
    """Orden SQL al escanear candidatos: plan primero, luego criterio del filtro."""
    plan_first = (
        F('active_plan_precio').desc(nulls_last=True),
    )
    if sort_by == 'mejor_precio':
        return (*plan_first, F('min_precio_servicio').asc(nulls_last=True), 'id')
    if sort_by == 'mas_cercanos':
        return (*plan_first, F('avg_rating').desc(nulls_last=True), 'id')
    # Mismo criterio que `sort_map_result_rows`: los mal calificados al final de
    # su grupo de plan, para no llenar el cupo del escaneo con ellos.
    return (
        *plan_first,
        Case(
            When(
                cant_calif__gte=CALIFICACIONES_MINIMAS_PARA_JUZGAR,
                rating__lt=RATING_MINIMO_ACEPTABLE,
                then=1,
            ),
            default=0,
            output_field=IntegerField(),
        ).asc(),
        F('avg_rating').desc(nulls_last=True),
        'id',
    )


def resolve_map_users_from_bounds(
    *,
    north,
    south,
    east,
    west,
    limit: int,
    sort_by: str,
    profesion_id=None,
    max_price=None,
    is_urgent=None,
    audiencia: str = 'empresas',
) -> list[Usuario]:
    has_filters = bool(profesion_id or max_price or is_urgent == 'true')
    max_scan = max_scan_for_bounds(north, south, east, west, has_filters)
    audiencia = (audiencia or 'empresas').strip().lower()
    if audiencia not in ('empresas', 'usuarios', 'todos'):
        audiencia = 'empresas'
    permitir_usuarios = audiencia in ('usuarios', 'todos')

    candidatos = collect_bounds_map_candidates(
        north, south, east, west,
        max_scan=max_scan,
        profesion_id=profesion_id,
        max_price=max_price,
        is_urgent=is_urgent,
        audiencia=audiencia,
    )
    if not candidatos:
        return []

    user_ids = list({c['usuario_id'] for c in candidatos})
    usuarios_by_id = {u.id: u for u in usuarios_mapa_queryset(user_ids)}
    subs_map = batch_visibility_data(user_ids)

    center_lat = float((north + south) / 2)
    center_lng = float((east + west) / 2)

    results = []
    for cand in candidatos:
        usuario = usuarios_by_id.get(cand['usuario_id'])
        if not usuario or not es_visible_en_mapa(
            usuario, subs_map, permitir_usuarios_comunes=permitir_usuarios
        ):
            continue

        avg_rating = float(usuario.avg_rating or 0)
        min_price = cand.get('min_price')
        if min_price is None and usuario.min_precio_servicio is not None:
            min_price = float(usuario.min_precio_servicio)

        results.append({
            'usuario': usuario,
            'distance_km': _distance_km(center_lat, center_lng, cand['lat'], cand['lng']),
            'avg_rating': avg_rating,
            'min_price': float(min_price) if min_price is not None else None,
        })

    sort_map_result_rows(results, sort_by, subs_map)
    return [r['usuario'] for r in results[:limit]]


def resolve_map_users_national(*, limit: int, sort_by: str, audiencia: str = 'empresas') -> list[Usuario]:
    audiencia = (audiencia or 'empresas').strip().lower()
    if audiencia not in ('empresas', 'usuarios', 'todos'):
        audiencia = 'empresas'
    permitir_usuarios = audiencia in ('usuarios', 'todos')

    if audiencia == 'usuarios':
        owner_filter = Q(is_owner_empresa=False, is_staff=False, is_superuser=False)
    elif audiencia == 'todos':
        owner_filter = Q(is_owner_empresa=True) | Q(
            is_owner_empresa=False, is_staff=False, is_superuser=False
        )
    else:
        owner_filter = Q(is_owner_empresa=True)

    base_qs = annotate_map_plan_rank(
        Usuario.objects.filter(owner_filter, is_active=True).annotate(
            avg_rating=F('rating'),
        )
    )

    # Clientes solo si tienen ubicación principal (si no, no hay pin).
    if audiencia in ('usuarios', 'todos'):
        base_qs = base_qs.filter(
            Q(is_owner_empresa=True)
            | Q(
                localizaciones__es_principal=True,
                localizaciones__localizacion__isPrimary=True,
            )
        ).distinct()

    if sort_by == 'mejor_precio':
        base_qs = base_qs.annotate(min_precio_servicio=Min('servicios__precio'))

    queryset = base_qs.order_by(*_national_scan_order(sort_by))

    candidates: list[dict] = []
    offset = 0
    scanned = 0
    batch_size = min(MAP_NATIONAL_BATCH_SIZE, max(limit + 30, limit * 4))
    target_candidates = min(limit * 4, limit + 80)

    while len(candidates) < target_candidates and scanned < MAP_NATIONAL_MAX_SCAN:
        batch_ids = list(
            queryset.values_list('id', flat=True)[offset : offset + batch_size]
        )
        if not batch_ids:
            break
        scanned += len(batch_ids)
        offset += batch_size

        batch = list(usuarios_mapa_queryset(batch_ids))
        subs_map = batch_visibility_data(batch_ids)

        for u in batch:
            if not es_visible_en_mapa(
                u, subs_map, permitir_usuarios_comunes=permitir_usuarios
            ):
                continue
            candidates.append({
                'usuario': u,
                'avg_rating': float(u.avg_rating or 0),
                'min_price': (
                    float(u.min_precio_servicio)
                    if getattr(u, 'min_precio_servicio', None) is not None
                    else None
                ),
                'distance_km': 0.0,
            })

    if not candidates:
        return []

    all_ids = [r['usuario'].id for r in candidates]
    subs_map = batch_visibility_data(all_ids)
    sort_map_result_rows(candidates, sort_by, subs_map)
    return [r['usuario'] for r in candidates[:limit]]
