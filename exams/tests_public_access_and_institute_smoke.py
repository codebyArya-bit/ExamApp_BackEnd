from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts.database_utils import register_institute_database
from accounts.models import Institute
from exams.models import Exam
from patterns.models import ExamPattern


class PublicAccessAndInstituteSmokeTests(APITestCase):
    """Smoke, hotfix, and regression tests for institute/DB setup, exam access settings, and public share URLs."""

    def setUp(self):
        User = get_user_model()
        self.platform_owner = User.objects.create_user(
            username='platform_owner',
            email='owner@platform.test',
            password='Password123!',
            role='platform_owner',
            is_staff=True,
            is_superuser=True,
        )
        self.owner_client = APIClient()
        self.owner_client.force_authenticate(user=self.platform_owner)

    # ── Institute Creation & DB Registration ─────────────────────────────────

    def test_smoke_institute_creation_and_db_registration(self):
        """Smoke test: platform owner creates an institute + super_admin and registers its tenant DB."""
        create_url = reverse('platform-institute-create')
        payload = {
            'name': 'KIIT Smoke Campus',
            'subdomain': 'kiit-smoke',
            'contact_email': 'contact@kiitsmoke.test',
            'admin_email': 'admin@kiitsmoke.test',
            'admin_username': 'kiit_smoke_admin',
            'admin_first_name': 'Rohit',
            'admin_last_name': 'Admin',
            'admin_password': 'StrongPassword123!',
        }
        res = self.owner_client.post(create_url, payload, format='json')
        self.assertEqual(res.status_code, 201, res.data)

        inst = Institute.objects.get(subdomain='kiit-smoke')
        self.assertTrue(inst.is_verified)
        self.assertIsNotNone(inst.created_by)
        self.assertEqual(inst.created_by.email, 'admin@kiitsmoke.test')
        self.assertEqual(inst.created_by.role, 'super_admin')

        # Default DB when db_name is empty
        self.assertEqual(register_institute_database(inst), 'default')

        # Dynamic tenant DB registration when db_name is configured
        inst.db_name = 'tenant_kiit_smoke_db'
        inst.db_host = '127.0.0.1'
        inst.db_port = '5432'
        inst.save(update_fields=['db_name', 'db_host', 'db_port'])
        try:
            db_key = register_institute_database(inst)
            self.assertEqual(db_key, 'tenant_kiit_smoke_db')
            self.assertIn('tenant_kiit_smoke_db', settings.DATABASES)
            self.assertEqual(settings.DATABASES['tenant_kiit_smoke_db']['NAME'], 'tenant_kiit_smoke_db')
            self.assertEqual(settings.DATABASES['tenant_kiit_smoke_db']['HOST'], '127.0.0.1')
        finally:
            settings.DATABASES.pop('tenant_kiit_smoke_db', None)

    def test_regression_duplicate_institute_or_admin_rejected_atomically(self):
        """Regression: duplicate institute name or admin email returns 400 with no partial records."""
        Institute.objects.create(name='Existing Campus', subdomain='existing')
        create_url = reverse('platform-institute-create')
        res = self.owner_client.post(
            create_url,
            {
                'name': 'Existing Campus',
                'subdomain': 'new-sub',
                'contact_email': 'c@new.test',
                'admin_email': 'newadmin@new.test',
                'admin_username': 'newadmin',
                'admin_first_name': 'New',
                'admin_last_name': 'Admin',
                'admin_password': 'StrongPassword123!',
            },
            format='json',
        )
        self.assertEqual(res.status_code, 400)
        self.assertFalse(get_user_model().objects.filter(email='newadmin@new.test').exists())

    # ── Advanced Settings, Access Settings & Public Share URL Smoke/Hotfix ───

    @override_settings(FRONTEND_URL='https://exams.dashoapp.com/', DEBUG=False)
    def test_smoke_and_hotfix_access_settings_and_public_share_url(self):
        """Smoke + hotfix test: save advanced/access settings, configure public share URL, and access via token."""
        inst = Institute.objects.create(name='Share Smoke Campus', subdomain='sharesmoke')
        admin = get_user_model().objects.create_user(
            username='share_smoke_admin',
            email='sharesmoke@inst.test',
            password='Password123!',
            role='super_admin',
            institute=inst,
            is_staff=True,
        )
        pattern = ExamPattern.objects.create(
            name='Smoke Pattern',
            institute=inst,
            created_by=admin,
            total_questions=5,
            total_duration=30,
            total_marks=20,
        )
        now = timezone.now()
        exam = Exam.objects.create(
            title='Public Access Smoke Exam',
            duration_minutes=30,
            status='published',
            is_public=False,
            institute=inst,
            created_by=admin,
            pattern=pattern,
            start_date=now - timedelta(hours=1),
            end_date=now + timedelta(hours=2),
        )

        admin_client = APIClient()
        admin_client.force_authenticate(user=admin)

        # 1. Save advanced security & access settings via ExamDetailView PATCH
        exam_detail_url = reverse('exam-detail', args=[exam.pk])
        patch_res = admin_client.patch(
            exam_detail_url,
            {
                'is_public': True,
                'max_attempts': 2,
                'allow_tab_switching': False,
                'disable_copy_paste': True,
                'disable_right_click': True,
                'require_fullscreen': True,
                'enable_webcam_proctoring': True,
            },
            format='json',
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        exam.refresh_from_db()
        self.assertTrue(exam.is_public)
        self.assertEqual(exam.max_attempts, 2)
        self.assertTrue(exam.disable_copy_paste)
        self.assertTrue(exam.require_fullscreen)
        self.assertTrue(exam.enable_webcam_proctoring)

        # 2. Configure Public Access Link & test string 'false' hotfix for allow_multiple_devices
        link_url = reverse('public-exam-link-details', args=[exam.pk])
        future_expiry = (now + timedelta(days=1)).isoformat()
        link_res = admin_client.post(
            link_url,
            {
                'expires_at': future_expiry,
                'allowed_ips': ['127.0.0.1', '192.168.1.0/24'],
                'allow_multiple_devices': 'false',
                'regenerate_token': True,
            },
            format='json',
        )
        self.assertEqual(link_res.status_code, 200, link_res.data)
        exam.refresh_from_db()
        new_token = str(exam.public_access_token)
        self.assertFalse(link_res.data['allow_multiple_devices'])
        self.assertEqual(link_res.data['allowed_ips'], ['127.0.0.1', '192.168.1.0/24'])
        self.assertEqual(
            link_res.data['share_url'],
            f'https://sharesmoke.exams.dashoapp.com/public-exam/{new_token}',
        )

        # 3. Anonymous candidate fetches public exam details via share token
        anon = APIClient()
        details_url = reverse('public-exam-details', args=[new_token])
        details_res = anon.get(details_url)
        self.assertEqual(details_res.status_code, 200, details_res.data)
        self.assertEqual(details_res.data['exam_id'], exam.pk)
        self.assertFalse(details_res.data['public_allow_multiple_devices'])
        self.assertTrue(details_res.data['enable_webcam_proctoring'])

        # 4. Anonymous candidate registers via public_exam_access from allowed IP
        access_url = reverse('public-exam-access')
        access_res = anon.post(
            access_url,
            {
                'token': new_token,
                'first_name': 'Smoke',
                'last_name': 'Candidate',
                'email': 'smoke.candidate@example.test',
                'phone': '9876543210',
                'student_id': 'SMOKE001',
            },
            format='json',
            REMOTE_ADDR='127.0.0.1',
        )
        self.assertEqual(access_res.status_code, 200, access_res.data)
        self.assertIn('access_token', access_res.data)
        self.assertIn('refresh_token', access_res.data)

    def test_regression_public_link_rejects_invalid_expiry_expired_token_and_non_public(self):
        """Regression: invalid expiry returns 400; expired or non-public exam returns 403."""
        inst = Institute.objects.create(name='Reg Campus', subdomain='regcampus')
        admin = get_user_model().objects.create_user(
            username='reg_admin', email='reg@inst.test', password='Password123!',
            role='super_admin', institute=inst, is_staff=True,
        )
        pattern = ExamPattern.objects.create(
            name='Reg Pattern', institute=inst, created_by=admin,
            total_questions=2, total_duration=30, total_marks=8,
        )
        now = timezone.now()
        exam = Exam.objects.create(
            title='Reg Exam', duration_minutes=30, status='published', is_public=True,
            institute=inst, created_by=admin, pattern=pattern,
            start_date=now - timedelta(hours=1), end_date=now + timedelta(hours=1),
        )
        admin_client = APIClient()
        admin_client.force_authenticate(user=admin)

        link_url = reverse('public-exam-link-details', args=[exam.pk])
        bad_res = admin_client.post(link_url, {'expires_at': 'not-a-date'}, format='json')
        self.assertEqual(bad_res.status_code, 400)

        # Expired link -> 403 on public details
        exam.public_token_expires_at = now - timedelta(minutes=5)
        exam.save(update_fields=['public_token_expires_at'])
        anon = APIClient()
        details_url = reverse('public-exam-details', args=[str(exam.public_access_token)])
        self.assertEqual(anon.get(details_url).status_code, 403)

        # Non-public exam -> 403 on public details
        exam.public_token_expires_at = None
        exam.is_public = False
        exam.save(update_fields=['public_token_expires_at', 'is_public'])
        self.assertEqual(anon.get(details_url).status_code, 403)
