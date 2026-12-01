import re
import unicodedata

from django.db.models import Q
from rest_framework import serializers

from .models import Rubro

MAX_RUBROS_COMERCIO = 10


def normalizar(texto: str) -> str:
    """Minúsculas y sin tildes, con puntuación convertida en espacios."""
    s = unicodedata.normalize('NFKD', texto or '')
    s = ''.join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()


def validar_rubro_ids(ids) -> list:
    """Entre 1 y 10 rubros existentes y activos. Devuelve los Rubro (sin repetidos)."""
    unicos = list(dict.fromkeys(ids or []))
    if not unicos:
        raise serializers.ValidationError('Elegí al menos un rubro.')
    if len(unicos) > MAX_RUBROS_COMERCIO:
        raise serializers.ValidationError(
            f'Podés elegir hasta {MAX_RUBROS_COMERCIO} rubros.'
        )
    rubros = list(Rubro.objects.filter(id__in=unicos, activo=True))
    if len(rubros) != len(unicos):
        raise serializers.ValidationError('Hay rubros que no existen o no están disponibles.')
    return rubros


def sugerir_rubros(texto: str, limite: int = 3) -> list:
    """Rubros más probables para un texto libre, ordenados por score.

    El catálogo es chico (~20 filas), así que se puntúa en Python: coincidencias
    de palabras clave (frase completa o palabra, tolerando plurales) y del
    nombre del rubro. Sin coincidencias devuelve [].
    """
    normal = normalizar(texto)
    if not normal:
        return []
    tokens = normal.split()
    padded = f' {normal} '

    resultados = []
    for rubro in Rubro.objects.filter(activo=True):
        score = 0.0
        for kw in rubro.palabras_clave or []:
            kw_n = normalizar(kw)
            if not kw_n:
                continue
            if ' ' in kw_n:
                if f' {kw_n} ' in padded:
                    score += 2 * len(kw_n.split())
                continue
            for tok in tokens:
                if tok == kw_n:
                    score += 2
                    break
                if len(kw_n) >= 4 and len(tok) >= 4 and (
                    tok.startswith(kw_n) or kw_n.startswith(tok)
                ):
                    score += 1.5
                    break
        for palabra in normalizar(rubro.nombre).split():
            if len(palabra) >= 4 and palabra in tokens:
                score += 1
        if score > 0:
            resultados.append((score, rubro))

    resultados.sort(key=lambda x: (-x[0], x[1].orden, x[1].nombre))
    return [
        {'id': r.id, 'nombre': r.nombre, 'icono': r.icono, 'score': round(score, 2)}
        for score, r in resultados[:limite]
    ]


def alertas_visibles_para_empresa(empresa, qs):
    """Restringe un queryset de AlertaProductoUrgente a las que `empresa` debe ver
    (sin considerar distancia). Una sola definición para listado, contador y
    respuesta, para que los tres coincidan."""
    rubros_ids = list(empresa.rubros.values_list('id', flat=True))
    if not rubros_ids:
        # Sin rubros: solo ve alertas viejas (sin rubro) hasta que los complete.
        return qs.filter(rubro__isnull=True)

    cond = Q(rubro_id__in=rubros_ids) | Q(rubro__isnull=True)
    if empresa.rubros.filter(es_generalista=True).exists():
        cond |= Q(ampliada_a_generalistas=True)
    return qs.filter(cond)
