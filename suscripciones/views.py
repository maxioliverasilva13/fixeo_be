import base64
import json
import logging

from django.utils import timezone
from rest_framework import status, generics
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated, IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from datetime import timedelta

from .models import Plan, Subscripcion, SubscripcionStatus, CampanaMarketing, TemporadaBadges
from .serializers import (
    PlanSerializer,
    PlanAdminSerializer,
    SubscripcionSerializer,
    SubscripcionCreateSerializer,
    UsuarioSubscripcionActivaSerializer,
    CampanaMarketingSerializer,
    CampanaUsuarioInscriptoSerializer,
    TemporadaBadgesSerializer,
)
from .services.app_store_service import get_app_store_service
from .services.google_play_service import get_google_play_service
from .services.campanas_service import campana_vigente, usuario_elegible_plan_gratis


logger = logging.getLogger(__name__)


class PlanListView(APIView):
    """
    GET /planes/
    Devuelve los planes activos. No requiere autenticación (pública), pero si
    viene un JWT válido se usa para decidir si el plan gratis es elegible.
    El plan gratis solo se incluye si hay una campaña de marketing vigente y
    el usuario (o un visitante anónimo) es elegible para recibirlo.
    """

    def get(self, request):
        planes = Plan.objects.filter(activo=True).order_by('precio')
        campana = campana_vigente()

        user = request.user if request.user and request.user.is_authenticated else None
        if not campana or not usuario_elegible_plan_gratis(user):
            planes = planes.exclude(precio=0)
            campana = None

        serializer = PlanSerializer(planes, many=True, context={'campana_activa': campana})
        return Response(serializer.data)


class PlanDetailView(APIView):
    """
    GET /planes/<pk>/
    Detalle de un plan específico.
    """

    def get(self, request, pk):
        try:
            plan = Plan.objects.get(pk=pk, activo=True)
        except Plan.DoesNotExist:
            return Response({'detail': 'Plan no encontrado.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = PlanSerializer(plan)
        return Response(serializer.data)


class SubscripcionCreateView(APIView):
    """
    POST /suscripciones/
    Crea una suscripción para el usuario autenticado.
    Body: { "plan_id": <id>, "expiracion": "<datetime>" }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data.copy()
        data['user_id'] = request.user.pk

        plan_id = data.get('plan_id')
        plan = Plan.objects.filter(pk=plan_id).first() if plan_id else None
        campana_actual = campana_vigente()
        es_plan_promocionado = bool(plan and campana_actual and campana_actual.plan_id == plan.id)

        campana = None
        if plan and float(plan.precio) == 0 and not es_plan_promocionado:
            return Response(
                {'error': 'El plan gratis no está disponible en este momento.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if es_plan_promocionado:
            campana = campana_actual
            if not usuario_elegible_plan_gratis(request.user):
                return Response(
                    {'error': 'Ya usaste una promoción gratis anteriormente.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            data['expiracion'] = timezone.now() + timedelta(days=campana.dias_gratis)

        serializer = SubscripcionCreateSerializer(data=data)
        if serializer.is_valid():
            subscripcion = serializer.save()
            if campana:
                subscripcion.campana = campana
                subscripcion.save(update_fields=['campana'])
            return Response(
                SubscripcionSerializer(subscripcion).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class MiSubscripcionActivaView(APIView):
    """
    GET /suscripciones/mi-plan/
    Devuelve la suscripción activa del usuario logueado:
    plan, jobs restantes y fecha de expiración.
    Si no tiene suscripción activa devuelve 404.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        subscripcion = (
            Subscripcion.objects
            .filter(
                user_id=request.user,
                cancelada=False,
                expiracion__gt=timezone.now(),
            )
            .select_related('plan_id')
            .order_by('-created_at')
            .first()
        )

        if not subscripcion:
            return Response(
                {'detail': 'No tenés una suscripción activa.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = UsuarioSubscripcionActivaSerializer(subscripcion)
        return Response(serializer.data)


class CancelarSubscripcionView(APIView):
    """
    PATCH /suscripciones/<pk>/cancelar/
    Cancela la suscripción del usuario autenticado.
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        try:
            subscripcion = Subscripcion.objects.get(pk=pk, user_id=request.user)
        except Subscripcion.DoesNotExist:
            return Response({'detail': 'Suscripción no encontrada.'}, status=status.HTTP_404_NOT_FOUND)

        if subscripcion.cancelada:
            return Response({'detail': 'La suscripción ya está cancelada.'}, status=status.HTTP_400_BAD_REQUEST)

        subscripcion.cancelada = True
        subscripcion.save()
        return Response({'detail': 'Suscripción cancelada correctamente.'})


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

class AdminSubscripcionListView(APIView):
    """
    GET /admin/suscripciones/
    Lista todas las suscripciones (solo admins).
    """
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        subs = Subscripcion.objects.select_related('plan_id', 'user_id').order_by('-created_at')
        serializer = SubscripcionSerializer(subs, many=True)
        return Response(serializer.data)


# ---------------------------------------------------------------------------
# Google Play
# ---------------------------------------------------------------------------

class GooglePlaySubscribeView(APIView):
    """
    POST /suscripciones/google-play/subscribe/
    Body: { plan_id, purchase_token, product_id, package_name? }
    Verifica la compra contra Google Play y crea/actualiza la suscripción.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        plan_id = request.data.get('plan_id') or request.data.get('planId')
        purchase_token = request.data.get('purchase_token') or request.data.get('purchaseToken')
        product_id = request.data.get('product_id') or request.data.get('productId')

        missing = [
            field
            for field, value in (
                ('plan_id', plan_id),
                ('purchase_token', purchase_token),
                ('product_id', product_id),
            )
            if not value
        ]
        if missing:
            raise ValidationError(f'Faltan campos: {", ".join(missing)}')

        subscription = get_google_play_service().create_or_update_subscription(
            usuario=request.user,
            plan_id=plan_id,
            purchase_token=purchase_token,
            product_id=product_id,
        )
        return Response(
            UsuarioSubscripcionActivaSerializer(subscription).data,
            status=status.HTTP_200_OK,
        )


class GooglePlayCancelView(APIView):
    """
    DELETE /suscripciones/google-play/cancel/
    """
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        get_google_play_service().cancel_subscription(request.user)
        return Response({'detail': 'Suscripción cancelada exitosamente.'})


class GooglePlayWebhookView(APIView):
    """
    POST /suscripciones/google-play/webhook/
    Pub/Sub envía mensajes con el payload en `message.data` (base64 JSON).
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        try:
            body = request.data if isinstance(request.data, dict) else {}
            pubsub_subscription = body.get('subscription', '')
            message = body.get('message') if isinstance(body, dict) else None

            logger.info(
                '📬 [GOOGLE PLAY WEBHOOK] POST recibido content_type=%s '
                'pubsub_subscription=%s body_keys=%s',
                request.content_type,
                pubsub_subscription or '(sin subscription)',
                list(body.keys()) if body else [],
            )
            

            if not message:
                logger.warning(
                    '⚠️ [GOOGLE PLAY WEBHOOK] Body sin "message" (¿ping manual?). body=%s',
                    body,
                )
                return Response(
                    {'received': True, 'processed': False, 'reason': 'no_message'},
                    status=status.HTTP_200_OK,
                )

            message_id = message.get('messageId')
            publish_time = message.get('publishTime')
            raw_data = message.get('data')

            if not raw_data:
                logger.warning(
                    '⚠️ [GOOGLE PLAY WEBHOOK] message sin data messageId=%s',
                    message_id,
                )
                return Response(
                    {'received': True, 'processed': False, 'reason': 'empty_data'},
                    status=status.HTTP_200_OK,
                )

            decoded = base64.b64decode(raw_data).decode('utf-8')
            logger.info(
                '📬 [GOOGLE PLAY WEBHOOK] Pub/Sub messageId=%s publishTime=%s '
                'decoded_len=%s preview=%s',
                message_id,
                publish_time,
                len(decoded),
                decoded[:500] + ('…' if len(decoded) > 500 else ''),
            )

            notification_data = json.loads(decoded)
            processed = get_google_play_service().process_webhook(notification_data)

            logger.info(
                '✅ [GOOGLE PLAY WEBHOOK] Fin request messageId=%s processed=%s',
                message_id,
                processed,
            )
            return Response(
                {'received': True, 'processed': processed, 'messageId': message_id},
                status=status.HTTP_200_OK,
            )
        except APIException:
            raise
        except Exception as exc:
            logger.exception('❌ [GOOGLE PLAY WEBHOOK] Error no controlado')
            return Response(
                {'received': False, 'error': str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )


# ---------------------------------------------------------------------------
# App Store
# ---------------------------------------------------------------------------

class AppStoreSubscribeView(APIView):
    """
    POST /suscripciones/app-store/subscribe/
    Body: { plan_id, transaction_id, receipt_data }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        keys = list(request.data.keys()) if hasattr(request.data, 'keys') else []
        plan_id = request.data.get('plan_id') or request.data.get('planId')
        transaction_id = request.data.get('transaction_id') or request.data.get('transactionId')
        receipt_data = request.data.get('receipt_data') or request.data.get('receiptData')
        receipt_len = len(receipt_data) if receipt_data else 0
        receipt_preview = (str(receipt_data)[:40] + '…') if receipt_data else ''

        logger.info(
            '🍎 [APP STORE SUBSCRIBE] user_id=%s keys=%s plan_id=%r transaction_id=%r '
            'receipt_len=%s receipt_preview=%r auth=%s',
            getattr(request.user, 'id', None),
            keys,
            plan_id,
            transaction_id,
            receipt_len,
            receipt_preview,
            bool(request.user and request.user.is_authenticated),
        )

        missing = [
            field
            for field, value in (
                ('plan_id', plan_id),
                ('transaction_id', transaction_id),
            )
            if not value
        ]
        if missing:
            logger.warning(
                '🍎 [APP STORE SUBSCRIBE] 400 faltan campos=%s user_id=%s body_keys=%s',
                missing,
                getattr(request.user, 'id', None),
                keys,
            )
            raise ValidationError(f'Faltan campos: {", ".join(missing)}')

        # StoreKit Configuration File (simulador) no siempre trae receipt_data usable.
        # El service admite testing local sin recibo; sandbox/prod reales sí lo exigen.
        try:
            subscription = get_app_store_service().create_or_update_subscription(
                usuario=request.user,
                plan_id=plan_id,
                receipt_data=receipt_data or '',
                transaction_id=transaction_id,
            )
        except ValidationError as exc:
            logger.warning(
                '🍎 [APP STORE SUBSCRIBE] 400 ValidationError user_id=%s plan_id=%r '
                'transaction_id=%r receipt_len=%s detail=%s',
                getattr(request.user, 'id', None),
                plan_id,
                transaction_id,
                receipt_len,
                getattr(exc, 'detail', str(exc)),
            )
            raise
        except Exception:
            logger.exception(
                '🍎 [APP STORE SUBSCRIBE] error inesperado user_id=%s plan_id=%r transaction_id=%r',
                getattr(request.user, 'id', None),
                plan_id,
                transaction_id,
            )
            raise

        logger.info(
            '🍎 [APP STORE SUBSCRIBE] OK user_id=%s subscription_id=%s plan_id=%s',
            getattr(request.user, 'id', None),
            getattr(subscription, 'pk', None),
            plan_id,
        )
        return Response(
            UsuarioSubscripcionActivaSerializer(subscription).data,
            status=status.HTTP_200_OK,
        )


class AppStoreCancelView(APIView):
    """
    DELETE /suscripciones/app-store/cancel/
    """
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        get_app_store_service().cancel_subscription(request.user)
        return Response({'detail': 'Suscripción cancelada exitosamente.'})


class AppStoreWebhookView(APIView):
    """
    POST /suscripciones/app-store/webhook/
    Procesa Server Notifications V2 de App Store.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        try:
            get_app_store_service().process_server_notification(request.data or {})
            return Response({'received': True}, status=status.HTTP_200_OK)
        except APIException:
            raise
        except Exception as exc:
            logger.exception('❌ Error procesando webhook de App Store')
            return Response(
                {'received': False, 'error': str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

class AdminExtenderSubscripcionView(APIView):
    """
    POST /suscripciones/admin/extender/
    Extiende la suscripción activa de un usuario (solo admins).
    Body: { usuario_id, dias }
    """
    permission_classes = [IsAuthenticated, IsAdminUser]

    def post(self, request):
        usuario_id = request.data.get('usuario_id')
        dias       = int(request.data.get('dias', 30))

        if not usuario_id:
            return Response({'error': 'usuario_id requerido'}, status=status.HTTP_400_BAD_REQUEST)

        sub = (
            Subscripcion.objects
            .filter(user_id=usuario_id, cancelada=False, expiracion__gt=timezone.now())
            .order_by('-created_at')
            .first()
        )

        if not sub:
            return Response(
                {'error': 'El usuario no tiene suscripción activa'},
                status=status.HTTP_404_NOT_FOUND,
            )

        from datetime import timedelta
        sub.expiracion = sub.expiracion + timedelta(days=dias)
        sub.save(update_fields=['expiracion'])

        return Response({
            'message': f'Suscripción extendida {dias} días',
            'nueva_expiracion': sub.expiracion,
        })


class AdminAsignarSubscripcionView(APIView):
    """
    POST /suscripciones/admin/asignar/
    Asigna un plan a un usuario y crea una suscripción (solo admins).
    Body: { usuario_id, plan_id, dias, fuente }
    """
    permission_classes = [IsAuthenticated, IsAdminUser]

    def post(self, request):
        usuario_id = request.data.get('usuario_id')
        plan_id = request.data.get('plan_id')
        dias = int(request.data.get('dias', 30))
        fuente = request.data.get('fuente', 'manual')

        if not usuario_id:
            return Response({'error': 'usuario_id requerido'}, status=status.HTTP_400_BAD_REQUEST)
        if not plan_id:
            return Response({'error': 'plan_id requerido'}, status=status.HTTP_400_BAD_REQUEST)

        from usuario.models import Usuario
        try:
            usuario = Usuario.objects.get(pk=usuario_id)
        except Usuario.DoesNotExist:
            return Response({'error': 'Usuario no encontrado'}, status=status.HTTP_404_NOT_FOUND)

        try:
            plan = Plan.objects.get(pk=plan_id, activo=True)
        except Plan.DoesNotExist:
            return Response({'error': 'Plan no encontrado o inactivo'}, status=status.HTTP_404_NOT_FOUND)

        from datetime import timedelta
        expiracion = timezone.now() + timedelta(days=dias)

        # Cancelar suscripciones activas anteriores del usuario
        Subscripcion.objects.filter(
            user_id=usuario,
            cancelada=False,
            expiracion__gt=timezone.now()
        ).update(cancelada=True)

        # Crear nueva suscripción
        subscripcion = Subscripcion.objects.create(
            user_id=usuario,
            plan_id=plan,
            expiracion=expiracion,
            source=fuente,
            status=SubscripcionStatus.ACTIVE,
        )

        # Si el usuario es owner de empresa, actualizar is_owner_empresa si es necesario
        if hasattr(usuario, 'empresas_administradas') and usuario.empresas_administradas.exists():
            usuario.is_owner_empresa = True
            usuario.save(update_fields=['is_owner_empresa'])

        return Response({
            'message': f'Suscripción asignada correctamente',
            'subscripcion': SubscripcionSerializer(subscripcion).data,
        }, status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Admin: campañas de marketing
# ---------------------------------------------------------------------------

class AdminCampanaListCreateView(generics.ListCreateAPIView):
    """
    GET/POST /suscripciones/admin/campanas/
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = CampanaMarketingSerializer
    queryset = CampanaMarketing.objects.all().order_by('-fecha_inicio')


class AdminCampanaDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /suscripciones/admin/campanas/<pk>/
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = CampanaMarketingSerializer
    queryset = CampanaMarketing.objects.all()


class AdminCampanaToggleView(APIView):
    """
    PATCH /suscripciones/admin/campanas/<pk>/toggle/
    Activa/desactiva la campaña manualmente.
    """
    permission_classes = [IsAuthenticated, IsAdminUser]

    def patch(self, request, pk):
        try:
            campana = CampanaMarketing.objects.get(pk=pk)
        except CampanaMarketing.DoesNotExist:
            return Response({'error': 'Campaña no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        campana.activa = not campana.activa
        campana.save(update_fields=['activa'])
        return Response(CampanaMarketingSerializer(campana).data)


class AdminCampanaUsuariosView(generics.ListAPIView):
    """
    GET /suscripciones/admin/campanas/<pk>/usuarios/
    Usuarios que se registraron (crearon una suscripción) durante esta campaña.
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = CampanaUsuarioInscriptoSerializer

    def get_queryset(self):
        return (
            Subscripcion.objects
            .filter(campana_id=self.kwargs['pk'])
            .select_related('user_id')
            .order_by('-created_at')
        )


# ---------------------------------------------------------------------------
# Admin: planes
# ---------------------------------------------------------------------------

class AdminPlanListCreateView(generics.ListCreateAPIView):
    """
    GET/POST /suscripciones/admin/planes/
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = PlanAdminSerializer
    queryset = Plan.objects.all().order_by('precio')


class AdminPlanDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /suscripciones/admin/planes/<pk>/
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = PlanAdminSerializer
    queryset = Plan.objects.all()


class AdminTemporadaListCreateView(generics.ListCreateAPIView):
    """
    GET/POST /suscripciones/admin/temporadas/
    Temporadas (ej. Navidad) con pines de mapa / insignias especiales por plan.
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = TemporadaBadgesSerializer
    queryset = TemporadaBadges.objects.filter(is_deleted=False).prefetch_related('badges__plan')

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class AdminTemporadaDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /suscripciones/admin/temporadas/<pk>/
    DELETE es borrado lógico.
    """
    permission_classes = [IsAuthenticated, IsAdminUser]
    serializer_class = TemporadaBadgesSerializer
    queryset = TemporadaBadges.objects.filter(is_deleted=False).prefetch_related('badges__plan')

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.deleted_at = timezone.now()
        instance.activa = False
        instance.save(update_fields=['is_deleted', 'deleted_at', 'activa', 'updated_at'])


class TemporadaVigenteView(APIView):
    """GET /planes/temporada-vigente/ — nombre de la temporada activa hoy (o null)."""
    permission_classes = [AllowAny]

    def get(self, request):
        from .temporadas import temporada_vigente
        t = temporada_vigente()
        if not t:
            return Response({'temporada': None})
        return Response({'temporada': {
            'id': t.id,
            'nombre': t.nombre,
            'decoracion_buscador_url': t.decoracion_buscador_url or None,
        }})
