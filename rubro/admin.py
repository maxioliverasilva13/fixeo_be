from django.contrib import admin

from .models import Rubro


@admin.register(Rubro)
class RubroAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'icono', 'es_generalista', 'orden', 'activo')
    list_editable = ('orden', 'activo')
    list_filter = ('activo', 'es_generalista')
    search_fields = ('nombre', 'descripcion')
    ordering = ('orden', 'nombre')
