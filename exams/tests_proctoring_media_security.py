import shutil
import tempfile
from base64 import b64encode
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient, APITestCase

from accounts.models import Institute
from exams.models import ExamProctoring, ExamViolation, ProctoringSnapshot, ProctoringVideoClip
from exams.test_timed_submission import TimedSubmissionFixture


class ProctoringMediaAndSecurityTests(TimedSubmissionFixture, APITestCase):
    """Unit, regression, security, and smoke tests for single-candidate video & audio proctoring."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix='proctoring_media_test_')
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=['enable_webcam_proctoring'])
        self.upload_clip_url = reverse('upload-proctoring-clip')
        self.snapshot_url = reverse('upload-snapshot', args=[self.attempt.pk])
        self.violation_url = reverse('log-violation', args=[self.attempt.pk])
        self.unified_url = reverse('get-unified-violations', args=[self.attempt.pk])
        self.snapshots_list_url = reverse('get-proctoring-snapshots', args=[self.attempt.pk])

        User = get_user_model()
        self.other_student = User.objects.create_user(
            username='other_stu', email='other_stu@inst.com', password='Password123!',
            role='student', institute=self.attempt.exam.institute,
        )
        self.other_inst = Institute.objects.create(name='Other Proctoring Institute')
        self.other_admin = User.objects.create_user(
            username='other_adm', email='other_adm@other.com', password='Password123!',
            role='admin', institute=self.other_inst, is_staff=True,
        )

    def _valid_png_b64(self):
        buf = BytesIO()
        Image.new('RGB', (8, 8), color=(10, 20, 30)).save(buf, format='PNG')
        return b64encode(buf.getvalue()).decode()

    def _valid_webm_clip(self, name='clip.webm', content=b'webm-video-audio-bytes', content_type='video/webm'):
        return SimpleUploadedFile(name, content, content_type=content_type)

    # ── Unit Tests: Video/Audio Clip Upload ──────────────────────────────────

    def test_unit_upload_clip_validation_and_success(self):
        # Missing fields -> 400
        res = self.client.post(self.upload_clip_url, {}, format='multipart')
        self.assertEqual(res.status_code, 400)

        # Non-existent attempt -> 404 (not 500)
        res = self.client.post(
            self.upload_clip_url,
            {'attempt_id': 999999, 'video_clip': self._valid_webm_clip()},
            format='multipart',
        )
        self.assertEqual(res.status_code, 404)

        # Empty file -> 400
        res = self.client.post(
            self.upload_clip_url,
            {'attempt_id': self.attempt.pk, 'video_clip': self._valid_webm_clip(content=b'')},
            format='multipart',
        )
        self.assertEqual(res.status_code, 400)

        # Unsupported content type -> 400
        res = self.client.post(
            self.upload_clip_url,
            {
                'attempt_id': self.attempt.pk,
                'video_clip': SimpleUploadedFile('evil.exe', b'MZ', content_type='application/x-msdownload'),
            },
            format='multipart',
        )
        self.assertEqual(res.status_code, 400)

        # Valid video+audio clip -> 201
        res = self.client.post(
            self.upload_clip_url,
            {
                'attempt_id': self.attempt.pk,
                'video_clip': self._valid_webm_clip(),
                'duration_seconds': '30',
                'has_audio': 'true',
            },
            format='multipart',
        )
        self.assertEqual(res.status_code, 201, res.data)
        clip = ProctoringVideoClip.objects.get(pk=res.data['clip_id'])
        self.assertEqual(clip.duration_seconds, 30)
        self.assertTrue(clip.metadata.get('has_audio'))

    # ── Unit Tests: Audio Capture Violations ─────────────────────────────────

    def test_unit_audio_violations_logged_without_disqualification(self):
        self.attempt.max_violations_allowed = 1
        self.attempt.save(update_fields=['max_violations_allowed'])

        for audio_event in ('audio_noise', 'audio_voice_detected'):
            res = self.client.post(
                self.violation_url,
                {'violation_type': audio_event, 'metadata': {'db': -18, 'duration_ms': 2100}},
                format='json',
            )
            self.assertEqual(res.status_code, 200, res.data)
            self.assertFalse(res.data['auto_disqualified'])
            self.assertEqual(res.data['violation_count'], 0)

        self.assertEqual(
            ExamViolation.objects.filter(
                attempt=self.attempt,
                violation_type__in=['audio_noise', 'audio_voice_detected'],
            ).count(),
            2,
        )

    # ── Security & Isolation Tests ───────────────────────────────────────────

    def test_security_unauthenticated_and_cross_tenant_blocked(self):
        anon = APIClient()
        self.assertEqual(anon.post(self.snapshot_url, {}, format='json').status_code, 401)
        self.assertEqual(anon.post(self.upload_clip_url, {}, format='multipart').status_code, 401)
        self.assertEqual(anon.post(self.violation_url, {}, format='json').status_code, 401)
        self.assertEqual(anon.get(self.unified_url).status_code, 401)

        # Another student cannot upload clips/snapshots or view violations
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_student)
        self.assertEqual(
            other_client.post(
                self.upload_clip_url,
                {'attempt_id': self.attempt.pk, 'video_clip': self._valid_webm_clip()},
                format='multipart',
            ).status_code,
            403,
        )
        self.assertEqual(
            other_client.post(self.snapshot_url, {'image_data': self._valid_png_b64()}, format='json').status_code,
            404,
        )
        self.assertEqual(other_client.get(self.snapshots_list_url).status_code, 403)
        self.assertEqual(other_client.get(self.unified_url).status_code, 404)

        # Staff from another institute cannot view this institute's snapshots or unified violations
        cross_admin = APIClient()
        cross_admin.force_authenticate(user=self.other_admin)
        self.assertEqual(cross_admin.get(self.snapshots_list_url).status_code, 403)
        self.assertEqual(cross_admin.get(self.unified_url).status_code, 404)

    # ── Regression Tests ─────────────────────────────────────────────────────

    def test_regression_clip_blocked_when_webcam_disabled_or_submitted(self):
        self.attempt.exam.enable_webcam_proctoring = False
        self.attempt.exam.save(update_fields=['enable_webcam_proctoring'])
        res = self.client.post(
            self.upload_clip_url,
            {'attempt_id': self.attempt.pk, 'video_clip': self._valid_webm_clip()},
            format='multipart',
        )
        self.assertEqual(res.status_code, 400)

        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=['enable_webcam_proctoring'])
        self.assertEqual(self.submit_latest_answer().status_code, 200)
        res = self.client.post(
            self.upload_clip_url,
            {'attempt_id': self.attempt.pk, 'video_clip': self._valid_webm_clip()},
            format='multipart',
        )
        self.assertEqual(res.status_code, 400)

    def test_regression_corrupt_snapshot_logs_operational_incident(self):
        res = self.client.post(self.snapshot_url, {'image_data': 'not-valid-base64'}, format='json')
        self.assertEqual(res.status_code, 400)
        proctoring = ExamProctoring.objects.get(attempt=self.attempt)
        self.assertEqual(proctoring.incidents[-1]['event_type'], 'snapshot_failed')
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.violations_count, 0)

    # ── Smoke Test: Single Candidate Video + Audio Capture End-to-End ────────

    @patch('exams.views.proctoring_analyzer.analyze_snapshot')
    def test_smoke_single_candidate_video_and_audio_capture(self, analyze_mock):
        """Smoke test: single candidate captures video snapshot, audio alert, and video+audio clip, then admin reviews."""
        analyze_mock.return_value = {'success': True, 'violations': [], 'faces_detected': 1}

        # 1. Video snapshot capture
        snap_res = self.client.post(
            self.snapshot_url,
            {'image_data': self._valid_png_b64(), 'metadata': {'capture_type': 'scheduled'}},
            format='json',
        )
        self.assertEqual(snap_res.status_code, 201, snap_res.data)
        self.assertTrue(snap_res.data['analysis_completed'])

        # 2. Audio capture event
        audio_res = self.client.post(
            self.violation_url,
            {'violation_type': 'audio_voice_detected', 'metadata': {'level': 72}},
            format='json',
        )
        self.assertEqual(audio_res.status_code, 200, audio_res.data)

        # 3. Combined video+audio clip upload
        clip_res = self.client.post(
            self.upload_clip_url,
            {
                'attempt_id': self.attempt.pk,
                'video_clip': self._valid_webm_clip(name='candidate_av.webm'),
                'duration_seconds': '30',
                'has_audio': 'true',
            },
            format='multipart',
        )
        self.assertEqual(clip_res.status_code, 201, clip_res.data)

        # 4. Staff review via unified violations & snapshots endpoints
        User = get_user_model()
        staff = User.objects.create_user(
            username='inst_staff', email='inst_staff@inst.com', password='Password123!',
            role='admin', institute=self.attempt.exam.institute, is_staff=True,
        )
        staff_client = APIClient()
        staff_client.force_authenticate(user=staff)

        unified_res = staff_client.get(self.unified_url)
        self.assertEqual(unified_res.status_code, 200, unified_res.data)
        self.assertEqual(unified_res.data['total_violations'], 1)
        self.assertEqual(unified_res.data['violations'][0]['type'], 'audio_voice_detected')
        self.assertEqual(len(unified_res.data['video_clips']), 1)
        self.assertTrue(unified_res.data['video_clips'][0]['metadata']['has_audio'])

        snaps_res = staff_client.get(self.snapshots_list_url)
        self.assertEqual(snaps_res.status_code, 200, snaps_res.data)
        self.assertEqual(len(snaps_res.data['snapshots']), 1)
