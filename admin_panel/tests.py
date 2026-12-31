"""CheckNumber.ai balance on the Admin Dashboard."""
from decimal import Decimal
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from verifier import checknumber
from verifier.models import VerifyJob

User = get_user_model()


@override_settings(CHECKNUMBER_API_KEY='k', CHECKNUMBER_LOW_BALANCE=5)
class CheckNumberBalanceTests(TestCase):
    def setUp(self):
        self.url = reverse('admin_panel:checknumber_balance')

    def login(self, role):
        user = User.objects.create_user(email=f'{role}@example.com', password='x', role=role)
        self.client.force_login(user)
        return user

    def test_admin_sees_balance_and_low_flag(self):
        self.login('admin')
        for amount, expected in (('1234.5', {'balance': '1,234.50', 'low': False}), ('4.99', {'balance': '4.99', 'low': True})):
            with mock.patch('verifier.checknumber.balance', return_value=Decimal(amount)):
                self.assertEqual(self.client.get(self.url).json(), expected)

    def test_only_full_admins(self):
        with mock.patch('verifier.checknumber.balance') as call:
            self.assertEqual(self.client.get(self.url).status_code, 302)
            for role in ('client', 'sub_admin'):
                self.login(role)
                self.assertEqual(self.client.get(self.url).status_code, 302)
            self.assertNotContains(self.client.get(reverse('admin_panel:home')), 'CheckNumber.ai')
        call.assert_not_called()

    def test_provider_problems_do_not_leak_details(self):
        self.login('admin')
        bad = requests.Response()
        bad.status_code, bad._content = 200, b'{"error": "secret detail"}'
        for effect in ({'side_effect': requests.ConnectionError('secret')}, {'return_value': bad}):
            with mock.patch('verifier.checknumber.requests.request', **effect):
                res = self.client.get(self.url)
            self.assertEqual(res.status_code, 502)
            self.assertNotContains(res, 'secret', status_code=502)

    def test_dashboard_never_waits_for_provider(self):
        user = self.login('admin')
        VerifyJob.objects.create(user=user, service='whatsapp', filename='a.csv', provider_cost=Decimal('1.25'))
        with mock.patch('verifier.checknumber.requests.request') as call:
            self.assertContains(self.client.get(reverse('admin_panel:home')), '$1.25')
        call.assert_not_called()

    @override_settings(CHECKNUMBER_API_KEY='')
    def test_not_connected(self):
        self.login('admin')
        self.assertContains(self.client.get(reverse('admin_panel:home')), 'Not connected')
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertFalse(checknumber.enabled())
