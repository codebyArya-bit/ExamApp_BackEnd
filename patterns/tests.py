from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from accounts.models import Institute
from patterns.models import ExamPattern, PatternSection

User = get_user_model()


class PatternMinToAttemptTests(APITestCase):
    def setUp(self):
        self.institute = Institute.objects.create(name="Test Inst", domain="testinst.local")
        self.admin = User.objects.create_user(
            username="patternadmin",
            email="patternadmin@example.com",
            password="pass",
            role="institute_admin",
            institute=self.institute,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        self.list_url = reverse("pattern-list")

    def test_regression_min_questions_to_attempt_syncs_with_end_question_on_create(self):
        """Regression: stale min_questions_to_attempt=5 for Q6..Q25 is synced to 20 on save."""
        payload = {
            "name": "Physics 25Q Pattern",
            "description": "Two sections",
            "total_questions": 25,
            "total_duration": 60,
            "total_marks": 100,
            "sections": [
                {
                    "name": "Multiple Choice Questions",
                    "subject": "Physics",
                    "question_type": "Single Correct MCQ",
                    "start_question": 1,
                    "end_question": 5,
                    "min_questions_to_attempt": 5,
                    "marks_per_question": 4,
                    "negative_marking": 0,
                    "order": 1,
                },
                {
                    "name": "Rest Questions",
                    "subject": "Physics",
                    "question_type": "Single Correct MCQ",
                    "start_question": 6,
                    "end_question": 25,
                    "min_questions_to_attempt": 5,  # stale frontend default
                    "marks_per_question": 4,
                    "negative_marking": 0,
                    "order": 2,
                },
            ],
        }
        res = self.client.post(self.list_url, payload, format="json")
        self.assertEqual(res.status_code, 201, res.data)

        sections = {s["name"]: s for s in res.data["sections"]}
        self.assertEqual(sections["Multiple Choice Questions"]["min_questions_to_attempt"], 5)
        self.assertEqual(sections["Rest Questions"]["min_questions_to_attempt"], 20)

    def test_regression_min_questions_to_attempt_updates_dynamically_when_range_changes(self):
        """Regression: updating end_question on a pattern section updates min_questions_to_attempt."""
        pattern = ExamPattern.objects.create(
            name="Dynamic Update Pattern",
            institute=self.institute,
            created_by=self.admin,
            total_questions=20,
            total_duration=45,
            total_marks=80,
        )
        section = PatternSection.objects.create(
            pattern=pattern,
            name="Rest Questions",
            subject="Physics",
            question_type="single_mcq",
            start_question=6,
            end_question=25,
            marks_per_question=4,
            negative_marking=0,
        )
        self.assertEqual(section.min_questions_to_attempt, 20)

        detail_url = reverse("pattern-detail", args=[pattern.id])
        res = self.client.patch(
            detail_url,
            {
                "sections": [
                    {
                        "id": section.id,
                        "name": "Rest Questions",
                        "subject": "Physics",
                        "question_type": "single_mcq",
                        "start_question": 6,
                        "end_question": 15,
                        "min_questions_to_attempt": 20,  # stale value
                        "marks_per_question": 4,
                        "negative_marking": 0,
                        "order": 1,
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        section.refresh_from_db()
        pattern.refresh_from_db()
        self.assertEqual(section.min_questions_to_attempt, 10)
        self.assertEqual(pattern.total_questions, 10)
        self.assertEqual(pattern.total_marks, 40)

    def test_smoke_create_and_retrieve_pattern_sections(self):
        """Smoke test: create pattern, retrieve detail, verify min_questions_to_attempt matches range."""
        payload = {
            "name": "Smoke Pattern",
            "total_questions": 25,
            "total_duration": 60,
            "total_marks": 100,
            "sections": [
                {
                    "name": "Section A",
                    "subject": "Physics",
                    "question_type": "single_mcq",
                    "start_question": 1,
                    "end_question": 5,
                    "marks_per_question": 4,
                    "negative_marking": 0,
                    "order": 1,
                },
                {
                    "name": "Section B",
                    "subject": "Physics",
                    "question_type": "single_mcq",
                    "start_question": 6,
                    "end_question": 25,
                    "marks_per_question": 4,
                    "negative_marking": 0,
                    "order": 2,
                },
            ],
        }
        create_res = self.client.post(self.list_url, payload, format="json")
        self.assertEqual(create_res.status_code, 201, create_res.data)
        get_res = self.client.get(reverse("pattern-detail", args=[create_res.data["id"]]))
        self.assertEqual(get_res.status_code, 200, get_res.data)
        self.assertEqual([s["min_questions_to_attempt"] for s in get_res.data["sections"]], [5, 20])
