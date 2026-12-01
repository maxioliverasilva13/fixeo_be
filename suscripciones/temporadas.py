"""Resolución de pines/insignias de plan según la temporada vigente.

Todos los lugares que devuelven `badge_mapa_url` / `user_badge_url` al cliente deben pasar
por `badge_mapa_efectivo` / `user_badge_efectivo`: si hay una temporada vigente con imagen
para ese plan se usa esa, si no la del plan (comportamiento por defecto).
"""
from __future__ import annotations

from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

CACHE_KEY = 'temporada_badges:{fecha}'
CACHE_TTL_SECONDS = 120


def _hoy():
    return timezone.localdate()


def temporada_vigente(fecha=None):
    """Temporada vigente de mayor prioridad (o None)."""
    from .models import TemporadaBadges

    fecha = fecha or _hoy()
    candidatas = [
        t for t in TemporadaBadges.objects.filter(activa=True, is_deleted=False)
        if t.vigente_en(fecha)
    ]
    if not candidatas:
        return None
    candidatas.sort(key=lambda t: (t.prioridad, t.fecha_inicio), reverse=True)
    return candidatas[0]


def badges_temporada(fecha=None) -> dict[int, dict]:
    """{plan_id: {'badge_mapa_url': str|None, 'user_badge_url': str|None, 'temporada': str}}"""
    fecha = fecha or _hoy()
    key = CACHE_KEY.format(fecha=fecha.isoformat())
    cached = cache.get(key)
    if cached is not None:
        return cached

    data: dict[int, dict] = {}
    temporada = temporada_vigente(fecha)
    if temporada:
        for b in temporada.badges.filter(is_deleted=False):
            data[b.plan_id] = {
                'badge_mapa_url': b.badge_mapa_url or None,
                'user_badge_url': b.user_badge_url or None,
                'temporada': temporada.nombre,
            }
    cache.set(key, data, CACHE_TTL_SECONDS)
    return data


def invalidar_cache():
    hoy = _hoy()
    for delta in (-1, 0, 1):
        cache.delete(CACHE_KEY.format(fecha=(hoy + timedelta(days=delta)).isoformat()))


def badge_mapa_efectivo(plan_id, default):
    if plan_id is None:
        return default
    return badges_temporada().get(int(plan_id), {}).get('badge_mapa_url') or default


def user_badge_efectivo(plan_id, default):
    if plan_id is None:
        return default
    return badges_temporada().get(int(plan_id), {}).get('user_badge_url') or default
