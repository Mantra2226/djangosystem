import re
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver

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
