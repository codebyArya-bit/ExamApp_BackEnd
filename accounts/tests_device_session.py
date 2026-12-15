from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from accounts.models import DeviceSession, Institute

User = get_user_model()


class DeviceSessionCollisionRegressionTests(APITestCase):
    def setUp(self):
        self.inst = Institute.objects.create(name="Lab Inst", domain="labinst.local")
        self.student_a = User.objects.create_user(
            username="lab_a", email="lab_a@example.com", password="Password123!",
            role="student", institute=self.inst, is_verified=True,
        )
        self.student_b = User.objects.create_user(
            username="lab_b", email="lab_b@example.com", password="Password123!",
            role="student", institute=self.inst, is_verified=True,
        )
        self.login_url = "/api/auth/login/"
        self.profile_url = "/api/auth/profile/"

    def test_two_users_with_identical_browser_fingerprint_keep_separate_sessions(self):
        """Regression: Student B logging in from an identical lab PC must not kick Student A out."""
        shared_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"

        client_a = APIClient()
        res_a = client_a.post(
            self.login_url,
            {"email": self.student_a.email, "password": "Password123!"},
            format="json",
            HTTP_USER_AGENT=shared_ua,
        )
        self.assertEqual(res_a.status_code, 200, res_a.data)
        token_a = res_a.data["tokens"]["access"]

        client_b = APIClient()
        res_b = client_b.post(
            self.login_url,
            {"email": self.student_b.email, "password": "Password123!"},
            format="json",
            HTTP_USER_AGENT=shared_ua,
        )
        self.assertEqual(res_b.status_code, 200, res_b.data)
        token_b = res_b.data["tokens"]["access"]

        # Both students must remain authenticated (no 401 DEVICE_SESSION_INVALID)
        prof_a = client_a.get(
            self.profile_url, HTTP_AUTHORIZATION=f"Bearer {token_a}", HTTP_USER_AGENT=shared_ua
        )
        prof_b = client_b.get(
            self.profile_url, HTTP_AUTHORIZATION=f"Bearer {token_b}", HTTP_USER_AGENT=shared_ua
        )
        self.assertEqual(prof_a.status_code, 200, prof_a.content)
        self.assertEqual(prof_b.status_code, 200, prof_b.content)
        self.assertEqual(
            DeviceSession.objects.filter(user__in=[self.student_a, self.student_b], is_active=True).count(),
            2,
        )

    def test_same_user_logging_in_on_second_device_invalidates_first_session(self):
        """Single-device enforcement per user remains intact."""
        client_1 = APIClient()
        res_1 = client_1.post(
            self.login_url,
            {"email": self.student_a.email, "password": "Password123!"},
            format="json",
            HTTP_USER_AGENT="DeviceOne/1.0",
        )
        self.assertEqual(res_1.status_code, 200)
        token_1 = res_1.data["tokens"]["access"]

        client_2 = APIClient()
        # Without force_logout, second device is blocked with 409 Conflict
        res_conflict = client_2.post(
            self.login_url,
            {"email": self.student_a.email, "password": "Password123!"},
            format="json",
            HTTP_USER_AGENT="DeviceTwo/2.0",
        )
        self.assertEqual(res_conflict.status_code, 409)

        # With force_login=True, second device succeeds and invalidates the first session
        res_2 = client_2.post(
            self.login_url,
            {"email": self.student_a.email, "password": "Password123!", "force_login": True},
            format="json",
            HTTP_USER_AGENT="DeviceTwo/2.0",
        )
        self.assertEqual(res_2.status_code, 200)
        token_2 = res_2.data["tokens"]["access"]

        # First device must now be rejected with 401 DEVICE_SESSION_INVALID
        prof_1 = client_1.get(
            self.profile_url, HTTP_AUTHORIZATION=f"Bearer {token_1}", HTTP_USER_AGENT="DeviceOne/1.0"
        )
        self.assertEqual(prof_1.status_code, 401)
        self.assertEqual(prof_1.json().get("error_code"), "DEVICE_SESSION_INVALID")

        # Second device remains valid
        prof_2 = client_2.get(
            self.profile_url, HTTP_AUTHORIZATION=f"Bearer {token_2}", HTTP_USER_AGENT="DeviceTwo/2.0"
        )
        self.assertEqual(prof_2.status_code, 200)
