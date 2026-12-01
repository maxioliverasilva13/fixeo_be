import logging
from decimal import Decimal, InvalidOperation

from django.db import transaction
from localizacion.models import Localizacion
from mensajeria.models import Chat
from notificaciones.tasks import notificar_usuario
from whatsapp.tasks import enviar_mensaje_whatsapp_task
from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from datetime import datetime
from disponibilidad.models import Disponibilidad, Tipo
from disponibilidad.utils import calcular_rango, hay_conflicto, rango_horario_empresa
from trabajos.utils import filtrar_trabajos_por_distancia_sql
from usuario.models import Usuario
from usuario.utils import foto_usuario_api
from servicios.models import Servicio
from usuario_localizacion.models import UsuarioLocalizacion
from usuario_profesion.models import UsuarioProfesion
from empresas.models import Empresa
from .models import Calificacion, CalificacionDireccion, OfertaTrabajo, Trabajo, TrabajoServicio
from .serializers import TrabajoCreateSerializer, TrabajoDetailSerializer, TrabajoListSerializer, TrabajoSerializer
from .whatsapp_helpers import mensaje_whatsapp_trabajo
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import AllowAny
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from django.utils import timezone as django_timezone
from django.db.models import Q
import calendar as calendar_module
from datetime import date as date_cls, timedelta as timedelta_cls
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from mensajeria.models import Recurso, Mensajes

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Aprobación / rechazo de un trabajo (efectos compartidos entre la acción
# autenticada del profesional y el link por token del template de WhatsApp).
# ---------------------------------------------------------------------------
def _validar_precio_en_rango(trabajo, precio_estimado):
    """Valida el precio estimado contra el rango congelado del trabajo y lo
    devuelve como Decimal. Lanza ValueError con un mensaje mostrable."""
    if precio_estimado is None or str(precio_estimado).strip() == '':
        raise ValueError('Definí el precio dentro del rango antes de aceptar el trabajo.')

    try:
        precio = Decimal(str(precio_estimado))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('El precio indicado no es válido.')

    if trabajo.precio_min is not None and precio < trabajo.precio_min:
        raise ValueError(f'El precio no puede ser menor a {trabajo.precio_min}.')
    if trabajo.precio_max is not None and precio > trabajo.precio_max:
        raise ValueError(f'El precio no puede ser mayor a {trabajo.precio_max}.')

    return precio


def aplicar_aprobacion_trabajo(trabajo, precio_estimado=None, permitir_precio_pendiente=False):
    """status→aceptado, notifica al cliente (push + WhatsApp), crea chat + mensaje
    default del profesional y emite por websocket. El caller valida el estado.

    Si el trabajo viene con precio personalizado (`requiere_estimacion_precio`),
    `precio_estimado` es obligatorio, tiene que caer dentro del rango congelado y
    pasa a ser el `precio_final`.

    `permitir_precio_pendiente` existe para el link de WhatsApp: ahí no hay dónde
    tipear el precio, así que en vez de bloquear la confirmación el trabajo queda
    aceptado con el precio pendiente (se completa después con `estimar_precio`).
    """
    profesional = trabajo.profesional

    # Evita overbooking: nada impedía aceptar dos trabajos superpuestos en el
    # mismo horario (la consulta de disponibilidad y la creación del trabajo
    # solo descartan conflictos contra trabajos ya 'aceptado'/'finalizado',
    # así que dos solicitudes 'pendiente' para el mismo slot podían coexistir
    # y ambas terminar aceptadas). Esta es la última línea de defensa, al
    # momento de aceptar.
    if trabajo.fecha_inicio and trabajo.fecha_fin:
        hay_conflicto = Trabajo.objects.filter(
            profesional=profesional,
            status__in=['aceptado', 'finalizado'],
            fecha_inicio__lt=trabajo.fecha_fin,
            fecha_fin__gt=trabajo.fecha_inicio,
        ).exclude(pk=trabajo.pk).exists()
        if hay_conflicto:
            raise ValueError(
                'Ya tenés otro trabajo aceptado que se superpone con este horario. '
                'Rechazá o reprogramá el conflicto antes de aceptar este.'
            )

    if trabajo.requiere_estimacion_precio:
        if precio_estimado is None and permitir_precio_pendiente:
            pass
        else:
            precio = _validar_precio_en_rango(trabajo, precio_estimado)
            trabajo.precio_estimado = precio
            trabajo.precio_final = precio
            trabajo.requiere_estimacion_precio = False

    trabajo.status = 'aceptado'
    trabajo.save()

    mensaje_aceptado = f"{profesional.nombre} aceptó tu solicitud de trabajo"
    if trabajo.precio_final is not None:
        mensaje_aceptado += f" por ${trabajo.precio_final}"

    notificar_usuario.delay(
        usuario_id=trabajo.usuario.id,
        titulo="¡Trabajo aceptado!",
        mensaje=mensaje_aceptado,
        data={
            'deep_link': f'/trabajos/{trabajo.id}',
            'entity_id': trabajo.id,
            'tipo': 'trabajo_aceptado'
        }
    )

    enviar_mensaje_whatsapp_task.delay(
        usuario_id=trabajo.usuario.id,
        body=mensaje_whatsapp_trabajo(
            trabajo,
            encabezado=f"Tu trabajo con *{profesional.nombre} {profesional.apellido}* *ha sido aceptado*.",
        ),
        profesional_id=trabajo.profesional_id,
    )

    chat = Chat.objects.filter(
        Q(sender=trabajo.usuario, receiver=trabajo.profesional) |
        Q(sender=trabajo.profesional, receiver=trabajo.usuario)
    ).first()

    if not chat:
        chat = Chat.objects.create(
            sender=trabajo.profesional,
            receiver=trabajo.usuario,
            trabajo=trabajo
        )

    mensaje = Mensajes.objects.create(
        texto=trabajo.profesional.defaultMessageReservation,
        sender=trabajo.profesional,
        chat=chat,
        trabajo=trabajo
    )

    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(f'user_{trabajo.usuario.id}', {
        'type': 'chat_message',
        'message': mensaje.texto,
        'user_id': trabajo.profesional.id,
        'leido': False,
        'chat_id': chat.id,
        'trabajo': TrabajoDetailSerializer(trabajo).data,
        'chat': {
            'id': chat.id,
            'sender_id': chat.sender.id,
            'sender_nombre': f"{chat.sender.nombre} {chat.sender.apellido}",
            'receiver_id': chat.receiver.id,
            'receiver_nombre': f"{chat.receiver.nombre} {chat.receiver.apellido}",
            'trabajo_id': chat.trabajo.id if chat.trabajo else None,
            'ultimo_mensaje_at': mensaje.created_at.isoformat(),
        }
    })
    return trabajo


def aplicar_rechazo_trabajo(trabajo, motivo=None):
    """status→cancelado, libera la disponibilidad y notifica al cliente."""
    profesional = trabajo.profesional
    trabajo.status = 'cancelado'
    if motivo:
        trabajo.comentario_cliente = f"Rechazado por profesional: {motivo}"
    trabajo.save()

    if trabajo.disponibilidad:
        trabajo.disponibilidad.delete()

    notificar_usuario.delay(
        usuario_id=trabajo.usuario.id,
        titulo="¡Trabajo rechazado!",
        mensaje=f"{profesional.nombre} ha rechazado tu solicitud de trabajo",
        data={
            'deep_link': f'/trabajos/{trabajo.id}',
            'entity_id': trabajo.id,
            'tipo': 'trabajo_rechazado'
        }
    )

    enviar_mensaje_whatsapp_task.delay(
        usuario_id=trabajo.usuario.id,
        body=mensaje_whatsapp_trabajo(
            trabajo,
            encabezado=f"Tu trabajo con *{profesional.nombre} {profesional.apellido}* *fue rechazado*.",
            motivo=motivo or None,
        ),
        profesional_id=trabajo.profesional_id,
    )
    return trabajo


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def confirmar_trabajo_por_token(request, token):
    """Link del template de WhatsApp al profesional. GET devuelve el detalle para
    mostrarlo en la web; POST confirma (aprueba) el trabajo. Idempotente."""
    trabajo = get_object_or_404(
        Trabajo.objects.select_related('usuario', 'profesional', 'disponibilidad'),
        token_confirmacion=token,
    )

    if request.method == 'GET':
        return Response(TrabajoDetailSerializer(trabajo).data, status=status.HTTP_200_OK)

    if trabajo.status == 'aceptado':
        return Response(
            {'message': 'El trabajo ya estaba confirmado', 'status': trabajo.status,
             'trabajo': TrabajoDetailSerializer(trabajo).data},
            status=status.HTTP_200_OK,
        )
    if trabajo.status != 'pendiente':
        return Response(
            {'error': f'No se puede confirmar un trabajo en estado "{trabajo.status}"',
             'status': trabajo.status},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # El link de WhatsApp no tiene dónde tipear el precio: si el trabajo es de
    # precio personalizado se confirma igual y el precio queda pendiente de
    # definirse desde la app, en vez de bloquear la confirmación.
    aplicar_aprobacion_trabajo(trabajo, permitir_precio_pendiente=True)

    if trabajo.requiere_estimacion_precio:
        mensaje = 'Trabajo confirmado. Definí el precio dentro del rango desde la app.'
    else:
        mensaje = 'Trabajo confirmado'

    return Response(
        {'message': mensaje, 'status': trabajo.status,
         'trabajo': TrabajoDetailSerializer(trabajo).data},
        status=status.HTTP_200_OK,
    )


@api_view(['POST'])
@permission_classes([AllowAny])
def rechazar_trabajo_por_token(request, token):
    """Rechaza (cancela) el trabajo desde el link del template. Idempotente."""
    trabajo = get_object_or_404(
        Trabajo.objects.select_related('usuario', 'profesional', 'disponibilidad'),
        token_confirmacion=token,
    )

    if trabajo.status == 'cancelado':
        return Response(
            {'message': 'El trabajo ya estaba rechazado', 'status': trabajo.status},
            status=status.HTTP_200_OK,
        )
    if trabajo.status != 'pendiente':
        return Response(
            {'error': f'No se puede rechazar un trabajo en estado "{trabajo.status}"',
             'status': trabajo.status},
            status=status.HTTP_400_BAD_REQUEST,
        )

    motivo = request.data.get('motivo', '') or ''
    aplicar_rechazo_trabajo(trabajo, motivo=motivo)
    return Response(
        {'message': 'Trabajo rechazado', 'status': trabajo.status},
        status=status.HTTP_200_OK,
    )


class TrabajoViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        # Guest puede ver calificaciones públicas de un profesional
        if self.action == 'listado_por_usuario':
            from rest_framework.permissions import AllowAny
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user

        rol = self.request.query_params.get('rol')
        if rol == 'profesional':
            # Agenda del profesional: solo trabajos donde es el destinatario,
            # no los que él mismo solicitó como cliente a otro profesional.
            queryset = Trabajo.objects.filter(profesional=user)
        elif rol == 'cliente':
            queryset = Trabajo.objects.filter(usuario=user)
        else:
            queryset = Trabajo.objects.filter(
                Q(usuario=user) | Q(profesional=user)
            )

        # Filtro por fecha
        fecha = self.request.query_params.get('date')
        if fecha:
            fecha_parsed = parse_date(fecha)
            if fecha_parsed:
                queryset = queryset.filter(fecha_inicio__date=fecha_parsed)

        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        if self.action == 'list':
            queryset = queryset.exclude(status='pendiente_urgente')

        return queryset.order_by('-created_at')
        
    def get_serializer_class(self):
        if self.action == 'create':
            return TrabajoCreateSerializer
        elif self.action == 'retrieve': 
            return TrabajoDetailSerializer
        elif self.action == 'list':
            return TrabajoListSerializer
        return TrabajoDetailSerializer

    def _enviar_mensaje_chat_ws(self, chat, mensaje, trabajo):
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(f'user_{chat.receiver.id}', {
            'type': 'chat_message',
            'message': mensaje.texto,
            'user_id': chat.sender.id,
            'leido': False,
            'chat_id': chat.id,
            'trabajo': TrabajoDetailSerializer(trabajo).data,
            'chat': {
                'id': chat.id,
                'sender_id': chat.sender.id,
                'sender_nombre': f"{chat.sender.nombre} {chat.sender.apellido}",
                'receiver_id': chat.receiver.id,
                'receiver_nombre': f"{chat.receiver.nombre} {chat.receiver.apellido}",
                'trabajo_id': chat.trabajo.id if chat.trabajo else None,
                'ultimo_mensaje_at': mensaje.created_at.isoformat(),
            }
        })
    
    @action(detail=False, methods=['get'], url_path='calificaciones-usuario/(?P<usuario_id>[^/.]+)')
    def listado_por_usuario(self, request, usuario_id=None):
        """
        Retorna todas las calificaciones recibidas por un usuario específico.
        """
        calificaciones = Calificacion.objects.filter(
            user_cal_recibe_id=usuario_id,
            direccion=CalificacionDireccion.CLIENTE_A_PROFESIONAL,
        ).order_by('-created_at')

        data = [{
            'id': c.id,
            'rating': c.rating,
            'comentario': c.comentario,
            'user_cal_sender': c.user_cal_sender.id,
            'user_cal_sender_nombre': c.user_cal_sender.nombre,
            'user_cal_sender_apellido': c.user_cal_sender.apellido,
            'created_at': c.created_at,
            'trabajo_id': c.trabajo.id if c.trabajo else None
        } for c in calificaciones]

        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='aprobar')
    def aprobar_trabajo(self, request, pk=None):
        """
        Aprueba un trabajo pendiente.
        Solo el profesional asignado puede aprobar.
        Crea un chat entre el cliente y el profesional.

        Si el servicio tenía precio personalizado, hay que mandar
        `precio_estimado` y tiene que caer dentro del rango solicitado.
        """
        trabajo = self.get_object()

        if trabajo.profesional != request.user:
            return Response(
                {'error': 'Solo el profesional asignado puede aprobar este trabajo'},
                status=status.HTTP_403_FORBIDDEN
            )

        if trabajo.status != 'pendiente':
            return Response(
                {'error': f'No se puede aprobar un trabajo en estado "{trabajo.status}"'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            aplicar_aprobacion_trabajo(trabajo, precio_estimado=request.data.get('precio_estimado'))
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'message': 'Trabajo aprobado exitosamente',
            'trabajo': TrabajoDetailSerializer(trabajo).data
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='estimar-precio')
    def estimar_precio(self, request, pk=None):
        """Define el precio de un trabajo que quedó aceptado sin precio.

        Pasa cuando el profesional confirma desde el link de WhatsApp un trabajo
        con precio personalizado: ahí no hay dónde tipear el precio, así que se
        acepta y se completa después desde acá.
        """
        trabajo = self.get_object()

        if trabajo.profesional != request.user:
            return Response(
                {'error': 'Solo el profesional asignado puede definir el precio'},
                status=status.HTTP_403_FORBIDDEN
            )

        if not trabajo.requiere_estimacion_precio:
            return Response(
                {'error': 'Este trabajo ya tiene el precio definido'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            precio = _validar_precio_en_rango(trabajo, request.data.get('precio_estimado'))
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        trabajo.precio_estimado = precio
        trabajo.precio_final = precio
        trabajo.requiere_estimacion_precio = False
        trabajo.save(update_fields=[
            'precio_estimado', 'precio_final', 'requiere_estimacion_precio', 'updated_at',
        ])

        notificar_usuario.delay(
            usuario_id=trabajo.usuario.id,
            titulo="Precio definido",
            mensaje=f"{trabajo.profesional.nombre} definió el precio de tu trabajo: ${precio}",
            data={
                'deep_link': f'/trabajos/{trabajo.id}',
                'entity_id': trabajo.id,
                'tipo': 'trabajo_aceptado',
            }
        )

        return Response({
            'message': 'Precio definido',
            'trabajo': TrabajoDetailSerializer(trabajo).data
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='contador-urgentes')
    def contador_urgentes(self, request):
        logged_user = request.user
        
        if logged_user.is_owner_empresa:
            profesiones_ids = UsuarioProfesion.objects.filter(
                usuario=logged_user
            ).values_list('profesion_id', flat=True)
            
            trabajos_online_qs = Trabajo.objects.filter(
                esUrgente=True,
                status='pendiente_urgente',
                profesion_urgente_id__in=profesiones_ids,
                fecha_inicio__gte=django_timezone.now(),
            ).exclude(
                usuario=logged_user
            ).exclude(
                ofertas__profesional=logged_user
            ).distinct()
            
            localizacion_usuario = UsuarioLocalizacion.objects.filter(
                usuario=logged_user,
                localizacion__isPrimary=True
            ).select_related('localizacion').first()
            
            if not localizacion_usuario:
                localizacion_usuario = UsuarioLocalizacion.objects.filter(
                    usuario=logged_user
                ).select_related('localizacion').first()
            
            online_count = 0
            if localizacion_usuario:
                trabajo_ids_cercanos = filtrar_trabajos_por_distancia_sql(
                    trabajos_online_qs,
                    logged_user,
                    localizacion_usuario.localizacion.latitud,
                    localizacion_usuario.localizacion.longitud
                )
                online_count = len(trabajo_ids_cercanos)
            else:
                online_count = 0

            urgente_asignado_pendiente = Trabajo.objects.filter(
                esUrgente=True,
                status='pendiente',
                profesional=logged_user
            ).count()

            # Alertas de producto en zona (comercios con vende_productos).
            productos_online = 0
            empresa_productos = Empresa.objects.filter(
                admin_id=logged_user, vende_productos=True, is_deleted=False
            ).first()
            if empresa_productos and localizacion_usuario and localizacion_usuario.localizacion:
                from trabajos.models import AlertaProductoUrgente
                from localizacion.utils import calcular_distancia_km as _calc_dist
                from rubro.utils import alertas_visibles_para_empresa

                rango = float(getattr(logged_user, 'rango_mapa_km', None) or 10)
                lat_u = float(localizacion_usuario.localizacion.latitud)
                lng_u = float(localizacion_usuario.localizacion.longitud)
                alertas_prod = (
                    AlertaProductoUrgente.objects.filter(
                        is_deleted=False,
                        expires_at__gte=django_timezone.now(),
                        status__in=['abierta', 'en_respuesta'],
                    )
                    .exclude(usuario=logged_user)
                    .exclude(respuestas__profesional=logged_user)
                    .select_related('localizacion')
                )
                alertas_prod = alertas_visibles_para_empresa(
                    empresa_productos, alertas_prod
                ).distinct()
                for alerta in alertas_prod:
                    loc = alerta.localizacion
                    if not loc or loc.latitud is None or loc.longitud is None:
                        continue
                    dist = _calc_dist(
                        lat_u,
                        lng_u,
                        float(loc.latitud),
                        float(loc.longitud),
                    )
                    if dist <= rango:
                        productos_online += 1

            # online/total = urgentes públicos en zona (servicios + productos).
            online_total = online_count + productos_online
            return Response({
                'online': online_total,
                'pendientes': urgente_asignado_pendiente,
                'total': online_total,
                'servicios_online': online_count,
                'productos_online': productos_online,
            }, status=status.HTTP_200_OK)
        
        else:
            # Cliente sin empresa: badges "Urgente" sólo muestran subastas abiertas
            # (trabajo aún en pendiente_urgente, sin profesional elegido).
            # No incluye trabajo aprobado/en curso, aunque existan muchas ofertas en otros estados viejos.
            trabajos_sin_aprobacion = Trabajo.objects.filter(
                esUrgente=True,
                usuario=logged_user,
                status='pendiente_urgente',
            ).count()

            ofertas_sobre_trabajo_abierto = OfertaTrabajo.objects.filter(
                trabajo__usuario=logged_user,
                trabajo__esUrgente=True,
                trabajo__status='pendiente_urgente',
                status='pendiente',
            ).count()

            from trabajos.models import AlertaProductoUrgente
            alertas_producto_activas = AlertaProductoUrgente.objects.filter(
                usuario=logged_user,
                is_deleted=False,
                status__in=['abierta', 'en_respuesta'],
            ).count()

            return Response(
                {
                    # Ofertas pendientes sólo dentro de trabajo aún sin aprobación del cliente (informativo)
                    'online': ofertas_sobre_trabajo_abierto,
                    'pendientes': trabajos_sin_aprobacion + alertas_producto_activas,
                    # Usado por la BottomBar cliente: cuenta publicaciones pendientes de resolver, no ofertas
                    'total': trabajos_sin_aprobacion + alertas_producto_activas,
                    'servicios_pendientes': trabajos_sin_aprobacion,
                    'productos_pendientes': alertas_producto_activas,
                },
                status=status.HTTP_200_OK,
            )

    @action(detail=False, methods=['get'], url_path='ocupacion-mes')
    def ocupacion_mes(self, request):
        """
        Ocupación por día del mes para el profesional logueado (trabajos asignados).
        Una sola query liviana + conteo en memoria (típicamente pocos registros por mes).
        """
        user = request.user
        try:
            year = int(request.query_params.get('year', django_timezone.now().year))
            month = int(request.query_params.get('month', django_timezone.now().month))
        except (TypeError, ValueError):
            return Response(
                {'error': 'year y month deben ser enteros'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if month < 1 or month > 12:
            return Response({'error': 'month inválido'}, status=status.HTTP_400_BAD_REQUEST)

        last_day = calendar_module.monthrange(year, month)[1]
        start_d = date_cls(year, month, 1)
        end_d = date_cls(year, month, last_day)

        qs = (
            Trabajo.objects.filter(profesional=user)
            .exclude(status='cancelado')
            .filter(
                fecha_inicio__isnull=False,
                fecha_fin__isnull=False,
                fecha_inicio__date__lte=end_d,
                fecha_fin__date__gte=start_d,
            )
            .only('id', 'fecha_inicio', 'fecha_fin', 'status')
        )

        day_counts = {d: 0 for d in range(1, last_day + 1)}
        pendientes_counts = {d: 0 for d in range(1, last_day + 1)}
        for t in qs.iterator(chunk_size=200):
            fi = django_timezone.localtime(t.fecha_inicio).date()
            ff = django_timezone.localtime(t.fecha_fin).date()
            d_start = max(fi, start_d)
            d_end = min(ff, end_d)
            if d_start > d_end:
                continue
            es_pendiente = t.status == 'pendiente'
            current = d_start
            while current <= d_end:
                day_counts[current.day] += 1
                if es_pendiente:
                    pendientes_counts[current.day] += 1
                current += timedelta_cls(days=1)

        max_c = max(day_counts.values()) if day_counts else 0
        dias = []
        for dia in range(1, last_day + 1):
            c = day_counts[dia]
            porcentaje = int(round(100 * c / max_c)) if max_c else 0
            if c == 0:
                nivel = 'libre'
            elif c == 1:
                nivel = 'medio'
            else:
                nivel = 'alto'

            dias.append({
                'dia': dia,
                'count': c,
                'pendientes': pendientes_counts[dia],
                'porcentaje': porcentaje,
                'nivel': nivel,
            })

        return Response({
            'year': year,
            'month': month,
            'dias': dias,
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='dias-pendientes')
    def dias_pendientes(self, request):
        """
        Fechas (día de inicio local) con trabajos pendientes asignados al profesional.
        Sirve al calendario para saltar al día sin revisar mes completo.
        """
        user = request.user
        qs = (
            Trabajo.objects.filter(
                profesional=user,
                status='pendiente',
                fecha_inicio__isnull=False,
            )
            .only('id', 'fecha_inicio')
        )
        by_date: dict[str, int] = {}
        for t in qs.iterator(chunk_size=200):
            key = django_timezone.localtime(t.fecha_inicio).date().isoformat()
            by_date[key] = by_date.get(key, 0) + 1
        dias = [
            {'fecha': fecha, 'count': count}
            for fecha, count in sorted(by_date.items())
        ]
        return Response({'dias': dias}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='contador-pendientes')
    def contador_pendientes(self, request):
        """
        Solo reservas en estado pendiente (ni aceptadas, finalizadas ni canceladas):
        - como_cliente / como_profesional / total
        """
        user = request.user
        cc = Trabajo.objects.filter(usuario=user, status='pendiente').count()
        cp = Trabajo.objects.filter(profesional=user, status='pendiente').count()
        return Response(
            {
                'como_cliente': cc,
                'como_profesional': cp,
                'total': cc + cp,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['get'], url_path='contador-por-estado')
    def contador_por_estado(self, request):
        """
        Conteo de reservas por estado, mismo criterio que el listado del historial:
        no incluye pendiente_urgente (esas van al flujo de urgentes, no a Historial).
        """
        from django.db.models import Count

        user = request.user
        estados = ['pendiente', 'aceptado', 'finalizado', 'cancelado']

        def _por_estado(qs):
            raw = {
                row['status']: row['c']
                for row in qs.values('status').annotate(c=Count('id'))
            }
            return {
                'pendiente': raw.get('pendiente', 0),
                'aceptado': raw.get('aceptado', 0),
                'finalizado': raw.get('finalizado', 0),
                'cancelado': raw.get('cancelado', 0),
            }

        como_cliente = _por_estado(Trabajo.objects.filter(usuario=user, status__in=estados))
        como_profesional = _por_estado(Trabajo.objects.filter(profesional=user, status__in=estados))
        return Response(
            {
                'como_cliente': como_cliente,
                'como_profesional': como_profesional,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='finalizar')
    def finalizar_trabajo(self, request, pk=None):
        trabajo = self.get_object()

        if trabajo.usuario != request.user and trabajo.profesional != request.user:
            return Response(
                {'error': 'No tenés permisos para finalizar este trabajo'},
                status=status.HTTP_403_FORBIDDEN
            )

        if trabajo.status != 'aceptado':
            return Response(
                {'error': f'No se puede finalizar un trabajo en estado "{trabajo.status}"'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # No se puede marcar como finalizado un trabajo que todavía no empezó
        # (nada lo impedía antes: se podía "completar" una cita del día
        # siguiente apenas se aceptaba).
        if trabajo.fecha_inicio and django_timezone.now() < trabajo.fecha_inicio:
            return Response(
                {'error': 'No se puede finalizar un trabajo antes de la fecha y hora agendada'},
                status=status.HTTP_400_BAD_REQUEST
            )

        trabajo.status = 'finalizado'
        trabajo.save()

        chat = Chat.objects.filter(trabajo=trabajo).first()
        if not chat:
            chat = Chat.objects.filter(
                Q(sender=trabajo.usuario, receiver=trabajo.profesional) |
                Q(sender=trabajo.profesional, receiver=trabajo.usuario)
            ).first()

        logger.info(f"[FINALIZAR] trabajo_id={trabajo.id} chat={chat} usuario={trabajo.usuario.id} profesional={trabajo.profesional.id}")

        if chat:
            ya_existe = Mensajes.objects.filter(
                chat=chat,
                tipo=Mensajes.TipoMensaje.CALIFICACION,
                trabajo=trabajo,
            ).exists()

            logger.info(f"[FINALIZAR] ya_existe_cal={ya_existe}")

            if not ya_existe:
                mensaje_cal = Mensajes.objects.create(
                    texto='',
                    sender=trabajo.profesional,
                    chat=chat,
                    trabajo=trabajo,
                    tipo=Mensajes.TipoMensaje.CALIFICACION,
                    metadata={
                        'trabajo_id': trabajo.id,
                        'puntaje': None,
                        'comentario': None,
                    }
                )
                chat.ultimo_mensaje_at = mensaje_cal.created_at
                chat.save()

                channel_layer = get_channel_layer()
                async_to_sync(channel_layer.group_send)(f'user_{trabajo.usuario.id}', {
                    'type': 'chat_message',
                    'mensaje_id': mensaje_cal.mensaje_id,
                    'user_id': trabajo.profesional.id,
                    'created_at': mensaje_cal.created_at.isoformat(),
                    'chat_id': chat.id,
                    'leido': False,
                    'tipo': Mensajes.TipoMensaje.CALIFICACION,
                    'metadata': mensaje_cal.metadata,
                    'recurso': None,
                })
        else:
            logger.warning(f"[FINALIZAR] No se encontró chat para trabajo_id={trabajo.id}")
        if trabajo.metodo_pago in ('mercadopago', 'tarjeta'):
            try:
                from pagos.services import liberar_pagos_entidad
                liberados = liberar_pagos_entidad('trabajo', trabajo.id)
                logger.info("Liberados %d pagos para trabajo %s", liberados, trabajo.id)
            except Exception as e:
                logger.exception("Error liberando pagos para trabajo %s", trabajo.id)

        from trabajos.tasks import ejecutar_post_finalizacion_trabajo
        ejecutar_post_finalizacion_trabajo(trabajo)

        trabajo_data = TrabajoDetailSerializer(trabajo).data

        channel_layer = get_channel_layer()
        ws_payload = {
            'type': 'trabajo_finalizado',
            'trabajo_id': trabajo.id,
            'status': 'finalizado',
            'metodo_pago': trabajo.metodo_pago or 'efectivo',
        }

        for uid in (trabajo.usuario.id, trabajo.profesional.id):
            room = f"user_{uid}"
            try:
                async_to_sync(channel_layer.group_send)(room, ws_payload)
            except Exception as e:
                logger.warning("Error enviando WS trabajo_finalizado a %s: %s", room, e)

        return Response({
            'message': 'Trabajo finalizado exitosamente',
            'trabajo': trabajo_data
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='rechazar')
    def rechazar_trabajo(self, request, pk=None):
        """
        Rechaza un trabajo pendiente.
        Solo el profesional asignado puede rechazar.
        Puede incluir un motivo opcional.
        """
        trabajo = self.get_object()
        motivo = request.data.get('motivo', '')
        
        # Validar que el usuario es el profesional asignado
        if trabajo.profesional != request.user:
            return Response(
                {'error': 'Solo el profesional asignado puede rechazar este trabajo'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Validar que el trabajo esté en estado pendiente
        if trabajo.status != 'pendiente':
            return Response(
                {'error': f'No se puede rechazar un trabajo en estado "{trabajo.status}"'},
                status=status.HTTP_400_BAD_REQUEST
            )

        aplicar_rechazo_trabajo(trabajo, motivo=motivo)
        return Response({
            'message': 'Trabajo rechazado exitosamente',
            'trabajo': TrabajoDetailSerializer(trabajo).data
        }, status=status.HTTP_200_OK)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        usuario = request.user
        descripcion = serializer.validated_data.get('descripcion', '')
        esUrgente = serializer.validated_data.get('esUrgente', False)
        servicios_ids = serializer.validated_data['servicios_ids']
        fecha = serializer.validated_data['fecha']
        hora = serializer.validated_data['hora']
        profesional_id = serializer.validated_data['profesional_id']
        es_domicilio_profesional = serializer.validated_data['es_domicilio_profesional']
        fotos_urls = serializer.validated_data.get('fotos', [])
        metodo_pago = serializer.validated_data.get('metodo_pago', 'efectivo')

        try:
            profesional = Usuario.objects.get(id=profesional_id)
        except Usuario.DoesNotExist:
            return Response({'error': 'Profesional no encontrado'}, status=status.HTTP_404_NOT_FOUND)

        currency = None
        empresa_profesional = profesional.empresas_administradas.first()
        if empresa_profesional:
            currency = empresa_profesional.moneda_local

            # Nada validaba que el método de pago elegido siga habilitado por
            # la empresa: un profesional podía desactivar "efectivo" en su
            # configuración (quedando sin NINGÚN método activo, ya que
            # "tarjeta" requiere Mercado Pago vinculado) y un cliente igual
            # podía reservar pidiendo pagar en efectivo.
            metodo_pago_habilitado = (
                (metodo_pago == 'efectivo' and empresa_profesional.acepta_efectivo)
                or (metodo_pago in ('tarjeta', 'mercadopago') and empresa_profesional.acepta_tarjeta)
            )
            if not metodo_pago_habilitado:
                return Response(
                    {'error': 'Este profesional no acepta el método de pago seleccionado'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        servicios = Servicio.objects.filter(id__in=servicios_ids)
        if not servicios.exists():
            return Response({'error': 'No se encontraron servicios válidos'}, status=status.HTTP_400_BAD_REQUEST)

        duracion_total = sum([s.tiempo for s in servicios])
        inicio, fin = calcular_rango(fecha, hora, duracion_total)

        rango_empresa = rango_horario_empresa(profesional, inicio)
        if not rango_empresa:
            return Response({'error': 'Fuera del horario de trabajo del profesional'}, status=status.HTTP_409_CONFLICT)

        if hay_conflicto(profesional.id, inicio, fin):
            return Response({'error': 'El horario se solapa con otro trabajo'}, status=status.HTTP_409_CONFLICT)

        localizacion = None

        if es_domicilio_profesional:
            userLocation = UsuarioLocalizacion.objects.filter(usuario=profesional)
            existsPrincipal = userLocation.filter(es_principal=True).exists()
            if existsPrincipal:
                localizacion = userLocation.get(es_principal=True).localizacion
            else:
                localizacion = userLocation.first().localizacion if userLocation.first() else None
        else:
            userLocation = UsuarioLocalizacion.objects.filter(usuario=request.user)
            existsPrincipal = userLocation.filter(es_principal=True).exists()
            if existsPrincipal:
                localizacion = userLocation.filter(es_principal=True).first().localizacion
            else:
                localizacion = userLocation.first().localizacion if userLocation.first() else None

        if (
            not es_domicilio_profesional
            and localizacion
            and localizacion.latitud is not None
            and localizacion.longitud is not None
        ):
            from usuario.zonas_utils import (
                mensaje_zona_no_atendida,
                ubicacion_bloqueada_por_zonas_profesional,
            )
            if ubicacion_bloqueada_por_zonas_profesional(
                profesional,
                localizacion.latitud,
                localizacion.longitud,
            ):
                return Response(
                    {'error': mensaje_zona_no_atendida()},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        disponibilidad_ocupada = Disponibilidad.objects.create(
            usuario=profesional,
            fecha_inicio=inicio,
            fecha_fin=fin,
            tipo=Tipo.OCUPADO,
            origen='trabajo'
        )

        # Precio personalizado: si alguno de los servicios pedidos se ofrece como
        # rango, el trabajo entero queda a estimar. El precio no se conoce todavía
        # (lo define el profesional al aceptar), así que no se fija `precio_final`
        # y se congela el rango sumando los extremos de cada servicio.
        servicios_con_rango = [s for s in servicios if s.usa_precio_rango]
        requiere_estimacion_precio = bool(servicios_con_rango)

        if requiere_estimacion_precio:
            precio_final = None
            # Un servicio de precio fijo aporta su precio a los dos extremos del
            # rango; sólo los que tienen rango aportan su mínimo/máximo.
            precio_min = sum([
                s.precio_min if s.usa_precio_rango else s.precio for s in servicios
            ])
            precio_max = sum([
                s.precio_max if s.usa_precio_rango else s.precio for s in servicios
            ])
            # Sin precio no hay nada que aceptar de una: el profesional tiene que
            # pasar por la card pendiente para estimarlo.
            newStatus = 'pendiente'
        else:
            precio_final = sum([s.precio for s in servicios])
            precio_min = None
            precio_max = None
            newStatus = 'aceptado' if profesional.auto_aprobacion_trabajos else 'pendiente'

        cupon = None
        cupon_codigo = (serializer.validated_data.get('cupon_codigo') or '').strip()
        if cupon_codigo and empresa_profesional:
            from cupones.views import calcular_monto_descuento, resolver_cupon_para_canje

            cupon = resolver_cupon_para_canje(
                codigo=cupon_codigo, empresa_id=empresa_profesional.id, cliente_id=usuario.id,
            )
            if not cupon:
                return Response(
                    {'error': 'El cupón ingresado no es válido o ya no está disponible'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if requiere_estimacion_precio:
                # Sin precio_final fijo todavía: el descuento se aplica a los dos
                # extremos del rango que se le muestra al cliente.
                descuento_min = calcular_monto_descuento(cupon, precio_min)
                descuento_max = calcular_monto_descuento(cupon, precio_max)
                precio_min = max(Decimal('0'), precio_min - Decimal(str(descuento_min)))
                precio_max = max(Decimal('0'), precio_max - Decimal(str(descuento_max)))
            else:
                descuento = calcular_monto_descuento(cupon, precio_final)
                precio_final = max(Decimal('0'), precio_final - Decimal(str(descuento)))

        trabajo = Trabajo.objects.create(
            usuario=usuario,
            profesional=profesional,
            descripcion=descripcion,
            esUrgente=esUrgente,
            disponibilidad=disponibilidad_ocupada,
            fecha_inicio=inicio,
            fecha_fin=fin,
            es_domicilio_profesional=es_domicilio_profesional,
            precio_final=precio_final,
            precio_min=precio_min,
            precio_max=precio_max,
            requiere_estimacion_precio=requiere_estimacion_precio,
            localizacion=localizacion,
            status=newStatus,
            metodo_pago=metodo_pago,
            currency=currency,
        )

        if cupon:
            cupon.marcar_usado(trabajo=trabajo)

        for servicio in servicios:
            TrabajoServicio.objects.create(
                trabajo=trabajo,
                servicio=servicio,
                precio=servicio.precio
            )

        for url in fotos_urls:
            Recurso.objects.create(trabajo=trabajo, url=url)

        cleanFecha = fecha.strftime('%d/%m/%Y')
        cleanHora = hora.strftime('%H:%M')
        notificar_usuario.delay(
            usuario_id=profesional.id,
            titulo="¡Nueva solicitud de trabajo!",
            mensaje=f"{request.user.nombre} ha creado una solicitud de trabajo para el dia {cleanFecha} a las {cleanHora}",
            data={
                'deep_link': f'/trabajos/{trabajo.id}',
                'entity_id': trabajo.id,
                'tipo': 'trabajo_creado'
            }
        )

        if newStatus == 'aceptado':
            encabezado_whatsapp = (
                f"Tu trabajo con *{profesional.nombre} {profesional.apellido}* *ha sido aceptado*."
            )
        else:
            encabezado_whatsapp = (
                f"Tu solicitud de trabajo con *{profesional.nombre} {profesional.apellido}* fue registrada.\n"
                f"Está *pendiente de confirmación* del profesional. "
                f"Te vamos a avisar por acá apenas la acepte."
            )

        enviar_mensaje_whatsapp_task.delay(
            usuario_id=usuario.id,
            body=mensaje_whatsapp_trabajo(trabajo, encabezado=encabezado_whatsapp),
            profesional_id=profesional.id,
        )

        # Reserva que requiere confirmación → avisar al profesional con el template
        # de botón (confirmar/rechazar por link).
        if newStatus == 'pendiente':
            from trabajos.tasks import enviar_template_confirmacion_trabajo_task
            enviar_template_confirmacion_trabajo_task.delay(trabajo.id)

        if profesional.auto_aprobacion_trabajos:
            chat = Chat.objects.filter(
                Q(sender=trabajo.usuario, receiver=trabajo.profesional) |
                Q(sender=trabajo.profesional, receiver=trabajo.usuario)
            ).first()

            if not chat:
                chat = Chat.objects.create(
                    sender=trabajo.profesional,
                    receiver=trabajo.usuario,
                    trabajo=trabajo
                )

            mensaje = Mensajes.objects.create(
                texto=trabajo.profesional.defaultMessageReservation,
                sender=trabajo.profesional,
                chat=chat,
                trabajo=trabajo

            )
            self._enviar_mensaje_chat_ws(chat, mensaje, trabajo)
            
        response_data = {
            'id': trabajo.id,
            'descripcion': trabajo.descripcion,
            'fecha_inicio': trabajo.fecha_inicio,
            'fecha_fin': trabajo.fecha_fin,
            'precio_final': trabajo.precio_final,
            'profesional_id': profesional.id,
            'servicios': [{'id': s.id, 'nombre': s.nombre, 'precio': s.precio} for s in servicios],
            'fotos': [r.url for r in trabajo.recursos.all()],
            'status': trabajo.status
        }

        if metodo_pago == 'mercadopago' and trabajo.precio_final:
            try:
                from pagos.services import crear_preferencia_trabajo
                mp_data = crear_preferencia_trabajo(trabajo, request)
                response_data['mercadopago'] = mp_data
            except Exception as e:
                logger.exception("Error creando preferencia MP para trabajo %s", trabajo.id)
                response_data['mercadopago_error'] = str(e)

        return Response(response_data, status=status.HTTP_201_CREATED)


class CalificacionViewSet(viewsets.ViewSet):

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        # Guest: resumen/listado de calificaciones de un profesional
        if self.action in ('resumen',):
            from rest_framework.permissions import AllowAny
            return [AllowAny()]
        return [IsAuthenticated()]

    def _actualizar_rating_recibido(self, recibe, rating, direccion, created):
        if not created:
            return
        if direccion == CalificacionDireccion.CLIENTE_A_PROFESIONAL:
            total_rating = recibe.rating * recibe.cant_calif
            recibe.cant_calif += 1
            recibe.rating = (total_rating + float(rating)) / recibe.cant_calif
            recibe.save(update_fields=['rating', 'cant_calif'])
        elif direccion == CalificacionDireccion.PROFESIONAL_A_CLIENTE:
            total_rating = recibe.rating_cliente * recibe.cant_calif_cliente
            recibe.cant_calif_cliente += 1
            recibe.rating_cliente = (total_rating + float(rating)) / recibe.cant_calif_cliente
            recibe.save(update_fields=['rating_cliente', 'cant_calif_cliente'])

    @transaction.atomic
    def create(self, request):
        usuario = request.user
        trabajo_id = request.data.get('trabajo_id')
        orden_id = request.data.get('orden_id')
        rating = request.data.get('rating')
        comentario = request.data.get('comentario', '')
        mensajeId = request.data.get('mensajeId', '')

        if not rating or (not trabajo_id and not orden_id):
            return Response(
                {'error': 'Faltan parámetros obligatorios'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if orden_id:
            from carritos.models import Orden
            try:
                orden = Orden.objects.select_related('empresa__admin_id', 'usuario').get(id=orden_id)
            except Orden.DoesNotExist:
                return Response({'error': 'Orden no encontrada'}, status=status.HTTP_404_NOT_FOUND)

            if orden.usuario_id == usuario.id:
                direccion = CalificacionDireccion.CLIENTE_A_PROFESIONAL
                recibe = orden.empresa.admin_id
            elif orden.empresa.admin_id_id == usuario.id:
                if orden.status != 'finalizada':
                    return Response(
                        {'error': 'Solo puedes calificar al cliente cuando la orden está finalizada'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                direccion = CalificacionDireccion.PROFESIONAL_A_CLIENTE
                recibe = orden.usuario
            else:
                return Response(
                    {'error': 'No puedes calificar esta orden'},
                    status=status.HTTP_403_FORBIDDEN,
                )

            calificacion, created = Calificacion.objects.update_or_create(
                orden=orden,
                user_cal_sender=usuario,
                defaults={
                    'rating': rating,
                    'comentario': comentario,
                    'user_cal_recibe': recibe,
                    'trabajo': None,
                    'direccion': direccion,
                },
            )
            self._actualizar_rating_recibido(recibe, rating, direccion, created)

            return Response({
                'id': calificacion.id,
                'orden_id': orden.id,
                'rating': calificacion.rating,
                'comentario': calificacion.comentario,
                'user_cal_recibe': recibe.id,
                'user_cal_sender': usuario.id,
                'direccion': direccion,
            }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

        try:
            trabajo = Trabajo.objects.select_related('profesional', 'usuario').get(id=trabajo_id)
        except Trabajo.DoesNotExist:
            return Response(
                {'error': 'Trabajo no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        if trabajo.usuario_id == usuario.id:
            direccion = CalificacionDireccion.CLIENTE_A_PROFESIONAL
            recibe = trabajo.profesional
        elif trabajo.profesional_id == usuario.id:
            if trabajo.status != 'finalizado':
                return Response(
                    {'error': 'Solo puedes calificar al cliente cuando el trabajo está finalizado'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            direccion = CalificacionDireccion.PROFESIONAL_A_CLIENTE
            recibe = trabajo.usuario
        else:
            return Response(
                {'error': 'No puedes calificar este trabajo'},
                status=status.HTTP_403_FORBIDDEN
            )

        profesional = trabajo.profesional

        calificacion, created = Calificacion.objects.update_or_create(
            trabajo=trabajo,
            user_cal_sender=usuario,
            defaults={
                'rating': rating,
                'comentario': comentario,
                'user_cal_recibe': recibe,
                'orden': None,
                'direccion': direccion,
            }
        )

        if direccion == CalificacionDireccion.CLIENTE_A_PROFESIONAL:
            chat = (
                Chat.objects.filter(trabajo=trabajo).first()
                or Chat.objects.filter(
                    Q(sender=trabajo.usuario, receiver=trabajo.profesional)
                    | Q(sender=trabajo.profesional, receiver=trabajo.usuario)
                ).first()
            )

            if mensajeId:
                mensaje = Mensajes.objects.filter(mensaje_id=mensajeId).first()
                if mensaje:
                    mensaje.calificado = True
                    mensaje.metadata = {
                        **(mensaje.metadata or {}),
                        'puntaje': float(rating),
                        'comentario': comentario,
                    }
                    mensaje.save()

                    channel_layer = get_channel_layer()
                    payload = {
                        'type': 'calificacion_recibida',
                        'mensaje_id': mensaje.mensaje_id,
                        'chat_id': mensaje.chat_id,
                        'puntaje': float(rating),
                        'comentario': comentario,
                        'trabajo_id': trabajo.id,
                    }
                    async_to_sync(channel_layer.group_send)(
                        f'user_{profesional.id}', payload
                    )
                    async_to_sync(channel_layer.group_send)(
                        f'user_{usuario.id}', payload
                    )

            if chat:
                mensajes_calificacion_pendientes = Mensajes.objects.filter(
                    Q(chat=chat)
                    & Q(tipo=Mensajes.TipoMensaje.CALIFICACION)
                    & Q(calificado=False)
                    & (
                        Q(trabajo=trabajo)
                        | Q(metadata__trabajo_id=trabajo.id)
                    )
                )
                for mensaje_pendiente in mensajes_calificacion_pendientes:
                    mensaje_pendiente.calificado = True
                    mensaje_pendiente.metadata = {
                        **(mensaje_pendiente.metadata or {}),
                        'puntaje': float(rating),
                        'comentario': comentario,
                    }
                    mensaje_pendiente.save()

                    channel_layer = get_channel_layer()
                    payload = {
                        'type': 'calificacion_recibida',
                        'mensaje_id': mensaje_pendiente.mensaje_id,
                        'chat_id': chat.id,
                        'puntaje': float(rating),
                        'comentario': comentario,
                        'trabajo_id': trabajo.id,
                    }
                    async_to_sync(channel_layer.group_send)(
                        f'user_{profesional.id}', payload
                    )
                    async_to_sync(channel_layer.group_send)(
                        f'user_{usuario.id}', payload
                    )

        self._actualizar_rating_recibido(recibe, rating, direccion, created)

        return Response({
            'id': calificacion.id,
            'trabajo_id': trabajo.id,
            'rating': calificacion.rating,
            'comentario': calificacion.comentario,
            'user_cal_recibe': recibe.id,
            'user_cal_sender': usuario.id,
            'direccion': direccion,
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)
    
    @action(detail=False, methods=['GET'], url_path='resumen/(?P<usuario_id>[^/.]+)')
    def resumen(self, request, usuario_id=None):
        """
        Devuelve promedio, cantidad y últimas calificaciones con nombre de usuario y servicios.
        """
        usuario = get_object_or_404(Usuario, id=usuario_id)

        ultimas = Calificacion.objects.filter(
            user_cal_recibe_id=usuario_id,
            direccion=CalificacionDireccion.CLIENTE_A_PROFESIONAL,
        ).select_related(
            'user_cal_sender',
            'trabajo'
        ).prefetch_related(
            'trabajo__trabajo_servicios__servicio'
        ).order_by('-created_at')[:3]

        ultimas_data = []
        for c in ultimas:
            servicios_nombres = []
            if c.trabajo:
                servicios_nombres = [
                    ts.servicio.nombre for ts in c.trabajo.trabajo_servicios.all()
                ]

            ultimas_data.append({
                'id': c.id,
                'rating': c.rating,
                'comentario': c.comentario,
                'created_at': c.created_at,
                'user_cal_sender_nombre': c.user_cal_sender.nombre,
                'user_cal_sender_apellido': c.user_cal_sender.apellido,
                'user_cal_sender_foto': foto_usuario_api(
                    c.user_cal_sender.foto_url or c.user_cal_sender.rounded_foto_url
                ),
                'trabajo_id': c.trabajo.id if c.trabajo else None,
                'servicios': servicios_nombres,
            })

        return Response({
            'usuario_id': usuario_id,
            'promedio': round(float(usuario.rating), 2),
            'cantidad': usuario.cant_calif,
            'ultimas': ultimas_data
        })

    def _requiere_profesional(self, request):
        if not request.user.is_owner_empresa:
            return Response(
                {'error': 'Solo los profesionales pueden ver calificaciones de clientes'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def _serializar_calificacion(self, c):
        servicios_nombres = []
        if c.trabajo:
            servicios_nombres = [
                ts.servicio.nombre for ts in c.trabajo.trabajo_servicios.all()
            ]
        elif c.orden:
            servicios_nombres = [
                item.producto.nombre for item in c.orden.items.select_related('producto').all()
            ]

        return {
            'id': c.id,
            'rating': c.rating,
            'comentario': c.comentario,
            'created_at': c.created_at,
            'user_cal_sender': c.user_cal_sender.id,
            'user_cal_sender_nombre': c.user_cal_sender.nombre,
            'user_cal_sender_apellido': c.user_cal_sender.apellido,
            'user_cal_sender_foto': foto_usuario_api(
                c.user_cal_sender.foto_url or c.user_cal_sender.rounded_foto_url
            ),
            'trabajo_id': c.trabajo.id if c.trabajo else None,
            'orden_id': c.orden.id if c.orden else None,
            'servicios': servicios_nombres,
        }

    def listado_cliente(self, request, usuario_id=None):
        denied = self._requiere_profesional(request)
        if denied:
            return denied

        cliente = get_object_or_404(Usuario, id=usuario_id)
        if cliente.is_owner_empresa:
            return Response(
                {'error': 'Este usuario no es un cliente'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        calificaciones = Calificacion.objects.filter(
            user_cal_recibe_id=usuario_id,
            direccion=CalificacionDireccion.PROFESIONAL_A_CLIENTE,
        ).select_related(
            'user_cal_sender', 'trabajo', 'orden',
        ).prefetch_related(
            'trabajo__trabajo_servicios__servicio',
            'orden__items__producto',
        ).order_by('-created_at')

        return Response(
            [self._serializar_calificacion(c) for c in calificaciones],
            status=status.HTTP_200_OK,
        )

    def resumen_cliente(self, request, usuario_id=None):
        denied = self._requiere_profesional(request)
        if denied:
            return denied

        cliente = get_object_or_404(Usuario, id=usuario_id)
        if cliente.is_owner_empresa:
            return Response(
                {'error': 'Este usuario no es un cliente'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ultimas = Calificacion.objects.filter(
            user_cal_recibe_id=usuario_id,
            direccion=CalificacionDireccion.PROFESIONAL_A_CLIENTE,
        ).select_related(
            'user_cal_sender', 'trabajo', 'orden',
        ).prefetch_related(
            'trabajo__trabajo_servicios__servicio',
            'orden__items__producto',
        ).order_by('-created_at')[:3]

        return Response({
            'usuario_id': usuario_id,
            'promedio': round(float(cliente.rating_cliente), 2),
            'cantidad': cliente.cant_calif_cliente,
            'ultimas': [self._serializar_calificacion(c) for c in ultimas],
        })