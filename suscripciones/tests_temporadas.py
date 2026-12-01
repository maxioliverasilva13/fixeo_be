from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from rest_framework.test import APITestCase

from suscripciones.models import Plan, TemporadaBadgePlan, TemporadaBadges
from suscripciones.serializers import PlanSerializer
from suscripciones.temporadas import (
    badge_mapa_efectivo,
    temporada_vigente,
    user_badge_efectivo,
)
from usuario.models import Usuario

PIN_BASE = 'https://cdn.test/pin_pro.png'
BADGE_BASE = 'https://cdn.test/badge_rounded_pro.png'
PIN_NAV = 'https://cdn.test/navidad/pin_pro_navidad.png'
BADGE_NAV = 'https://cdn.test/navidad/badge_rounded_pro_navidad.png'


def body(resp):
    payload = resp.json()
    if isinstance(payload, dict) and 'ok' in payload and 'data' in payload:
        return payload['data']
    return payload


def _hoy(d):
    return patch('suscripciones.temporadas._hoy', return_value=d)


class TemporadaBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.plan = Plan.objects.create(
            nombre='Pro', precio=10, duracion=timedelta(days=30),
            badge_mapa_url=PIN_BASE, user_badge_url=BADGE_BASE,
        )
        self.otro_plan = Plan.objects.create(
            nombre='Básica', precio=0, duracion=timedelta(days=30),
            badge_mapa_url='https://cdn.test/pin_basica.png',
        )

    def _temporada(self, **kw):
        datos = dict(nombre='Navidad', fecha_inicio=date(2026, 12, 1), fecha_fin=date(2026, 12, 31))
        datos.update(kw)
        t = TemporadaBadges.objects.create(**datos)
        TemporadaBadgePlan.objects.create(
            temporada=t, plan=self.plan, badge_mapa_url=PIN_NAV, user_badge_url=BADGE_NAV,
        )
        return t


class VigenciaTests(TemporadaBase):
    def test_rango_simple(self):
        t = self._temporada()
        self.assertTrue(t.vigente_en(date(2026, 12, 15)))
        self.assertFalse(t.vigente_en(date(2027, 1, 2)))
        self.assertFalse(t.vigente_en(date(2026, 11, 30)))

    def test_anual_cruzando_fin_de_anio(self):
        t = self._temporada(fecha_inicio=date(2026, 12, 15), fecha_fin=date(2027, 1, 6), repetir_anualmente=True)
        self.assertTrue(t.vigente_en(date(2030, 12, 20)))
        self.assertTrue(t.vigente_en(date(2031, 1, 3)))
        self.assertFalse(t.vigente_en(date(2031, 2, 1)))

    def test_inactiva_no_cuenta(self):
        t = self._temporada(activa=False)
        self.assertFalse(t.vigente_en(date(2026, 12, 15)))

    def test_gana_mayor_prioridad(self):
        self._temporada(nombre='Baja', prioridad=0)
        alta = self._temporada(nombre='Alta', prioridad=5)
        self.assertEqual(temporada_vigente(date(2026, 12, 10)).id, alta.id)


class ResolucionTests(TemporadaBase):
    def test_usa_imagen_de_temporada_en_fecha(self):
        self._temporada()
        with _hoy(date(2026, 12, 10)):
            self.assertEqual(badge_mapa_efectivo(self.plan.id, PIN_BASE), PIN_NAV)
            self.assertEqual(user_badge_efectivo(self.plan.id, BADGE_BASE), BADGE_NAV)

    def test_fuera_de_fecha_usa_la_del_plan(self):
        self._temporada()
        with _hoy(date(2027, 2, 1)):
            self.assertEqual(badge_mapa_efectivo(self.plan.id, PIN_BASE), PIN_BASE)

    def test_plan_sin_imagen_de_temporada_usa_la_suya(self):
        self._temporada()
        with _hoy(date(2026, 12, 10)):
            self.assertEqual(
                badge_mapa_efectivo(self.otro_plan.id, self.otro_plan.badge_mapa_url),
                self.otro_plan.badge_mapa_url,
            )

    def test_campo_vacio_en_temporada_usa_el_del_plan(self):
        t = TemporadaBadges.objects.create(nombre='Solo pin', fecha_inicio=date(2026, 12, 1), fecha_fin=date(2026, 12, 31))
        TemporadaBadgePlan.objects.create(temporada=t, plan=self.plan, badge_mapa_url=PIN_NAV)
        with _hoy(date(2026, 12, 10)):
            self.assertEqual(user_badge_efectivo(self.plan.id, BADGE_BASE), BADGE_BASE)

    def test_plan_serializer_devuelve_la_efectiva(self):
        self._temporada()
        with _hoy(date(2026, 12, 10)):
            data = PlanSerializer(self.plan).data
        self.assertEqual(data['badge_mapa_url'], PIN_NAV)
        self.assertEqual(data['user_badge_url'], BADGE_NAV)

    def test_cambios_invalidan_cache(self):
        t = self._temporada()
        with _hoy(date(2026, 12, 10)):
            self.assertEqual(badge_mapa_efectivo(self.plan.id, PIN_BASE), PIN_NAV)
            t.activa = False
            t.save()
            self.assertEqual(badge_mapa_efectivo(self.plan.id, PIN_BASE), PIN_BASE)


class AdminTemporadaApiTests(TemporadaBase):
    def setUp(self):
        super().setUp()
        self.admin = Usuario.objects.create_user(
            correo='admin@test.com', password='x', nombre='A', apellido='A', telefono='1',
            is_staff=True,
        )
        self.user = Usuario.objects.create_user(
            correo='user@test.com', password='x', nombre='U', apellido='U', telefono='2',
        )

    def test_crear_con_badges_y_editar(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.post('/api/suscripciones/admin/temporadas/', {
            'nombre': 'Navidad', 'fecha_inicio': '2026-12-15', 'fecha_fin': '2027-01-06',
            'repetir_anualmente': True, 'activa': True, 'prioridad': 1,
            'badges': [{'plan': self.plan.id, 'badge_mapa_url': PIN_NAV, 'user_badge_url': BADGE_NAV}],
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        tid = body(resp)['id']
        self.assertEqual(TemporadaBadgePlan.objects.filter(temporada_id=tid).count(), 1)

        resp = self.client.patch(f'/api/suscripciones/admin/temporadas/{tid}/', {
            'badges': [{'plan': self.otro_plan.id, 'badge_mapa_url': PIN_NAV}],
        }, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        planes = list(TemporadaBadgePlan.objects.filter(temporada_id=tid).values_list('plan_id', flat=True))
        self.assertEqual(planes, [self.otro_plan.id])

    def test_fecha_fin_anterior_invalida_si_no_es_anual(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.post('/api/suscripciones/admin/temporadas/', {
            'nombre': 'Mal', 'fecha_inicio': '2026-12-15', 'fecha_fin': '2026-12-01',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_borrado_es_logico(self):
        t = self._temporada()
        self.client.force_authenticate(self.admin)
        resp = self.client.delete(f'/api/suscripciones/admin/temporadas/{t.id}/')
        self.assertIn(resp.status_code, (200, 204))
        t.refresh_from_db()
        self.assertTrue(t.is_deleted)
        self.assertFalse(t.activa)

    def test_usuario_comun_no_accede(self):
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/suscripciones/admin/temporadas/')
        self.assertEqual(resp.status_code, 403)

    def test_temporada_vigente_publica(self):
        self._temporada(decoracion_buscador_url='https://cdn.test/navidad/guirnalda.svg')
        with _hoy(date(2026, 12, 10)):
            resp = self.client.get('/api/planes/temporada-vigente/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body(resp)['temporada']['nombre'], 'Navidad')
        self.assertEqual(
            body(resp)['temporada']['decoracion_buscador_url'],
            'https://cdn.test/navidad/guirnalda.svg',
        )

    def test_sin_temporada_vigente(self):
        self._temporada()
        with _hoy(date(2027, 3, 1)):
            resp = self.client.get('/api/planes/temporada-vigente/')
        self.assertIsNone(body(resp)['temporada'])

    def test_admin_guarda_decoracion(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.post('/api/suscripciones/admin/temporadas/', {
            'nombre': 'Navidad', 'fecha_inicio': '2026-12-15', 'fecha_fin': '2027-01-06',
            'repetir_anualmente': True,
            'decoracion_buscador_url': 'https://cdn.test/navidad/guirnalda.svg',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(body(resp)['decoracion_buscador_url'], 'https://cdn.test/navidad/guirnalda.svg')
