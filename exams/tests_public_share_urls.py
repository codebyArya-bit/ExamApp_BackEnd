from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Institute
from exams.models import Exam
from exams.serializers import ExamCreateSerializer, ExamSerializer
from patterns.models import ExamPattern


class PublicShareURLTests(APITestCase):
    def setUp(self):
        institute = Institute.objects.create(name="Display Name", subdomain="vishaka")
        self.admin = get_user_model().objects.create_user(
            username="share-admin", email="share-admin@example.test",
            institute=institute, role="super_admin",
        )
        pattern = ExamPattern.objects.create(name="Share", institute=institute, created_by=self.admin, total_questions=2, total_duration=60, total_marks=8)
        now = timezone.now()
        self.exam = Exam.objects.create(
            title="Share URL exam", duration_minutes=60, status="published", is_public=True, institute=institute, created_by=self.admin, pattern=pattern,
            start_date=now - timedelta(hours=1), end_date=now + timedelta(hours=1),
        )
        self.token = str(self.exam.public_access_token)
        self.url = reverse("public-exam-link-details", args=[self.exam.pk])
        self.client.force_authenticate(self.admin)

    def assert_links(self, origin):
        self.exam.refresh_from_db()
        expected = f"{origin}/public-exam/{self.token}"
        for serializer in (ExamSerializer, ExamCreateSerializer):
            self.assertEqual(serializer(self.exam).data["share_url"], expected)
        for method in (self.client.get, self.client.post):
            response = method(self.url)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["share_url"], expected)
            self.assertEqual(response.data["token"], self.token)
        self.exam.refresh_from_db()
        self.assertEqual(str(self.exam.public_access_token), self.token)

    @override_settings(FRONTEND_URL="http://localhost:5173/", DEBUG=True)
    def test_local_uses_owner_slug_and_frontend_port(self):
        self.assert_links("http://vishaka.localhost:5173")

    @override_settings(FRONTEND_URL="https://exams.dashoapp.com/", DEBUG=False)
    def test_production_uses_owner_slug_on_root_portal(self):
        self.assert_links("https://vishaka.exams.dashoapp.com")

    @override_settings(FRONTEND_URL="https://exams.dashoapp.com/")
    def test_missing_or_inactive_slug_uses_configured_root(self):
        institute = self.exam.institute
        Institute.objects.filter(pk=institute.pk).update(is_active=False)
        self.assert_links("https://exams.dashoapp.com")
        Institute.objects.filter(pk=institute.pk).update(is_active=True, subdomain=None)
        self.assert_links("https://exams.dashoapp.com")

    @override_settings(FRONTEND_URL="https://exams.dashoapp.com/")
    def test_unregistered_slug_uses_root(self):
        Institute.objects.filter(pk=self.exam.institute_id).update(subdomain="reserved.invalid")
        self.exam.refresh_from_db()
        self.assert_links("https://exams.dashoapp.com")

    @override_settings(FRONTEND_URL="https://exams.dashoapp.com/")
    def test_request_host_cannot_supply_slug_or_grant_access(self):
        other = Institute.objects.create(name="Other", subdomain="other-campus")
        response = self.client.get(self.url, HTTP_HOST="other-campus.exams.dashoapp.com")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["share_url"], f"https://vishaka.exams.dashoapp.com/public-exam/{self.token}")
        outsider = get_user_model().objects.create_user(
            username="other-admin", email="other-admin@example.test", institute=other, role="super_admin",
        )
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)


