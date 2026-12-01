import uuid

from django.db import models
from disponibilidad.models import Disponibilidad
from localizacion.models import Localizacion
from usuario.models import Usuario
from servicios.models import Servicio
from fixeo_project.models import BaseModel
from profesion.models import Profesion
from enums.enums import CURRENCY_CHOICES

class Trabajo(BaseModel):
    STATUS_CHOICES = [
        ('pendiente', 'Pendiente'),
        ('pendiente_urgente', 'Pendiente Urgente'),
        ('aceptado', 'Aceptado'),
        ('finalizado', 'Finalizado'),
        ('cancelado', 'Cancelado'), 
    ]

    PAYMENT_METHOD_CHOICES = [
        ('efectivo', 'Efectivo'),
        ('tarjeta', 'Tarjeta'),
        ('transferencia', 'Transferencia'),
        ('app', 'Pago en app'),
        ('mercadopago', 'MercadoPago'),
    ]

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pendiente')
    esUrgente = models.BooleanField(default=False)
    fecha_inicio = models.DateTimeField(null=True, blank=True)
    fecha_fin = models.DateTimeField(null=True, blank=True)
    descripcion = models.TextField()
    precio_final = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Precio personalizado: rango congelado al momento de solicitar (la suma de
    # los mínimos y de los máximos de los servicios pedidos, para que editar el
    # servicio después no lo altere) y el precio que estima el profesional.
    # Mientras `requiere_estimacion_precio` sea True el trabajo sigue pendiente
    # de que el profesional defina el precio dentro del rango.
    precio_min = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_max = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_estimado = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    requiere_estimacion_precio = models.BooleanField(
        default=False,
        help_text='Si es True, el profesional debe estimar el precio dentro del rango al aceptar.',
    )
    comentario_cliente = models.TextField(blank=True, null=True)
    # Teléfono del cliente cuando la reserva es de un invitado por WhatsApp (sin cuenta propia),
    # para poder enviarle recordatorios.
    phoneNumberInvitedUser = models.CharField(max_length=32, blank=True, default='')
    cancelado_cliente = models.BooleanField(default=False)
    # Recordatorios de WhatsApp al cliente (12 h y 1 h antes). Guardan cuándo se
    # envió cada tramo para no reenviar (idempotencia del daemon de recordatorios).
    recordatorio_12h_enviado_at = models.DateTimeField(null=True, blank=True)
    recordatorio_1h_enviado_at = models.DateTimeField(null=True, blank=True)
    # Token opaco para que el profesional confirme/rechace el trabajo desde una
    # web (link del template de WhatsApp), sin necesidad de estar autenticado.
    token_confirmacion = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    usuario = models.ForeignKey(Usuario, on_delete=models.CASCADE, related_name='trabajos_solicitados')
    profesional = models.ForeignKey(Usuario, on_delete=models.SET_NULL, null=True, blank=True, related_name='trabajos_asignados')
    disponibilidad = models.ForeignKey(Disponibilidad, on_delete=models.SET_NULL, null=True, blank=True, related_name='trabajos')
    localizacion = models.ForeignKey(Localizacion, on_delete=models.SET_NULL, null=True, blank=True, related_name='trabajos')
    es_domicilio_profesional = models.BooleanField(default=False)
    profesion_urgente = models.ForeignKey(Profesion, on_delete=models.SET_NULL, null=True, blank=True, related_name='trabajos_urgentes')
    radio_busqueda_km = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text='Radio de búsqueda para trabajos urgentes')
    metodo_pago = models.CharField(
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        null=True,
        blank=True
    )
    currency = models.CharField(
        max_length=3,
        choices=CURRENCY_CHOICES,
        null=True,
        blank=True,
    )
    class Meta:
        db_table = 'trabajo'
        verbose_name = 'Trabajo'
        verbose_name_plural = 'Trabajos'
        indexes = [
            models.Index(
                fields=['profesional', 'metodo_pago', 'created_at'],
                name='idx_trabajo_prof_efectivo',
            ),
        ]

    def __str__(self):
        return f"{self.status}"


class CalificacionDireccion(models.TextChoices):
    CLIENTE_A_PROFESIONAL = 'cliente_a_profesional', 'Cliente a profesional'
    PROFESIONAL_A_CLIENTE = 'profesional_a_cliente', 'Profesional a cliente'


class Calificacion(BaseModel):
    rating = models.IntegerField(choices=[(i, i) for i in range(1, 6)])
    comentario = models.TextField(blank=True, null=True)
    direccion = models.CharField(
        max_length=32,
        choices=CalificacionDireccion.choices,
        default=CalificacionDireccion.CLIENTE_A_PROFESIONAL,
    )
    user_cal_recibe = models.ForeignKey(Usuario, on_delete=models.CASCADE, related_name='calificaciones_recibidas')
    user_cal_sender = models.ForeignKey(Usuario, on_delete=models.CASCADE, related_name='calificaciones_enviadas')
    trabajo = models.ForeignKey(Trabajo, on_delete=models.CASCADE, related_name='calificaciones', null=True, blank=True)
    orden = models.ForeignKey(
        'carritos.Orden',
        on_delete=models.CASCADE,
        related_name='calificaciones',
        null=True,
        blank=True,
    )

    class Meta:
        db_table = 'calificacion'
        verbose_name = 'Calificación'
        verbose_name_plural = 'Calificaciones'

    def __str__(self):
        return f"Calificación {self.rating} - {self.trabajo}"


class TrabajoServicio(BaseModel):
    trabajo = models.ForeignKey(Trabajo, on_delete=models.CASCADE, related_name='trabajo_servicios')
    servicio = models.ForeignKey(Servicio, on_delete=models.CASCADE)
    precio = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    class Meta:
        db_table = 'trabajo_servicio'
        verbose_name = 'Trabajo Servicio'
        verbose_name_plural = 'Trabajo Servicios'

    def __str__(self):
        return f"{self.servicio.nombre}"


class OfertaTrabajo(BaseModel):
    STATUS_CHOICES = [
        ('pendiente', 'Pendiente'),
        ('aceptada', 'Aceptada'),
        ('rechazada', 'Rechazada'),
    ]
    
    trabajo = models.ForeignKey(Trabajo, on_delete=models.CASCADE, related_name='ofertas')
    profesional = models.ForeignKey(Usuario, on_delete=models.CASCADE, related_name='ofertas_realizadas')
    precio_ofertado = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, null=True, blank=True)
    tiempo_estimado = models.IntegerField(help_text='Tiempo estimado en minutos')
    fecha_inicio = models.DateTimeField(null=True, blank=True)
    mensaje = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pendiente')
    motivo_rechazo = models.TextField(blank=True, null=True)
    
    class Meta:
        db_table = 'oferta_trabajo'
        verbose_name = 'Oferta de Trabajo'
        verbose_name_plural = 'Ofertas de Trabajo'
        unique_together = ['trabajo', 'profesional']
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Oferta de {self.profesional} para {self.trabajo.id} - ${self.precio_ofertado}"


class AlertaProductoUrgente(BaseModel):
    """Consulta masiva de disponibilidad de un producto (no es compra ni reserva)."""

    STATUS_CHOICES = [
        ('abierta', 'Abierta'),
        ('en_respuesta', 'En respuesta'),
        ('resuelta', 'Resuelta'),
        ('cancelada', 'Cancelada'),
        ('expirada', 'Expirada'),
        ('sin_entrega', 'Sin entrega'),
    ]

    usuario = models.ForeignKey(
        Usuario, on_delete=models.CASCADE, related_name='alertas_producto_urgentes'
    )
    producto = models.CharField(max_length=200)
    cantidad = models.PositiveIntegerField(default=1)
    marca_modelo = models.CharField(max_length=200, blank=True, default='')
    detalles = models.TextField(blank=True, default='')
    localizacion = models.ForeignKey(
        Localizacion,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='alertas_producto_urgentes',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='abierta')
    expires_at = models.DateTimeField()
    comercios_notificados = models.PositiveIntegerField(default=0)
    rubro = models.ForeignKey(
        'rubro.Rubro',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='alertas',
        help_text='Null solo en alertas viejas, anteriores a los rubros.',
    )
    ampliada_a_generalistas = models.BooleanField(
        default=False,
        help_text='Se avisó también a comercios de rubros generalistas (almacén, bazar).',
    )
    respuesta_aceptada = models.ForeignKey(
        'RespuestaAlertaProducto',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        help_text='Propuesta con la que el usuario resolvió la alerta.',
    )

    class Meta:
        db_table = 'alerta_producto_urgente'
        verbose_name = 'Alerta producto urgente'
        verbose_name_plural = 'Alertas producto urgentes'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'expires_at'], name='idx_alerta_prod_status_exp'),
            models.Index(fields=['usuario', 'status'], name='idx_alerta_prod_user_status'),
            models.Index(fields=['rubro', 'status', 'expires_at'], name='idx_alerta_prod_rubro_st_exp'),
        ]

    def __str__(self):
        return f"{self.producto} ({self.status})"


class AlertaProductoFoto(BaseModel):
    alerta = models.ForeignKey(
        AlertaProductoUrgente, on_delete=models.CASCADE, related_name='fotos'
    )
    url = models.URLField(max_length=500)
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = 'alerta_producto_foto'
        verbose_name = 'Foto alerta producto'
        verbose_name_plural = 'Fotos alerta producto'
        ordering = ['orden', 'id']


class RespuestaAlertaProducto(BaseModel):
    DISPONIBILIDAD_CHOICES = [
        ('disponible', 'Sí, tenemos el producto'),
        ('no_disponible', 'No tenemos el producto'),
    ]

    alerta = models.ForeignKey(
        AlertaProductoUrgente, on_delete=models.CASCADE, related_name='respuestas'
    )
    profesional = models.ForeignKey(
        Usuario, on_delete=models.CASCADE, related_name='respuestas_alerta_producto'
    )
    empresa = models.ForeignKey(
        'empresas.Empresa',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='respuestas_alerta_producto',
    )
    disponibilidad = models.CharField(max_length=20, choices=DISPONIBILIDAD_CHOICES)
    mensaje = models.TextField(
        blank=True,
        default='',
        help_text='Alternativa, condiciones u observación del comercio.',
    )

    class Meta:
        db_table = 'respuesta_alerta_producto'
        verbose_name = 'Respuesta alerta producto'
        verbose_name_plural = 'Respuestas alerta producto'
        unique_together = ['alerta', 'profesional']
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.profesional_id} → {self.alerta_id}: {self.disponibilidad}"