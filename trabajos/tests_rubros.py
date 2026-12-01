"""Rubros en alertas urgentes de producto: envío, listado, contador, respuesta,
ampliación a generalistas y registro de comercios."""
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APITestCase

from empresas.models import Empresa
from localizacion.models import Localizacion
from rol.models import Rol
from rubro.models import Rubro
from trabajos.models import AlertaProductoUrgente
from usuario.models import Usuario
from usuario_localizacion.models import UsuarioLocalizacion

# Punto de la alerta (Montevideo centro) y coordenadas cercanas / lejanas.
LAT, LNG = Decimal('-34.9000000'), Decimal('-56.1900000')
LAT_CERCA, LNG_CERCA = Decimal('-34.9050000'), Decimal('-56.1900000')   # ~0.5 km
LAT_LEJOS, LNG_LEJOS = Decimal('-34.4000000'), Decimal('-56.1900000')   # ~55 km


def body(resp):
    payload = resp.json()
    if isinstance(payload, dict) and 'ok' in payload and 'data' in payload:
        return payload['data']
    return payload


def crear_comercio(correo, nombre, rubros=(), lat=LAT_CERCA, lng=LNG_CERCA, **extra):
    user = Usuario.objects.create_user(
        correo=correo, password='x', nombre=nombre, apellido='C', telefono='1',
        is_owner_empresa=True, rango_mapa_km=Decimal('5.00'),
    )
    loc = Localizacion.objects.create(
        ubicacion='x', latitud=lat, longitud=lng, address='x',
        city='x', country='x', county='x', state='x', isPrimary=True,
    )
    UsuarioLocalizacion.objects.create(usuario=user, localizacion=loc, es_principal=True)
    empresa = Empresa.objects.create(
        nombre=nombre, ubicacion='x', descripcion='x', latitud=lat, longitud=lng,
        admin_id=user, pais='UY', vende_productos=True, **extra,
    )
    if rubros:
        empresa.rubros.set(rubros)
    return user, empresa


class RubrosAlertaBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_rubros', stdout=StringIO())
        cls.ropa = Rubro.objects.get(nombre='Ropa y calzado')
        cls.ferreteria = Rubro.objects.get(nombre='Ferretería')
        cls.almacen = Rubro.objects.get(nombre='Almacén y supermercado')
        cls.bazar = Rubro.objects.get(nombre='Bazar y regalería')

    def setUp(self):
        self.cliente = Usuario.objects.create_user(
            correo='cliente-rubros@test.com', password='x', nombre='Cli', apellido='E', telefono='9',
        )
        patcher = patch('trabajos.views_producto_urgente.notificar_usuarios_multiple')
        self.notif = patcher.start()
        self.addCleanup(patcher.stop)

    def crear_alerta(self, **extra):
        self.client.force_authenticate(self.cliente)
        payload = {
            'producto': 'remera talle M',
            'cantidad': 1,
            'latitud': float(LAT),
            'longitud': float(LNG),
            'direccion': 'Centro',
            **extra,
        }
        return self.client.post('/api/trabajos/urgente-productos/', payload, format='json')

    def notificados(self):
        if not self.notif.delay.called:
            return []
        return self.notif.delay.call_args.kwargs['usuarios_ids']


class EnvioPorRubroTests(RubrosAlertaBase):
    def test_solo_comercios_del_rubro_reciben(self):
        u_ropa, _ = crear_comercio('ropa@test.com', 'Ropa SA', [self.ropa])
        u_ferr, _ = crear_comercio('ferr@test.com', 'Ferre SA', [self.ferreteria])

        resp = self.crear_alerta(rubro_id=self.ropa.id)

        self.assertEqual(resp.status_code, 201, resp.content)
        data = body(resp)
        self.assertEqual(data['status'], 'abierta')
        self.assertEqual(data['rubro']['nombre'], 'Ropa y calzado')
        self.assertEqual(self.notificados(), [u_ropa.id])
        self.assertNotIn(u_ferr.id, self.notificados())
        kwargs = self.notif.delay.call_args.kwargs
        self.assertEqual(kwargs['titulo'], 'Alerta de Ropa y calzado')
        self.assertEqual(kwargs['mensaje'], 'remera talle M · cantidad 1')
        self.assertEqual(kwargs['data']['rubro_id'], self.ropa.id)

    def test_comercio_con_varios_rubros_se_notifica_una_vez(self):
        u, _ = crear_comercio('multi@test.com', 'Multi', [self.ropa, self.ferreteria])
        self.crear_alerta(rubro_id=self.ropa.id)
        self.assertEqual(self.notificados(), [u.id])

    def test_fuera_de_rango_no_recibe(self):
        crear_comercio('lejos@test.com', 'Lejos', [self.ropa], lat=LAT_LEJOS, lng=LNG_LEJOS)
        resp = self.crear_alerta(rubro_id=self.ropa.id)
        self.assertEqual(body(resp)['status'], 'sin_entrega')
        self.assertFalse(self.notif.delay.called)

    def test_comercio_propio_no_recibe(self):
        # El creador también es comercio de ese rubro: se excluye.
        user, _ = crear_comercio('dueno@test.com', 'Dueño', [self.ropa])
        self.client.force_authenticate(user)
        resp = self.client.post(
            '/api/trabajos/urgente-productos/',
            {'producto': 'remera', 'latitud': float(LAT), 'longitud': float(LNG),
             'rubro_id': self.ropa.id},
            format='json',
        )
        self.assertEqual(body(resp)['status'], 'sin_entrega')

    def test_rubro_inactivo_o_inexistente_es_400(self):
        Rubro.objects.filter(id=self.bazar.id).update(activo=False)
        for rid in (self.bazar.id, 999999):
            resp = self.crear_alerta(rubro_id=rid)
            self.assertEqual(resp.status_code, 400, rid)

    def test_rubro_es_obligatorio(self):
        crear_comercio('a@test.com', 'A', [self.ropa])
        resp = self.crear_alerta()
        self.assertEqual(resp.status_code, 400)
        self.assertIn('rubro_id', body(resp))
        self.assertFalse(self.notif.delay.called)

    def test_comercio_sin_rubros_no_recibe_alertas(self):
        crear_comercio('sin@test.com', 'Sin rubros')
        resp = self.crear_alerta(rubro_id=self.ropa.id)
        self.assertEqual(body(resp)['status'], 'sin_entrega')
        self.assertFalse(self.notif.delay.called)


class GeneralistasTests(RubrosAlertaBase):
    def test_incluir_generalistas_al_crear(self):
        u_ropa, _ = crear_comercio('ropa@test.com', 'Ropa SA', [self.ropa])
        u_alm, _ = crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        u_baz, _ = crear_comercio('baz@test.com', 'Bazar', [self.bazar])
        u_ferr, _ = crear_comercio('ferr@test.com', 'Ferre', [self.ferreteria])

        resp = self.crear_alerta(rubro_id=self.ropa.id, incluir_generalistas=True)

        self.assertEqual(set(self.notificados()), {u_ropa.id, u_alm.id, u_baz.id})
        self.assertNotIn(u_ferr.id, self.notificados())
        self.assertTrue(body(resp)['ampliada_a_generalistas'])

    def test_sin_comercios_ofrece_ampliar_y_ampliar_funciona(self):
        u_alm, _ = crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        resp = self.crear_alerta(rubro_id=self.ropa.id)
        data = body(resp)
        self.assertEqual(data['status'], 'sin_entrega')
        self.assertTrue(data['puede_ampliar'])
        self.assertFalse(self.notif.delay.called)

        resp = self.client.post(f'/api/trabajos/urgente-productos/{data["id"]}/ampliar/')

        self.assertEqual(resp.status_code, 200, resp.content)
        nueva = body(resp)
        self.assertEqual(nueva['status'], 'abierta')
        self.assertEqual(nueva['comercios_notificados'], 1)
        self.assertTrue(nueva['ampliada_a_generalistas'])
        self.assertEqual(self.notificados(), [u_alm.id])

    def test_sin_generalistas_cerca_no_puede_ampliar(self):
        crear_comercio('ferr@test.com', 'Ferre', [self.ferreteria])
        data = body(self.crear_alerta(rubro_id=self.ropa.id))
        self.assertEqual(data['status'], 'sin_entrega')
        self.assertFalse(data['puede_ampliar'])
        resp = self.client.post(f'/api/trabajos/urgente-productos/{data["id"]}/ampliar/')
        self.assertEqual(resp.status_code, 400)

    def test_puede_ampliar_tambien_en_retrieve(self):
        crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        data = body(self.crear_alerta(rubro_id=self.ropa.id))
        resp = self.client.get(f'/api/trabajos/urgente-productos/{data["id"]}/')
        self.assertTrue(body(resp)['puede_ampliar'])

    def test_solo_el_creador_puede_ampliar(self):
        crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        data = body(self.crear_alerta(rubro_id=self.ropa.id))
        otro = Usuario.objects.create_user(
            correo='otro@test.com', password='x', nombre='O', apellido='T', telefono='3',
        )
        self.client.force_authenticate(otro)
        resp = self.client.post(f'/api/trabajos/urgente-productos/{data["id"]}/ampliar/')
        self.assertEqual(resp.status_code, 404)

    def test_no_se_amplia_si_no_esta_sin_entrega(self):
        crear_comercio('ropa@test.com', 'Ropa SA', [self.ropa])
        crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        data = body(self.crear_alerta(rubro_id=self.ropa.id))
        self.assertEqual(data['status'], 'abierta')
        resp = self.client.post(f'/api/trabajos/urgente-productos/{data["id"]}/ampliar/')
        self.assertEqual(resp.status_code, 400)

    def test_no_se_amplia_si_expiro(self):
        crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        data = body(self.crear_alerta(rubro_id=self.ropa.id))
        AlertaProductoUrgente.objects.filter(id=data['id']).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        resp = self.client.post(f'/api/trabajos/urgente-productos/{data["id"]}/ampliar/')
        self.assertEqual(resp.status_code, 400)

    def test_generalista_ve_la_alerta_solo_si_fue_ampliada(self):
        u_alm, _ = crear_comercio('alm@test.com', 'Almacén', [self.almacen])
        data = body(self.crear_alerta(rubro_id=self.ropa.id))
        self.client.force_authenticate(u_alm)
        self.assertEqual(body(self.client.get('/api/trabajos/urgente-productos/'))['count'], 0)

        self.client.force_authenticate(self.cliente)
        self.client.post(f'/api/trabajos/urgente-productos/{data["id"]}/ampliar/')

        self.client.force_authenticate(u_alm)
        listado = body(self.client.get('/api/trabajos/urgente-productos/'))
        self.assertEqual([a['id'] for a in listado['alertas']], [data['id']])


class VisibilidadComercioTests(RubrosAlertaBase):
    """Listado, contador y respuesta usan la misma regla."""

    def setUp(self):
        super().setUp()
        self.u_ropa, self.e_ropa = crear_comercio('ropa@test.com', 'Ropa SA', [self.ropa])
        self.u_ferr, self.e_ferr = crear_comercio('ferr@test.com', 'Ferre SA', [self.ferreteria])
        self.alerta_id = body(self.crear_alerta(rubro_id=self.ropa.id))['id']

    def listado_ids(self, user):
        self.client.force_authenticate(user)
        return [a['id'] for a in body(self.client.get('/api/trabajos/urgente-productos/'))['alertas']]

    def contador(self, user):
        self.client.force_authenticate(user)
        return body(self.client.get('/api/trabajos/contador-urgentes/'))['productos_online']

    def test_comercio_del_rubro_ve_cuenta_y_responde(self):
        self.assertEqual(self.listado_ids(self.u_ropa), [self.alerta_id])
        self.assertEqual(self.contador(self.u_ropa), 1)
        with patch('trabajos.views_producto_urgente.notificar_usuario'):
            resp = self.client.post(
                f'/api/trabajos/urgente-productos/{self.alerta_id}/responder/',
                {'disponibilidad': 'disponible'},
                format='json',
            )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_comercio_de_otro_rubro_no_ve_no_cuenta_y_no_responde(self):
        self.assertEqual(self.listado_ids(self.u_ferr), [])
        self.assertEqual(self.contador(self.u_ferr), 0)
        resp = self.client.post(
            f'/api/trabajos/urgente-productos/{self.alerta_id}/responder/',
            {'disponibilidad': 'disponible'},
            format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_listado_y_contador_coinciden(self):
        crear_comercio('ropa2@test.com', 'Ropa 2', [self.ropa])
        for user in (self.u_ropa, self.u_ferr):
            self.assertEqual(len(self.listado_ids(user)), self.contador(user))

    def test_alerta_vieja_sin_rubro_es_visible_y_respondible(self):
        vieja = AlertaProductoUrgente.objects.create(
            usuario=self.cliente, producto='clavos', cantidad=1,
            localizacion=Localizacion.objects.filter(latitud=LAT).first(),
            expires_at=timezone.now() + timedelta(hours=5), status='abierta',
        )
        self.assertIn(vieja.id, self.listado_ids(self.u_ferr))
        self.assertEqual(self.contador(self.u_ferr), 1)
        with patch('trabajos.views_producto_urgente.notificar_usuario'):
            resp = self.client.post(
                f'/api/trabajos/urgente-productos/{vieja.id}/responder/',
                {'disponibilidad': 'no_disponible'},
                format='json',
            )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_comercio_sin_rubros_no_ve_alertas_con_rubro(self):
        u_sin, _ = crear_comercio('sin@test.com', 'Sin rubros')
        self.assertEqual(self.listado_ids(u_sin), [])
        self.assertEqual(self.contador(u_sin), 0)

    def test_retrieve_y_respuestas_incluyen_rubro(self):
        self.client.force_authenticate(self.u_ropa)
        data = body(self.client.get(f'/api/trabajos/urgente-productos/{self.alerta_id}/'))
        self.assertEqual(
            data['rubro'], {'id': self.ropa.id, 'nombre': 'Ropa y calzado', 'icono': 'shirt'}
        )


class RegistroConRubrosTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_rubros', stdout=StringIO())
        Rol.objects.get_or_create(nombre='profesional')
        Rol.objects.get_or_create(nombre='usuario')

    def registrar(self, correo, **extra):
        payload = {
            'nombre': 'Ven', 'apellido': 'Dedor', 'email': correo,
            'password': 'Clave-segura-12345', 'es_empresa': True, 'nombre_empresa': f'Emp {correo}',
            'vende_productos': True, 'vende_servicios': False,
            'latitude': -34.9, 'longitude': -56.19, 'direction_name': 'Centro',
            'email_verification_token': 'tok',
            **extra,
        }
        with patch('usuario.email_verification.get_valid_email_verification_challenge'), \
                patch('usuario.views.consume_email_verification_token'), \
                patch('usuario.views.reverse_geocode_country', return_value='Uruguay'), \
                patch('notificaciones.tasks.enviar_bienvenida_profesional'):
            return self.client.post('/api/usuarios/registro/', payload, format='json')

    def test_registro_guarda_rubros(self):
        ids = list(Rubro.objects.filter(nombre__in=['Ferretería', 'Mascotas']).values_list('id', flat=True))
        resp = self.registrar('v1@test.com', rubro_ids=ids)
        self.assertIn(resp.status_code, (200, 201), resp.content)
        empresa = Empresa.objects.get(admin_id__correo='v1@test.com')
        self.assertEqual({r.id for r in empresa.rubros.all()}, set(ids))

    def test_registro_valida_rubros(self):
        inactivo = Rubro.objects.get(nombre='Otros')
        inactivo.activo = False
        inactivo.save()
        once = list(Rubro.objects.filter(activo=True).values_list('id', flat=True)[:11])
        for nombre, ids in {'once': once, 'inactivo': [inactivo.id], 'inexistente': [999999]}.items():
            resp = self.registrar(f'{nombre}@test.com', rubro_ids=ids)
            self.assertEqual(resp.status_code, 400, nombre)
            self.assertIn('rubro_ids', body(resp), nombre)
        self.assertFalse(Usuario.objects.filter(correo__endswith='@test.com', nombre='Ven').exists())

    def test_vendedor_de_productos_sin_rubros_falla(self):
        resp = self.registrar('v3@test.com')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('rubro_ids', body(resp))

    def test_vendedor_solo_de_servicios_no_necesita_rubros(self):
        resp = self.registrar('v4@test.com', vende_productos=False, vende_servicios=True)
        self.assertIn(resp.status_code, (200, 201), resp.content)
