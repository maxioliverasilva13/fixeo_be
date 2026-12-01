from django.contrib.postgres.fields import ArrayField
from django.db import models

from fixeo_project.models import BaseModel


class Rubro(BaseModel):
    """Rubro de venta de productos. Los comercios eligen 1 a 10 y cada alerta
    urgente de producto lleva exactamente uno; así la alerta solo llega a los
    comercios del rubro."""

    nombre = models.CharField(max_length=80, unique=True)
    descripcion = models.CharField(max_length=200, blank=True, default='')  # ejemplos
    icono = models.CharField(max_length=40, default='package')  # nombre de ícono lucide
    palabras_clave = ArrayField(models.CharField(max_length=40), default=list, blank=True)
    es_generalista = models.BooleanField(default=False)
    orden = models.PositiveSmallIntegerField(default=0)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = 'rubro'
        ordering = ['orden', 'nombre']
        verbose_name = 'Rubro'
        verbose_name_plural = 'Rubros'

    def __str__(self):
        return self.nombre
