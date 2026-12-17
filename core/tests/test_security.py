from decimal import Decimal
import re
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse

from core.models import ProductionOrder, ProductionOrderItem
from core.tests.factories import FinishedProductFactory, RawProductFactory

PUBLIC_PREFIXES = ('/login/', '/accounts/login/', '/admin/login/', '/admin/logout/', '/static/')


def iter_routes(patterns, prefix=''):
    for p in patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLResolver):
            yield from iter_routes(p.url_patterns, route)
        elif isinstance(p, URLPattern):
            yield route


def concrete(route):
    route = re.sub(r'<int:\w+>', '1', route)
    route = re.sub(r'<(?:str|slug|path):\w+>', 'x', route)
    return route if route.startswith('/') else '/' + route


class AnonymousAccessTest(TestCase):
    def test_every_route_rejects_anonymous_users(self):
        for route in iter_routes(get_resolver().url_patterns):
            if '^' in route or '(' in route:  # regex routes: review by hand
                continue
            path = concrete(route)
            if path.startswith(PUBLIC_PREFIXES):
                continue
            for method in ('get', 'post'):
                resp = getattr(self.client, method)(path)
                rejected = resp.status_code in (403, 404, 405) or (
                    resp.status_code == 302 and 'login' in resp['Location']
                )
                self.assertTrue(rejected, f'{method.upper()} {path} returned {resp.status_code}')


class AuthenticatedLandingPagesTest(TestCase):
    def test_authenticated_home_and_index_render_cleanly(self):
        user = get_user_model().objects.create_user(username='__landing_user__', password='pw')
        self.client.force_login(user)

        for path in ('/', '/index/'):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f'GET {path} returned {resp.status_code}')


class ResolveRoutesMethodAndCSRFTest(TestCase):
    """SEC-01 to SEC-03: Resolve routes reject GET (405) and enforce CSRF checks (403)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.superuser = User.objects.create_superuser(
            username='__sec_superuser__',
            email='sec@erp-test.local',
            password='pw',
        )
        cls.prod_order = ProductionOrder.objects.create(
            product=FinishedProductFactory(),
            quantity=Decimal('10.00'),
            status='AWAITING_RESOLUTION',
        )
        cls.raw_material = RawProductFactory()
        cls.item = ProductionOrderItem.objects.create(
            production_order=cls.prod_order,
            raw_material=cls.raw_material,
            planned_quantity=Decimal('10.00'),
            shortage_quantity=Decimal('5.00'),
        )
        cls.resolve_urls = [
            reverse('mrp_resolve_action'),
            reverse('admin:core_productionorder_resolve_downscale', args=[cls.prod_order.pk, cls.item.pk]),
            reverse('admin:core_productionorder_resolve_override', args=[cls.prod_order.pk, cls.item.pk]),
            reverse('admin:core_productionorder_resolve_build_child', args=[cls.prod_order.pk, cls.item.pk]),
        ]

    def test_get_on_resolve_routes_returns_405(self):
        self.client.force_login(self.superuser)
        for url in self.resolve_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 405, f'GET {url} returned {resp.status_code}')

    def test_post_without_csrf_token_returns_403(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.superuser)
        payload = {
            'production_order_id': self.prod_order.pk,
            'component_id': self.raw_material.pk,
            'shortfall_qty': '5.00',
            'resolution_action': 'DOWNSCALE',
        }
        for url in self.resolve_urls:
            resp = csrf_client.post(url, data=payload)
            self.assertEqual(resp.status_code, 403, f'POST without CSRF to {url} returned {resp.status_code}')


class ResolveRoutesPermissionTest(TestCase):
    """SEC-07: Authenticated user without permission receives 403 on all resolve views."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.unprivileged_staff = User.objects.create_user(
            username='__sec_staff_no_perm__',
            password='pw',
            is_staff=True,
        )
        cls.prod_order = ProductionOrder.objects.create(
            product=FinishedProductFactory(),
            quantity=Decimal('10.00'),
            status='AWAITING_RESOLUTION',
        )
        cls.raw_material = RawProductFactory()
        cls.item = ProductionOrderItem.objects.create(
            production_order=cls.prod_order,
            raw_material=cls.raw_material,
            planned_quantity=Decimal('10.00'),
            shortage_quantity=Decimal('5.00'),
        )
        cls.resolve_urls = [
            reverse('mrp_resolve_action'),
            reverse('admin:core_productionorder_resolve_downscale', args=[cls.prod_order.pk, cls.item.pk]),
            reverse('admin:core_productionorder_resolve_override', args=[cls.prod_order.pk, cls.item.pk]),
            reverse('admin:core_productionorder_resolve_build_child', args=[cls.prod_order.pk, cls.item.pk]),
        ]

    def test_authenticated_user_without_permission_receives_403_on_resolve_views(self):
        self.client.force_login(self.unprivileged_staff)
        payload = {
            'production_order_id': self.prod_order.pk,
            'component_id': self.raw_material.pk,
            'shortfall_qty': '5.00',
            'resolution_action': 'DOWNSCALE',
        }
        for url in self.resolve_urls:
            resp = self.client.post(url, data=payload)
            self.assertEqual(resp.status_code, 403, f'POST without perm to {url} returned {resp.status_code}')
