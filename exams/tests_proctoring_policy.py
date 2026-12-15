from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connections
from django.test import skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from accounts.models import Institute
from exams.models import ExamAttempt, ExamProctoring, ExamResult, ProctoringSnapshot
from exams.test_timed_submission import TimedSubmissionFixture

class ProctoringTests(TimedSubmissionFixture, APITestCase):
    def report(self, event="tab_switch", **data):
        return self.client.post(
            reverse("log-violation", args=[self.attempt.pk]),
            {"violation_type": event, **data}, format="json",
        )

    def incident(self, event, **data):
        return self.client.post(
            reverse("log-proctoring-incident", args=[self.attempt.pk]),
            {"event_type": event, "severity": "high", **data}, format="json",
        )

    def test_allowed_focus_events_do_not_count(self):
        self.attempt.exam.allow_tab_switching = True
        self.attempt.exam.save(update_fields=["allow_tab_switching"])
        self.assertEqual(self.report().data["violation_count"], 0)
        self.assertEqual(self.incident("window_blur").data["violation_count"], 0)
        self.assertEqual(self.report("keyboard_shortcut", metadata={"keyCombo": "Ctrl+Tab"}).data["violation_count"], 0)

    def test_focus_reports_share_a_penalty(self):
        self.assertEqual(self.report().data["violation_count"], 1)
        self.assertEqual(self.incident("tab_hidden").data["violation_count"], 1)
        self.assertEqual(self.report("window_blur").data["violation_count"], 1)

    def test_camera_failures_are_operational(self):
        for event in ("camera_error", "camera_denied", "snapshot_failed"):
            self.assertEqual(self.incident(event).data["violation_count"], 0)
        self.assertEqual(len(ExamProctoring.objects.get(attempt=self.attempt).incidents), 3)

    def test_threshold_finalizes_autosaved_answers(self):
        self.attempt.max_violations_allowed = 1
        self.attempt.save(update_fields=["max_violations_allowed"])
        self.autosave_initial_answer()
        response = self.report()
        self.assertTrue(response.data["auto_disqualified"])
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, "disqualified")
        self.assertEqual(ExamResult.objects.get(attempt=self.attempt).answers, self.attempt.answers)
        self.assertEqual(self.report().status_code, 400)
        replay = self.submit_latest_answer()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data["attempt"]["status"], "disqualified")
        self.assertEqual(self.assert_saved_and_visible("4")["marks_obtained"], 0)

    def test_failed_finalization_rolls_back_violation_and_attempt(self):
        self.attempt.max_violations_allowed = 1
        self.attempt.save(update_fields=["max_violations_allowed"])
        self.autosave_initial_answer()
        self.client.raise_request_exception = False
        with patch("exams.evaluation_service.EvaluationService.evaluate_attempt", side_effect=RuntimeError):
            self.assertEqual(self.report().status_code, 500)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, "in_progress")
        self.assertEqual(self.attempt.violations_count, 0)
        self.assertFalse(self.attempt.violations.exists())
        self.assertFalse(ExamResult.objects.filter(attempt=self.attempt).exists())
        self.assertTrue(self.report().data["auto_disqualified"])

    def test_manual_submission_ignores_client_disqualification(self):
        response = self.client.post(
            self.submit_url,
            {"attempt_id": self.attempt.pk, "answers": self.answers("80"),
             "is_disqualified": True}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["attempt"]["status"], "submitted")
        self.assertEqual(self.assert_saved_and_visible("80")["marks_obtained"], 4)


    def snapshot(self, **overrides):
        image = BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        return self.client.post(
            reverse("upload-snapshot", args=[self.attempt.pk]),
            {"image_data": b64encode(image.getvalue()).decode(), **overrides}, format="json",
        )

    def test_legacy_route_and_delayed_identified_retry(self):
        self.assertEqual(self.report().data["violation_count"], 1)
        payload = {"event_type": "tab_hidden", "event_id": "legacy-focus"}
        url = reverse("record-proctoring-event", args=[self.attempt.pk])
        self.assertEqual(self.client.post(url, payload, format="json").data["violations_detected"], 0)
        self.attempt.violations.update(timestamp=timezone.now() - timedelta(seconds=10))
        self.assertEqual(self.incident("window_blur", event_id="legacy-focus").data["violation_count"], 1)
        self.assertEqual(self.report(event_id="second-focus").data["violation_count"], 2)

    def test_expired_attempt_is_scored_before_proctoring(self):
        self.autosave_initial_answer()
        ExamAttempt.objects.filter(pk=self.attempt.pk).update(started_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(self.incident("tab_hidden").status_code, 400)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, "auto_submitted")
        self.assertEqual(self.attempt.violations_count, 0)
        self.assertEqual(self.assert_saved_and_visible("4")["marks_obtained"], 0)

    def test_snapshot_requires_webcam_and_active_attempt(self):
        self.assertEqual(self.snapshot().status_code, 400)
        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=["enable_webcam_proctoring"])
        self.assertEqual(self.submit_latest_answer().status_code, 200)
        self.assertEqual(self.snapshot().status_code, 400)
        self.assertEqual(self.incident("camera_error").status_code, 400)
        self.assertFalse(ProctoringSnapshot.objects.exists())

    @patch("exams.views.proctoring_analyzer.analyze_snapshot")
    def test_snapshot_evidence_counts_once_and_scores_saved_answers(self, analyze):
        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=["enable_webcam_proctoring"])
        self.attempt.answers = self.answers("80")
        self.attempt.max_violations_allowed = 2
        self.attempt.save(update_fields=["answers", "max_violations_allowed"])
        self.assertEqual(self.report("no_face").data["violation_count"], 0)
        analyze.return_value = {"success": True, "violations": [{"type": "multiple_faces"}, {"type": "gaze_left"}]}
        response = self.snapshot()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["violations_count"], 1)
        self.assertFalse(response.data["auto_disqualified"])
        duplicate = self.snapshot()
        self.assertEqual(duplicate.data["id"], response.data["id"])
        self.assertEqual(duplicate.data["violations_count"], 1)
        analyze.assert_called_once()
        self.assertTrue(self.report().data["auto_disqualified"])
        self.assertEqual(self.assert_saved_and_visible("80")["marks_obtained"], 4)

    @patch("exams.views.proctoring_analyzer.analyze_snapshot")
    def test_snapshot_threshold_commits_disqualification(self, analyze):
        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=["enable_webcam_proctoring"])
        self.attempt.max_violations_allowed = 1
        self.attempt.save(update_fields=["max_violations_allowed"])
        self.autosave_initial_answer()
        analyze.return_value = {"success": True, "violations": [{"type": "no_face"}]}
        response = self.snapshot()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["auto_disqualified"])
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, "disqualified")
        self.assertEqual(self.snapshot().status_code, 400)
        autosave = reverse("auto-save-answers", args=[self.attempt.pk])
        self.assertEqual(self.client.post(autosave, {"answers": self.answers("80")}, format="json").status_code, 400)
        self.assertEqual(self.assert_saved_and_visible("4")["marks_obtained"], 0)

    @patch("exams.views.proctoring_analyzer.analyze_snapshot")
    def test_invalid_upload_and_failed_analysis_are_operational(self, analyze):
        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=["enable_webcam_proctoring"])
        self.assertEqual(self.snapshot(image_data="invalid").status_code, 400)
        analyze.return_value = {"success": False, "violations": [{"type": "no_face"}]}
        response = self.snapshot()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["violations_count"], 0)
        self.assertFalse(response.data["has_violations"])
        self.assertEqual(
            [item["details"]["stage"] for item in ExamProctoring.objects.get(attempt=self.attempt).incidents],
            ["decode", "analysis"],
        )

    def test_student_and_tenant_isolation(self):
        self.attempt.exam.enable_webcam_proctoring = True
        self.attempt.exam.save(update_fields=["enable_webcam_proctoring"])
        users = get_user_model().objects
        other_institute = Institute.objects.create(name="Other Proctoring Institute")
        for role, institute in (("student", self.student.institute), ("admin", other_institute)):
            user = users.create_user(username=f"other-{role}", email=f"{role}@other.test", role=role, institute=institute)
            self.client.force_authenticate(user=user)
            self.assertEqual(self.report().status_code, 404)
            self.assertEqual(self.incident("tab_hidden").status_code, 404)
            self.assertEqual(self.snapshot().status_code, 404)
            self.assertEqual(self.client.get(f"/api/exams/attempts/{self.attempt.pk}/violations/history/").status_code, 404)
        self.assertFalse(self.attempt.violations.exists())
        self.assertFalse(ProctoringSnapshot.objects.exists())

    def test_public_registration_and_start_retry_keep_one_timer(self):
        cache.clear()
        exam = self.attempt.exam
        exam.status = "published"
        exam.visibility_scope = "centers"
        exam.is_public = True
        exam.require_fullscreen = False
        exam.enable_webcam_proctoring = True
        exam.max_attempts = 1
        exam.save()
        token = exam.public_access_token
        public_client = APIClient()
        details = public_client.get(reverse("public-exam-details", args=[token]))
        self.assertEqual(details.status_code, 200, details.data)
        self.assertFalse(details.data["require_fullscreen"])
        self.assertTrue(details.data["enable_webcam_proctoring"])
        registrations = reverse("public-exam-access")

        def register():
            response = public_client.post(registrations, {
                "token": str(token), "first_name": "Public", "last_name": "Guest", "email": "guest@example.test",
            }, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertFalse(response.data["exam"]["require_fullscreen"])
            return response.data

        guest = register()
        self.assertFalse(ExamAttempt.objects.filter(exam=exam, student_id=guest["user"]["id"]).exists())
        start = reverse("start-exam")

        def begin(credentials):
            return public_client.post(
                start, {"exam_id": exam.pk}, format="json",
                HTTP_AUTHORIZATION=f"Bearer {credentials['access_token']}",
            )

        first = begin(guest)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data["attempt"]["fullscreen_required"], False)
        for credentials in (guest, register()):
            resumed = begin(credentials)
            self.assertEqual(resumed.status_code, 200, resumed.data)
            for key in ("id", "started_at", "attempt_number"):
                self.assertEqual(first.data["attempt"][key], resumed.data["attempt"][key])
        self.assertEqual(ExamAttempt.objects.filter(exam=exam, student_id=guest["user"]["id"]).count(), 1)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentProctoringTests(TimedSubmissionFixture, APITransactionTestCase):
    def run_concurrently(self, calls):
        barrier = Barrier(len(calls), timeout=10)

        def call(args):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=self.student)
                barrier.wait()
                response = client.post(*args, format="json")
                return response.status_code, response.data
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(calls)) as workers:
            return list(workers.map(call, calls))

    def test_concurrent_cross_route_reports_apply_one_penalty(self):
        log_url = reverse("log-violation", args=[self.attempt.pk])
        incident_url = reverse("log-proctoring-incident", args=[self.attempt.pk])
        results = self.run_concurrently([
            (log_url, {"violation_type": "window_blur", "event_id": "one-action"}),
            (incident_url, {"event_type": "tab_hidden", "event_id": "one-action"}),
        ])
        self.assertEqual([code for code, _ in results], [200, 200], results)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.violations_count, 1)
        self.assertEqual(self.attempt.violations.count(), 1)

    def test_concurrent_submission_and_disqualification_share_final_result(self):
        self.attempt.max_violations_allowed = 1
        self.attempt.answers = self.answers("4")
        self.attempt.save(update_fields=["max_violations_allowed", "answers"])
        log_url = reverse("log-violation", args=[self.attempt.pk])
        report, submit = self.run_concurrently([
            (log_url, {"violation_type": "tab_switch"}),
            (self.submit_url, {"attempt_id": self.attempt.pk, "answers": self.answers("80")}),
        ])
        self.assertEqual(submit[0], 200, (report, submit))
        self.assertIn(report[0], (200, 400), (report, submit))
        self.assertEqual(submit[1]["attempt"]["status"], "disqualified" if report[0] == 200 else "submitted")
        self.attempt.refresh_from_db()
        expected = "4" if report[0] == 200 else "80"
        self.assertEqual(self.attempt.status, "disqualified" if report[0] == 200 else "submitted")
        self.assertEqual(ExamResult.objects.get(attempt=self.attempt).answers, self.answers(expected))

    def test_concurrent_starts_return_the_same_attempt(self):
        self.attempt.delete()
        call = (reverse("start-exam"), {"exam_id": self.attempt.exam_id})
        results = self.run_concurrently([call, call])
        self.assertEqual(sorted(code for code, _ in results), [200, 201], results)
        self.assertEqual(results[0][1]["attempt"]["id"], results[1][1]["attempt"]["id"])
        self.assertEqual(results[0][1]["attempt"]["started_at"], results[1][1]["attempt"]["started_at"])


class RightClickAndSubmitRegressionTests(TimedSubmissionFixture, APITestCase):
    def test_right_click_violation_logged_without_webcam_proctoring_and_readable_by_admin(self):
        exam = self.attempt.exam
        exam.enable_webcam_proctoring = False
        exam.disable_right_click = True
        exam.save(update_fields=["enable_webcam_proctoring", "disable_right_click"])

        resp = self.client.post(
            reverse("log-violation", args=[self.attempt.pk]),
            {"violation_type": "right_click", "event_id": "rc-1"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.data["violation_logged"])
        self.assertEqual(resp.data["violation_count"], 1)

        admin_client = APIClient()
        admin_client.force_authenticate(user=exam.created_by)
        exam_violations = admin_client.get(reverse("get-violations", args=[exam.pk]))
        self.assertEqual(exam_violations.status_code, 200, exam_violations.data)
        self.assertEqual(exam_violations.data["total_violations"], 1)
        self.assertEqual(exam_violations.data["violations"][0]["violation_type"], "right_click")

        unified = self.client.get(reverse("get-unified-violations", args=[self.attempt.pk]))
        self.assertEqual(unified.status_code, 200, unified.data)
        self.assertEqual(unified.data["total_violations"], 1)
        self.assertEqual(unified.data["violations"][0]["type"], "right_click")

    def test_right_click_ignored_when_disable_right_click_is_false(self):
        exam = self.attempt.exam
        exam.disable_right_click = False
        exam.save(update_fields=["disable_right_click"])

        resp = self.client.post(
            reverse("log-violation", args=[self.attempt.pk]),
            {"violation_type": "right_click", "event_id": "rc-off"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(resp.data["violation_logged"])
        self.assertEqual(resp.data["violation_count"], 0)

    def test_submit_exam_caps_section_questions_to_configured_pattern_range(self):
        from patterns.models import ExamPattern, PatternSection
        from questions.models import Question

        exam = self.attempt.exam
        pattern = ExamPattern.objects.create(
            name="Capped Pattern",
            institute=exam.institute,
            created_by=exam.created_by,
            total_questions=2,
            total_duration=30,
            total_marks=8,
        )
        section = PatternSection.objects.create(
            pattern=pattern,
            name="PHY",
            subject="Physics",
            question_type="single_mcq",
            start_question=1,
            end_question=2,
            marks_per_question=4,
            min_questions_to_attempt=2,
        )
        exam.pattern = pattern
        exam.save(update_fields=["pattern"])

        # Attach 4 questions to a 2-question section (mirrors PDF over-import)
        Question.objects.filter(exam=exam).delete()
        answers = {}
        for idx in range(1, 5):
            q = Question.objects.create(
                exam=exam,
                institute=exam.institute,
                created_by=exam.created_by,
                pattern_section_id=section.id,
                subject="Physics",
                question_type="single_mcq",
                question_text=f"Q{idx}",
                options=["A", "B", "C", "D"],
                correct_answer="A",
                marks=4,
                question_number=idx,
            )
            answers[str(q.pk)] = {"question_id": q.pk, "answer": "A"}

        resp = self.client.post(
            self.submit_url,
            {"attempt_id": self.attempt.pk, "answers": answers},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["evaluation_result"]["final_score"], 8.0)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, "submitted")

    def test_submit_exam_returns_400_on_scoring_integrity_error(self):
        from exams.evaluation_service import ScoringIntegrityError

        with patch(
            "exams.evaluation_service.EvaluationService.evaluate_attempt",
            side_effect=ScoringIntegrityError("Section 'PHY' score 52.0 exceeds configured max 20.0"),
        ):
            resp = self.client.post(
                self.submit_url,
                {"attempt_id": self.attempt.pk, "answers": self.answers("4")},
                format="json",
            )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data.get("code"), "scoring_integrity_error")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, "in_progress")


