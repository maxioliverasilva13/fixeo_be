from io import StringIO
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from empresas.models import Empresa
from rubro.models import Rubro
from rubro.utils import sugerir_rubros
from usuario.models import Usuario


def body(resp):
    """El middleware envuelve las respuestas en {ok, message, data}."""
    payload = resp.json()
    if isinstance(payload, dict) and 'ok' in payload and 'data' in payload:
        return payload['data']
    return payload


def _usuario(correo, **extra):
    return Usuario.objects.create_user(
        correo=correo, password='x', nombre='N', apellido='A', telefono='1', **extra
    )


def _empresa(admin, nombre, rubros=(), vende_productos=True):
    empresa = Empresa.objects.create(
        nombre=nombre,
        ubicacion='Montevideo',
        descripcion='x',
        latitud=Decimal('-34.9000000'),
        longitud=Decimal('-56.1000000'),
        admin_id=admin,
        pais='UY',
        vende_productos=vende_productos,
    )
    if rubros:
        empresa.rubros.set(rubros)
    return empresa


class SeedYSugerirTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_rubros', stdout=StringIO())

    def test_seed_es_idempotente(self):
        total = Rubro.objects.count()
        call_command('seed_rubros', stdout=StringIO())
        self.assertEqual(Rubro.objects.count(), total)
        self.assertEqual(total, 21)

    def test_seed_no_pisa_orden_ni_activo(self):
        ropa = Rubro.objects.get(nombre='Ropa y calzado')
        ropa.orden = 99
        ropa.activo = False
        ropa.save()
        call_command('seed_rubros', stdout=StringIO())
        ropa.refresh_from_db()
        self.assertEqual(ropa.orden, 99)
        self.assertFalse(ropa.activo)

    def test_sugerir_remera_talle_m_ropa_primero(self):
        res = sugerir_rubros('remera talle M')
        self.assertEqual(res[0]['nombre'], 'Ropa y calzado')

    def test_sugerir_plural_y_tildes(self):
        self.assertEqual(sugerir_rubros('Zapatillas')[0]['nombre'], 'Ropa y calzado')
        self.assertEqual(sugerir_rubros('Pañales')[0]['nombre'], 'Farmacia y perfumería')

    def test_sugerir_maximo_tres(self):
        self.assertLessEqual(len(sugerir_rubros('cable pintura remera notebook')), 3)

    def test_endpoint_sugerir_texto_vacio(self):
        resp = self.client.get('/api/rubros/sugerir/', {'texto': ''})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body(resp), [])

    def test_endpoint_sugerir(self):
        resp = self.client.get('/api/rubros/sugerir/', {'texto': 'remera talle M'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body(resp)[0]['nombre'], 'Ropa y calzado')

    def test_listado_publico_solo_activos_y_ordenados(self):
        Rubro.objects.filter(nombre='Otros').update(activo=False)
        resp = self.client.get('/api/rubros/')
        self.assertEqual(resp.status_code, 200)
        nombres = [r['nombre'] for r in body(resp)]
        self.assertNotIn('Otros', nombres)
        self.assertEqual(nombres[0], 'Ropa y calzado')
        self.assertEqual(
            set(body(resp)[0].keys()), {'id', 'nombre', 'descripcion', 'icono', 'es_generalista'}
        )


class AdminRubroTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_rubros', stdout=StringIO())

    def setUp(self):
        self.admin = _usuario('admin-rubros@test.com', is_staff=True)
        self.comun = _usuario('comun-rubros@test.com')

    def test_usuario_comun_no_accede(self):
        self.client.force_authenticate(self.comun)
        self.assertEqual(self.client.get('/api/rubros/admin/').status_code, 403)
        self.assertEqual(
            self.client.post('/api/rubros/admin/', {'nombre': 'Nuevo'}, format='json').status_code,
            403,
        )
        self.assertEqual(self.client.patch('/api/rubros/admin/orden/', [], format='json').status_code, 403)

    def test_anonimo_no_accede(self):
        self.assertIn(self.client.get('/api/rubros/admin/').status_code, (401, 403))

    def test_crud_y_cantidad_comercios(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.post(
            '/api/rubros/admin/',
            {
                'nombre': 'Libros usados',
                'descripcion': 'Novelas',
                'icono': 'book-open',
                'palabras_clave': ['novela', 'Novela', ' cuento '],
                'es_generalista': False,
            },
            format='json',
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(body(resp)['palabras_clave'], ['novela', 'cuento'])
        rubro_id = body(resp)['id']

        _empresa(_usuario('vend1@test.com'), 'Vend 1', rubros=[Rubro.objects.get(id=rubro_id)])
        lista = body(self.client.get('/api/rubros/admin/'))
        item = next(r for r in lista if r['id'] == rubro_id)
        self.assertEqual(item['cantidad_comercios'], 1)
        self.assertIn('activo', item)

        resp = self.client.patch(
            f'/api/rubros/admin/{rubro_id}/', {'activo': False}, format='json'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Rubro.objects.get(id=rubro_id).activo)

    def test_nombre_duplicado(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.post('/api/rubros/admin/', {'nombre': 'ferretería'}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_no_se_puede_borrar_rubro_en_uso(self):
        self.client.force_authenticate(self.admin)
        rubro = Rubro.objects.get(nombre='Ferretería')
        _empresa(_usuario('vend2@test.com'), 'Vend 2', rubros=[rubro])
        resp = self.client.delete(f'/api/rubros/admin/{rubro.id}/')
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(Rubro.objects.filter(id=rubro.id).exists())

    def test_se_puede_borrar_rubro_sin_uso(self):
        self.client.force_authenticate(self.admin)
        rubro = Rubro.objects.get(nombre='Otros')
        resp = self.client.delete(f'/api/rubros/admin/{rubro.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Rubro.all_objects.filter(id=rubro.id).exists())

    def test_reordenar(self):
        self.client.force_authenticate(self.admin)
        a = Rubro.objects.get(nombre='Ferretería')
        b = Rubro.objects.get(nombre='Mascotas')
        resp = self.client.patch(
            '/api/rubros/admin/orden/',
            [{'id': a.id, 'orden': 500}, {'id': b.id, 'orden': 0}],
            format='json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        nombres = [r['nombre'] for r in body(self.client.get('/api/rubros/admin/'))]
        self.assertEqual(nombres[0], 'Mascotas')
        self.assertEqual(nombres[-1], 'Ferretería')

    def test_reordenar_id_inexistente(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.patch(
            '/api/rubros/admin/orden/', [{'id': 999999, 'orden': 1}], format='json'
        )
        self.assertEqual(resp.status_code, 400)


class MisRubrosTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_rubros', stdout=StringIO())

    def setUp(self):
        self.user = _usuario('dueno-rubros@test.com', is_owner_empresa=True)
        self.empresa = _empresa(self.user, 'Comercio R')
        self.client.force_authenticate(self.user)

    def _ids(self, *nombres):
        return list(Rubro.objects.filter(nombre__in=nombres).values_list('id', flat=True))

    def test_guardar_y_leer(self):
        ids = self._ids('Ferretería', 'Mascotas')
        resp = self.client.put('/api/empresas/mis-rubros/', {'rubro_ids': ids}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual({r['id'] for r in body(resp)['rubros']}, set(ids))
        self.assertEqual(self.empresa.rubros.count(), 2)
        self.assertEqual(len(body(self.client.get('/api/empresas/mis-rubros/'))['rubros']), 2)

    def test_validaciones(self):
        inactivo = Rubro.objects.get(nombre='Otros')
        inactivo.activo = False
        inactivo.save()
        cuatro = list(Rubro.objects.filter(activo=True).values_list('id', flat=True)[:11])
        casos = {
            'vacio': [],
            'once': cuatro,
            'inactivo': [inactivo.id],
            'inexistente': [999999],
        }
        for nombre, ids in casos.items():
            resp = self.client.put('/api/empresas/mis-rubros/', {'rubro_ids': ids}, format='json')
            self.assertEqual(resp.status_code, 400, nombre)
            self.assertIn('rubro_ids', body(resp), nombre)

    def test_repetidos_cuentan_una_vez(self):
        rid = self._ids('Ferretería')[0]
        resp = self.client.put(
            '/api/empresas/mis-rubros/', {'rubro_ids': [rid, rid, rid, rid]}, format='json'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.empresa.rubros.count(), 1)

    def test_conserva_rubros_si_deja_de_vender_productos(self):
        self.client.put(
            '/api/empresas/mis-rubros/', {'rubro_ids': self._ids('Ferretería')}, format='json'
        )
        self.empresa.vende_productos = False
        self.empresa.save()
        self.assertEqual(self.empresa.rubros.count(), 1)

    def test_aparece_en_empresa_del_usuario(self):
        self.client.put(
            '/api/empresas/mis-rubros/', {'rubro_ids': self._ids('Ferretería')}, format='json'
        )
        from empresas.serializers import EmpresaSerializer

        data = EmpresaSerializer(self.empresa).data
        self.assertEqual([r['nombre'] for r in data['rubros']], ['Ferretería'])
        self.assertEqual(set(data['rubros'][0].keys()), {'id', 'nombre', 'icono'})

    def test_sin_empresa(self):
        self.client.force_authenticate(_usuario('sin-empresa@test.com'))
        self.assertEqual(self.client.get('/api/empresas/mis-rubros/').status_code, 404)
