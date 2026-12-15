import os
import tempfile
import unittest
import uuid
from datetime import timedelta

from django.apps import apps as django_apps
from django.db import connections
from django.utils import timezone

from accounts.models import Institute, User
from exams.evaluation_service import EvaluationService
from exams.models import Exam, ExamAttempt, QuestionEvaluation
from patterns.models import ExamPattern
from questions.models import Question


def _create_all_tables(alias):
    conn = connections[alias]
    with conn.schema_editor() as editor:
        for app_config in django_apps.get_app_configs():
            for model in app_config.get_models():
                editor.create_model(model)


class EvaluationServiceRegressionAndSmokeTests(unittest.TestCase):
    """Regression and smoke tests for objective auto-evaluation and blank-key safety."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig_databases = connections.databases.copy()
        db_cfg = {
            **cls._orig_databases.get('default', {}),
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.path.join(cls._tmp.name, 'eval_test.sqlite3'),
        }
        connections.databases['default'] = db_cfg
        connections.settings['default'] = db_cfg
        connections.close_all()
        try:
            del connections['default']
        except Exception:
            pass
        _create_all_tables('default')

    @classmethod
    def tearDownClass(cls):
        connections.close_all()
        connections.databases.clear()
        connections.databases.update(cls._orig_databases)
        cls._tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        suffix = uuid.uuid4().hex[:8]
        self.inst = Institute.objects.create(name=f'Eval Inst {suffix}')
        self.admin = User.objects.create_user(
            username=f'eval_admin_{suffix}', email=f'eval_admin_{suffix}@inst.com', password='Password123!',
            role='super_admin', institute=self.inst
        )
        self.student = User.objects.create_user(
            username=f'eval_student_{suffix}', email=f'eval_student_{suffix}@inst.com', password='Password123!',
            role='student', institute=self.inst
        )
        now = timezone.now()
        self.pattern = ExamPattern.objects.create(
            name=f'Eval Pattern {suffix}', institute_id=self.inst.id, created_by_id=self.admin.id,
            total_questions=10, total_marks=40, total_duration=60
        )
        self.exam = Exam.objects.create(
            title=f'Eval Exam {suffix}', institute_id=self.inst.id, created_by_id=self.admin.id,
            pattern=self.pattern, start_date=now - timedelta(hours=1),
            end_date=now + timedelta(hours=1), duration_minutes=60
        )
        self.attempt = ExamAttempt.objects.create(
            exam=self.exam, student_id=self.student.id, attempt_number=1,
            status='submitted', submitted_at=now
        )

    def _make_question(self, number, q_type, correct_answer, marks=4, negative=1):
        return Question.objects.create(
            exam=self.exam,
            institute_id=self.inst.id,
            question_number=number,
            question_text=f'Q{number} ({q_type})',
            question_type=q_type,
            correct_answer=correct_answer,
            marks=marks,
            negative_marks=negative,
            subject='Physics',
            created_by_id=self.admin.id,
        )

    def test_regression_blank_key_and_unanswered_never_award_marks(self):
        """Regression: blank answer keys or unanswered responses must not be marked correct."""
        blank_cases = [
            ('single_mcq', '', ''),
            ('single_mcq', '', 'A'),
            ('multiple_mcq', '', ''),
            ('multiple_mcq', '', 'A|B'),
            ('multiple_mcq', '[]', ''),
            ('true_false', '', ''),
            ('true_false', '', 'false'),
            ('true_false', '', 'true'),
            ('numerical', '', ''),
            ('numerical', '', '42'),
            ('fill_blank', '', ''),
            ('fill_blank', '', 'newton'),
        ]
        svc = EvaluationService(self.attempt)

        for idx, (q_type, key, student_ans) in enumerate(blank_cases, start=1):
            q = self._make_question(idx, q_type, key)
            res = svc._auto_evaluate_question(
                QuestionEvaluation.objects.create(
                    attempt=self.attempt,
                    question=q,
                    question_number=idx,
                    student_answer=student_ans,
                    is_answered=bool(student_ans.strip()),
                    max_marks=q.marks,
                ),
                q,
                student_ans,
            )
            self.assertFalse(res['is_correct'], f'Expected is_correct=False for {q_type} key={key!r} ans={student_ans!r}')
            self.assertEqual(res['marks_obtained'], 0, f'Expected 0 marks for {q_type} key={key!r} ans={student_ans!r}')
            if not student_ans.strip():
                self.assertEqual(res['feedback'], 'Not attempted.')
            else:
                self.assertIn('answer key', res['feedback'].lower())

    def test_smoke_evaluate_attempt_mixed_question_types(self):
        """Smoke test: end-to-end evaluate_attempt across all objective types."""
        q1 = self._make_question(1, 'single_mcq', 'C', marks=4, negative=1)
        q2 = self._make_question(2, 'single_mcq', '', marks=4, negative=1)  # blank key + unanswered
        q3 = self._make_question(3, 'multiple_mcq', 'A|C', marks=4, negative=1)
        q4 = self._make_question(4, 'true_false', 'true', marks=4, negative=1)
        q5 = self._make_question(5, 'numerical', '42', marks=4, negative=1)
        q6 = self._make_question(6, 'numerical', '', marks=4, negative=1)  # blank numerical key + answered
        q7 = self._make_question(7, 'fill_blank', 'joule', marks=4, negative=1)
        q8 = self._make_question(8, 'single_mcq', 'B', marks=4, negative=1)  # wrong answer -> -1

        svc = EvaluationService(self.attempt)
        summary = svc.evaluate_attempt({
            str(q1.id): 'C',      # +4
            # q2 omitted          # 0 (Not attempted)
            str(q3.id): 'c|a',    # +4
            str(q4.id): 'True',   # +4
            str(q5.id): '42.0',   # +4
            str(q6.id): '15',     # 0 (Invalid numerical answer key)
            str(q7.id): 'JOULE',  # +4
            str(q8.id): 'A',      # -1
        })

        self.assertEqual(summary['auto_evaluated'], 8)
        self.assertEqual(summary['final_score'], 19.0)

        q2_eval = QuestionEvaluation.objects.get(attempt=self.attempt, question=q2)
        self.assertFalse(q2_eval.is_answered)
        self.assertFalse(q2_eval.is_correct)
        self.assertEqual(float(q2_eval.marks_obtained), 0.0)
        self.assertEqual(q2_eval.evaluation_notes, 'Not attempted.')

        q6_eval = QuestionEvaluation.objects.get(attempt=self.attempt, question=q6)
        self.assertTrue(q6_eval.is_answered)
        self.assertFalse(q6_eval.is_correct)
        self.assertEqual(float(q6_eval.marks_obtained), 0.0)
        self.assertEqual(q6_eval.evaluation_notes, 'Invalid numerical answer key')
