from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle, UserRateThrottle

from accounts.models import Institute
from exams.models import Exam
from patterns.models import ExamPattern


class _DummyScopedView:
    def __init__(self, scope):
        self.throttle_scope = scope


class ThrottleCapacityTests(APITestCase):
    """Smoke and regression tests for increased DRF throttle limits."""

    def setUp(self):
        cache.clear()
        self.inst = Institute.objects.create(name='Throttle Inst', subdomain='throttle')
        self.admin = get_user_model().objects.create_user(
            username='throttle_admin',
            email='throttle_admin@inst.test',
            password='Password123!',
            role='super_admin',
            institute=self.inst,
        )
        self.pattern = ExamPattern.objects.create(
            name='Throttle Pattern',
            institute=self.inst,
            created_by=self.admin,
            total_questions=2,
            total_duration=30,
            total_marks=8,
        )
        now = timezone.now()
        self.exam = Exam.objects.create(
            title='Throttle Exam',
            duration_minutes=30,
            status='published',
            is_public=True,
            institute=self.inst,
            created_by=self.admin,
            pattern=self.pattern,
            start_date=now - timedelta(hours=1),
            end_date=now + timedelta(hours=1),
        )

    def tearDown(self):
        cache.clear()

    def test_regression_configured_throttle_rates_match_target(self):
        """Regression: DRF throttle rates match increased capacity and untouched security limits."""
        rates = settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
        self.assertEqual(rates['anon'], '10000/minute')
        self.assertEqual(rates['user'], '10000/minute')
        self.assertEqual(rates['login'], '1000/minute')
        self.assertEqual(rates['public_access'], '10000/minute')
        self.assertEqual(rates['password_reset'], '5/minute')
        self.assertEqual(rates['bulk_extract'], '20/hour')

        self.assertEqual(AnonRateThrottle().parse_rate(rates['anon']), (10000, 60))
        self.assertEqual(UserRateThrottle().parse_rate(rates['user']), (10000, 60))

        scoped = ScopedRateThrottle()
        self.assertEqual(scoped.parse_rate(rates['login']), (1000, 60))
        self.assertEqual(scoped.parse_rate(rates['public_access']), (10000, 60))
        self.assertEqual(scoped.parse_rate(rates['password_reset']), (5, 60))
        self.assertEqual(scoped.parse_rate(rates['bulk_extract']), (20, 3600))

    def test_smoke_public_access_and_login_exceed_old_limits_without_429(self):
        """Smoke test: >60 public_access requests and >10 login requests succeed without 429."""
        anon = APIClient()
        public_url = reverse('public-exam-details', args=[str(self.exam.public_access_token)])
        for i in range(75):
            res = anon.get(public_url, REMOTE_ADDR='10.0.0.50')
            self.assertEqual(res.status_code, 200, f'public_access throttled at request {i + 1}: {res.status_code}')

        login_url = reverse('user-login')
        for i in range(25):
            res = anon.post(
                login_url,
                {'email': 'nonexistent@inst.test', 'password': 'wrong'},
                format='json',
                REMOTE_ADDR='10.0.0.51',
            )
            self.assertNotEqual(res.status_code, 429, f'login throttled at request {i + 1}')

    def test_regression_password_reset_still_throttled_at_5_per_minute(self):
        """Regression: password_reset stays tightened (Anon+User throttles hit 5/min on 3rd anon request)."""
        anon = APIClient()
        reset_url = reverse('forgot-password')
        for i in range(2):
            res = anon.post(reset_url, {'email': 'nobody@inst.test'}, format='json', REMOTE_ADDR='10.0.0.52')
            self.assertNotEqual(res.status_code, 429, f'password_reset throttled too early at {i + 1}')

        third = anon.post(reset_url, {'email': 'nobody@inst.test'}, format='json', REMOTE_ADDR='10.0.0.52')
        self.assertEqual(third.status_code, 429)
