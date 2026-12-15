from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from .models import EvaluationProgress, QuestionEvaluation


def evaluation_counts(evaluations):
    statuses = dict(
        evaluations.order_by().values_list('evaluation_status').annotate(count=Count('pk'))
    )
    return {
        'total_questions': sum(statuses.values()),
        'auto_evaluated': statuses.get('auto_evaluated', 0),
        'manually_evaluated': statuses.get('manually_evaluated', 0) + statuses.get('reviewed', 0),
        'ai_evaluated': statuses.get('ai_evaluated', 0),
        'pending_evaluation': statuses.get('pending', 0),
    }


def refresh_evaluation_progress(exam):
    db_alias = exam._state.db
    progress, _ = EvaluationProgress.objects.using(db_alias).get_or_create(exam=exam)
    counts = evaluation_counts(QuestionEvaluation.objects.using(db_alias).filter(attempt__exam=exam))
    is_fully_evaluated = bool(counts['total_questions'] and not counts['pending_evaluation'])
    completed_at = (
        (progress.evaluation_completed_at or timezone.now()) if is_fully_evaluated else None
    )
    EvaluationProgress.objects.using(db_alias).filter(pk=progress.pk).update(
        **counts,
        is_fully_evaluated=is_fully_evaluated,
        evaluation_completed_at=completed_at,
    )
    for field, value in counts.items():
        setattr(progress, field, value)
    progress.is_fully_evaluated = is_fully_evaluated
    progress.evaluation_completed_at = completed_at
    return progress
