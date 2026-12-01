from django.core.management.base import BaseCommand

from rubro.catalogo import CATALOGO_RUBROS
from rubro.models import Rubro


class Command(BaseCommand):
    help = 'Carga (o actualiza) el catálogo inicial de rubros. Es idempotente.'

    def handle(self, *args, **options):
        creados = 0
        actualizados = 0
        for orden, item in enumerate(CATALOGO_RUBROS, start=1):
            # all_objects: si alguien borró (soft) un rubro del catálogo, se restaura.
            rubro = Rubro.all_objects.filter(nombre=item['nombre']).first()
            defaults = {
                'descripcion': item['descripcion'],
                'icono': item['icono'],
                'palabras_clave': item['palabras_clave'],
                'es_generalista': item['es_generalista'],
            }
            if rubro is None:
                Rubro.objects.create(nombre=item['nombre'], orden=orden, activo=True, **defaults)
                creados += 1
                continue
            # No pisa orden ni activo: son decisiones del admin tras el primer seed.
            for campo, valor in defaults.items():
                setattr(rubro, campo, valor)
            if rubro.is_deleted:
                rubro.is_deleted = False
                rubro.deleted_at = None
            rubro.save()
            actualizados += 1
        self.stdout.write(self.style.SUCCESS(
            f'Rubros: {creados} creados, {actualizados} actualizados.'
        ))
