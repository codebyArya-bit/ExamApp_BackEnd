from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts.models import Institute
from exams.models import Exam
from patterns.models import ExamPattern
from questions.models import AnswerExtractionJob, ExtractedAnswer, Question
from questions.services import answer_key_extractor as ake
from questions.services import paper_extraction as pe


class SmartQuestionAndAnswerExtractionTests(APITestCase):
    """Hotfix, regression, and smoke tests for smart question & answer-key extraction."""

    def setUp(self):
        User = get_user_model()
        self.inst = Institute.objects.create(name='Extract Inst', subdomain='extract')
        self.other_inst = Institute.objects.create(name='Other Extract Inst', subdomain='otherextract')
        self.admin = User.objects.create_user(
            username='ext_admin', email='ext_admin@inst.test', password='Password123!',
            role='super_admin', institute=self.inst, is_staff=True,
        )
        self.other_admin = User.objects.create_user(
            username='ext_other', email='ext_other@other.test', password='Password123!',
            role='super_admin', institute=self.other_inst, is_staff=True,
        )
        self.pattern = ExamPattern.objects.create(
            name='Extract Pattern', institute=self.inst, created_by=self.admin,
            total_questions=3, total_duration=30, total_marks=12,
        )
        now = timezone.now()
        self.exam = Exam.objects.create(
            title='Extract Exam', duration_minutes=30, status='published',
            institute=self.inst, created_by=self.admin, pattern=self.pattern,
            start_date=now - timedelta(hours=1), end_date=now + timedelta(hours=1),
        )
        self.q1 = Question.objects.create(
            exam=self.exam, institute=self.inst, question_number=1,
            question_text='Q1 MCQ', question_type='single_mcq',
            options=['10', '20', '30', '40'], correct_answer='',
            marks=4, negative_marks=1, subject='Physics', created_by=self.admin,
        )
        self.q2 = Question.objects.create(
            exam=self.exam, institute=self.inst, question_number=2,
            question_text='Q2 Multi', question_type='multiple_mcq',
            options=['Red', 'Blue', 'Green', 'Yellow'], correct_answer='',
            marks=4, negative_marks=1, subject='Physics', created_by=self.admin,
        )
        self.q3 = Question.objects.create(
            exam=self.exam, institute=self.inst, question_number=3,
            question_text='Q3 Numerical', question_type='numerical',
            options=[], correct_answer='',
            marks=4, negative_marks=0, subject='Physics', created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

    # ── Hotfix Tests: Paper Extraction Label Detection & Stem Extraction ─────

    def test_hotfix_punctuated_numeric_labels_flagged_bare_numbers_allowed(self):
        bare_q = {
            'stem': 'Number of solutions', 'type': 'single_mcq',
            'options': ['1', '2', '3', '4'], 'answer': 'A',
        }
        self.assertEqual(pe.review_reasons(bare_q, 'Number of solutions (A) 1 (B) 2 (C) 3 (D) 4'), [])

        punctuated_q = {
            'stem': 'Pick option', 'type': 'single_mcq',
            'options': ['1.', '2.', '3.', '4.'], 'answer': 'A',
        }
        reasons = pe.review_reasons(punctuated_q, 'Pick option')
        self.assertIn('options are only labels (1-4); the real options may be in an image', reasons)

    def test_hotfix_extract_image_options_from_stem_for_alpha_and_num_labels(self):
        stem = 'Find velocity.\n(1) 10 m/s (2) 20 m/s (3) 30 m/s (4) 40 m/s\nhttps://cdn.example.test/fig.png'
        new_stem, opts = pe._extract_image_options_from_stem(stem, ['1.', '2.', '3.', '4.'])
        self.assertIn('https://cdn.example.test/fig.png', new_stem)
        self.assertEqual(opts, ['10 m/s', '20 m/s', '30 m/s', '40 m/s'])

    # ── Regression Tests: Answer Key Normalization, Matching, & Apply Guards ─

    def test_regression_normalize_answer_mcq_latex_and_numeric(self):
        self.assertEqual(ake.normalize_answer('(a)', is_mcq=True), 'A')
        self.assertEqual(ake.normalize_answer('(a), (c)', is_mcq=True), 'A, C')
        self.assertEqual(ake.normalize_answer(r'$80 \mu \mathrm{C}$'), '80 μC')
        self.assertEqual(ake.normalize_answer(' 42.5 '), '42.5')

    def test_regression_match_answers_flags_invalid_and_unmatched_entries(self):
        entries = [
            {'question_number': 1, 'subject': 'Physics', 'answer': 'F'},       # out of range for 4 opts
            {'question_number': 3, 'subject': 'Physics', 'answer': 'abc'},     # invalid numerical
            {'question_number': 99, 'subject': 'Physics', 'answer': 'A'},      # unmatched
            {'question_number': 1, 'subject': 'Physics', 'answer': 'B'},       # duplicate Q1
        ]
        matched = ake.match_answers_to_exam(entries, self.exam)
        by_idx = matched
        self.assertIn('does not match the 4 options', ' '.join(by_idx[0]['review_flags']))
        self.assertIn('is not a number', ' '.join(by_idx[1]['review_flags']))
        self.assertEqual(by_idx[2]['match_status'], 'unmatched')
        self.assertIn('duplicate question number 1', ' '.join(by_idx[3]['review_flags']))

    def test_regression_apply_guards_cross_institute_incomplete_and_invalid_numerical(self):
        job = AnswerExtractionJob.objects.create(
            exam=self.exam, created_by=self.admin, file_size=128, status='processing',
        )
        apply_url = reverse('answer-key-apply', args=[job.id])

        # Cross-institute forbidden
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_admin)
        self.assertEqual(other_client.post(apply_url, {}, format='json').status_code, 403)

        # Incomplete job -> 400
        self.assertEqual(self.client.post(apply_url, {}, format='json').status_code, 400)

        # Invalid numerical key -> recorded in errors, Question.correct_answer unchanged
        job.status = 'completed'
        job.save(update_fields=['status'])
        bad_row = ExtractedAnswer.objects.create(
            job=job, question_number=3, subject='Physics',
            extracted_answer='not-a-number', matched_question=self.q3, match_status='matched',
        )
        res = self.client.post(apply_url, {}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['updated'], 0)
        self.assertEqual(len(res.data['errors']), 1)
        bad_row.refresh_from_db()
        self.assertIn('Invalid numerical answer key', bad_row.apply_error)
        self.q3.refresh_from_db()
        self.assertEqual(self.q3.correct_answer, '')

    # ── Smoke Test: Upload Answer Key -> Preview -> Edit -> Apply ────────────

    @patch('questions.services.answer_key_extractor.extract_answer_key')
    def test_smoke_upload_preview_update_and_apply_answer_key(self, mock_extract):
        """Smoke test: full smart answer-key workflow updates MCQ & numerical keys in DB."""
        mock_extract.return_value = [
            {'question_number': 1, 'subject': 'Physics', 'answer': 'B'},
            {'question_number': 2, 'subject': 'Physics', 'answer': 'A, C'},
            {'question_number': 3, 'subject': 'Physics', 'answer': '42.5'},
        ]

        # Run extraction synchronously when upload_answer_key schedules thread/task
        with patch('threading.Thread') as thread_cls:
            def run_sync(target=None, daemon=None, **kwargs):
                class ImmediateThread:
                    def start(self_inner):
                        target()
                return ImmediateThread()
            thread_cls.side_effect = run_sync

            upload_url = reverse('answer-key-upload')
            pdf_file = SimpleUploadedFile('key.pdf', b'%PDF-1.4\n%fake', content_type='application/pdf')
            upload_res = self.client.post(
                upload_url,
                {'exam_id': self.exam.id, 'file': pdf_file},
                format='multipart',
            )

        self.assertEqual(upload_res.status_code, 201, upload_res.data)
        job_id = upload_res.data['job_id']

        # Preview extracted answers
        preview_res = self.client.get(reverse('answer-key-preview', args=[job_id]))
        self.assertEqual(preview_res.status_code, 200, preview_res.data)
        self.assertEqual(preview_res.data['summary']['matched'], 3)
        rows = {r['question_number']: r for r in preview_res.data['rows']}
        self.assertEqual(rows[1]['extracted_answer_text'], '20')

        # Edit row 1 from B -> C before applying
        edit_res = self.client.patch(
            reverse('extracted-answer-update', args=[rows[1]['id']]),
            {'extracted_answer': 'C'},
            format='json',
        )
        self.assertEqual(edit_res.status_code, 200, edit_res.data)

        # Apply answer key to exam questions
        apply_res = self.client.post(reverse('answer-key-apply', args=[job_id]), {}, format='json')
        self.assertEqual(apply_res.status_code, 200, apply_res.data)
        self.assertEqual(apply_res.data['updated'], 3)
        self.assertEqual(apply_res.data['errors'], [])

        self.q1.refresh_from_db()
        self.q2.refresh_from_db()
        self.q3.refresh_from_db()
        self.assertEqual(self.q1.correct_answer, '30')
        self.assertTrue(bool(self.q2.correct_answer))
        self.assertEqual(self.q3.correct_answer, '42.5')

    # ── Unit, Regression & Smoke: Multiple-Choice Answers for a Single Question ─

    def test_unit_normalize_answer_multiple_choice_formats_and_dedup(self):
        self.assertEqual(ake.normalize_answer('A and C', is_mcq=True), 'A, C')
        self.assertEqual(ake.normalize_answer('a & c'), 'A, C')
        self.assertEqual(ake.normalize_answer('A, B and D'), 'A, B, D')
        self.assertEqual(ake.normalize_answer('A or B', is_mcq=True), 'A, B')
        self.assertEqual(ake.normalize_answer('A, C, A', is_mcq=True), 'A, C')
        self.assertEqual(ake.normalize_answer('1, 3', is_mcq=True), 'A, C')
        self.assertEqual(ake.normalize_answer('(1), (4)', is_mcq=True), 'A, D')

    def test_regression_multi_answer_key_promotes_single_mcq_and_resolves_preview_text(self):
        from questions.answer_extraction_views import _resolve_option_text

        # q1 starts as single_mcq; answer key provides multiple options "A and C"
        entries = [{'question_number': 1, 'subject': 'Physics', 'answer': 'A and C'}]
        matched = ake.match_answers_to_exam(entries, self.exam)
        self.assertEqual(matched[0]['extracted_answer'], 'A, C')
        self.assertEqual(matched[0]['review_flags'], [])

        job = AnswerExtractionJob.objects.create(
            exam=self.exam, created_by=self.admin, file_size=64, status='completed',
        )
        row = ExtractedAnswer.objects.create(
            job=job,
            question_number=1,
            subject='Physics',
            extracted_answer=matched[0]['extracted_answer'],
            matched_question=self.q1,
            current_answer=self.q1.correct_answer,
            match_status='matched',
        )
        apply_res = self.client.post(reverse('answer-key-apply', args=[job.id]), {}, format='json')
        self.assertEqual(apply_res.status_code, 200, apply_res.data)
        self.assertEqual(apply_res.data['updated'], 1)

        self.q1.refresh_from_db()
        self.assertEqual(self.q1.question_type, 'multiple_mcq')
        self.assertEqual(self.q1.correct_answer, '10|30')
        self.assertEqual(_resolve_option_text(self.q1, self.q1.correct_answer), '10, 30')

    @patch('questions.services.answer_key_extractor.extract_answer_key')
    def test_smoke_multiple_choice_answer_extraction_apply_and_evaluation(self, mock_extract):
        """Smoke test: multiple answers for a single question extract, preview, apply, and grade."""
        mock_extract.return_value = [
            {'question_number': 1, 'subject': 'Physics', 'answer': ake.normalize_answer('A and D', is_mcq=True)},
            {'question_number': 2, 'subject': 'Physics', 'answer': ake.normalize_answer('1, 3', is_mcq=True)},
        ]

        with patch('threading.Thread') as thread_cls:
            def run_sync(target=None, daemon=None, **kwargs):
                class ImmediateThread:
                    def start(self_inner):
                        target()
                return ImmediateThread()
            thread_cls.side_effect = run_sync

            pdf_file = SimpleUploadedFile('multi_key.pdf', b'%PDF-1.4\n%fake', content_type='application/pdf')
            upload_res = self.client.post(
                reverse('answer-key-upload'),
                {'exam_id': self.exam.id, 'file': pdf_file},
                format='multipart',
            )

        self.assertEqual(upload_res.status_code, 201, upload_res.data)
        job_id = upload_res.data['job_id']

        preview_res = self.client.get(reverse('answer-key-preview', args=[job_id]))
        self.assertEqual(preview_res.status_code, 200, preview_res.data)
        rows = {r['question_number']: r for r in preview_res.data['rows']}
        self.assertEqual(rows[1]['extracted_answer'], 'A, D')
        self.assertEqual(rows[1]['extracted_answer_text'], '10, 40')
        self.assertEqual(rows[2]['extracted_answer'], 'A, C')

        apply_res = self.client.post(reverse('answer-key-apply', args=[job_id]), {}, format='json')
        self.assertEqual(apply_res.status_code, 200, apply_res.data)
        self.assertEqual(apply_res.data['updated'], 2)

        self.q1.refresh_from_db()
        self.q2.refresh_from_db()
        self.assertEqual(self.q1.question_type, 'multiple_mcq')
        self.assertEqual(self.q1.correct_answer, '10|40')
        self.assertEqual(self.q2.correct_answer, 'Red|Green')

        # Verify EvaluationService grades both multiple-choice answers accurately
        from exams.evaluation_service import EvaluationService
        from exams.models import ExamAttempt

        attempt = ExamAttempt.objects.create(
            exam=self.exam, student=self.admin, attempt_number=1, status='submitted',
        )
        eval_res = EvaluationService(attempt).evaluate_attempt({
            str(self.q1.id): {'question_id': self.q1.id, 'answer': '10|40'},
            str(self.q2.id): {'question_id': self.q2.id, 'answer': 'Red|Green'},
        })
        self.assertEqual(eval_res['final_score'], float(self.q1.marks + self.q2.marks))

    # ── Unit & Regression: Section-Resemblance Answer Key Matching (5Q vs 25Q) ─

    def test_regression_answer_key_matches_section_by_count_and_resemblance(self):
        """5-answer key matches 5Q section; 25-answer key matches 25Q Rest Questions section."""
        from patterns.models import ExamPattern, PatternSection
        from exams.models import Exam
        from django.utils import timezone
        from datetime import timedelta

        pattern = ExamPattern.objects.create(
            name='JEE PHY 30', institute=self.inst, created_by=self.admin,
            total_questions=30, total_duration=35, total_marks=120,
        )
        sec_5 = PatternSection.objects.create(
            pattern=pattern, name='Multiple Choice Questions', subject='Physics',
            question_type='multiple_mcq', start_question=1, end_question=5,
            marks_per_question=4, negative_marking=0, order=1,
        )
        sec_25 = PatternSection.objects.create(
            pattern=pattern, name='Rest Questions', subject='Physics',
            question_type='single_mcq', start_question=6, end_question=30,
            marks_per_question=4, negative_marking=0, order=2,
        )
        now = timezone.now()
        exam = Exam.objects.create(
            title='Section Match Exam', institute=self.inst, created_by=self.admin,
            pattern=pattern, start_date=now, end_date=now + timedelta(hours=2), duration_minutes=35,
        )
        sec5_qs = [
            Question.objects.create(
                exam=exam, institute=self.inst, created_by=self.admin,
                pattern_section_id=sec_5.id, subject='Physics', question_type='multiple_mcq',
                question_text=f'S5 Q{i}', options=['A', 'B', 'C', 'D'], correct_answer='',
                marks=4, question_number=i, paper_question_number=i,
            )
            for i in range(1, 6)
        ]
        sec25_qs = [
            Question.objects.create(
                exam=exam, institute=self.inst, created_by=self.admin,
                pattern_section_id=sec_25.id, subject='Physics', question_type='single_mcq',
                question_text=f'S25 Q{i}', options=['A', 'B', 'C', 'D'], correct_answer='',
                marks=4, question_number=5 + i, paper_question_number=i,
            )
            for i in range(1, 26)
        ]

        # Case 1: 25-answer key (numbered 1..25) must match ONLY sec_25 (Rest Questions)
        entries_25 = [{'question_number': i, 'subject': 'Physics', 'answer': 'B'} for i in range(1, 26)]
        matched_25 = ake.match_answers_to_exam(entries_25, exam)
        self.assertEqual(len(matched_25), 25)
        self.assertEqual([m['matched_question'].id for m in matched_25], [q.id for q in sec25_qs])

        # Case 2: 5-answer key (numbered 1..5) must match ONLY sec_5 (Multiple Choice Questions)
        entries_5 = [{'question_number': i, 'subject': 'Physics', 'answer': 'A, C, D'} for i in range(1, 6)]
        matched_5 = ake.match_answers_to_exam(entries_5, exam)
        self.assertEqual(len(matched_5), 5)
        self.assertEqual([m['matched_question'].id for m in matched_5], [q.id for q in sec5_qs])

    def test_regression_25_answer_key_without_paper_num_maps_1_to_25_onto_Q6_to_Q30(self):
        """When Q6..Q30 have paper_question_number=None, 1..25 key must reach Q26..Q30 (not collide on Q6..Q25)."""
        from patterns.models import ExamPattern, PatternSection
        from exams.models import Exam
        from django.utils import timezone
        from datetime import timedelta

        pattern = ExamPattern.objects.create(
            name='JEE PHY 30 NoPaperNum', institute=self.inst, created_by=self.admin,
            total_questions=30, total_duration=35, total_marks=120,
        )
        sec_5 = PatternSection.objects.create(
            pattern=pattern, name='Multiple Choice Questions', subject='Physics',
            question_type='multiple_mcq', start_question=1, end_question=5,
            marks_per_question=4, negative_marking=0, order=1,
        )
        sec_25 = PatternSection.objects.create(
            pattern=pattern, name='Rest Questions', subject='Physics',
            question_type='single_mcq', start_question=6, end_question=30,
            marks_per_question=4, negative_marking=0, order=2,
        )
        now = timezone.now()
        exam = Exam.objects.create(
            title='Q6-30 Exam', institute=self.inst, created_by=self.admin,
            pattern=pattern, start_date=now, end_date=now + timedelta(hours=2), duration_minutes=35,
        )
        for i in range(1, 6):
            Question.objects.create(
                exam=exam, institute=self.inst, created_by=self.admin,
                pattern_section_id=sec_5.id, subject='Physics', question_type='multiple_mcq',
                question_text=f'S5 Q{i}', options=['A', 'B', 'C', 'D'], correct_answer='',
                marks=4, question_number=i, paper_question_number=None,
            )
        sec25_qs = []
        for i in range(6, 31):
            q_type = 'numerical' if i >= 26 else 'single_mcq'
            opts = [] if q_type == 'numerical' else ['A', 'B', 'C', 'D']
            sec25_qs.append(
                Question.objects.create(
                    exam=exam, institute=self.inst, created_by=self.admin,
                    pattern_section_id=sec_25.id, subject='Physics', question_type=q_type,
                    question_text=f'S25 Q{i}', options=opts, correct_answer='',
                    marks=4, question_number=i, paper_question_number=None,
                )
            )

        entries_25 = [
            {'question_number': i, 'subject': 'Physics', 'answer': 'B' if i <= 20 else ['80 μC', '9', '4 m', '3 N/C', '2'][i - 21]}
            for i in range(1, 26)
        ]
        matched = ake.match_answers_to_exam(entries_25, exam)
        self.assertEqual([m['matched_question'].question_number for m in matched], list(range(6, 31)))
        self.assertEqual([m['extracted_answer'] for m in matched[20:]], ['80 μC', '9', '4 m', '3 N/C', '2'])
        self.assertEqual([m['review_flags'] for m in matched[20:]], [[], [], [], [], []])
