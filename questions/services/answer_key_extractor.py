"""Extract (question_number, answer) pairs from an answer-key file using Mathpix OCR + structured Gemini."""

import logging
import re
from typing import Dict, List, Optional, Tuple

from django.conf import settings

from questions.services.numeric_answers import parse_numeric_value
from questions.services.paper_extraction import (
    PaperExtractionError,
    call_gemini,
    map_subject,
    ocr_document,
)

logger = logging.getLogger('extraction')

ANSWER_KEY_SCHEMA = {
    'type': 'object',
    'properties': {
        'answers': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'question_number': {'type': 'integer'},
                    'subject': {'type': ['string', 'null']},
                    'answer': {'type': 'string'},
                },
                'required': ['question_number', 'answer'],
            },
        },
    },
    'required': ['answers'],
}

ANSWER_KEY_SYSTEM_PROMPT = """You extract printed answer keys from exam documents into JSON. Transcribe faithfully: do not solve, calculate, work out, or invent answers.

Return ONLY answers that are explicitly printed in the document (such as in an answer-key table, answer list, or marked solutions).
If the document contains no printed answer key or solutions, return an empty list: {"answers": []}.
NEVER solve the questions yourself or guess answers.

The OCR markdown is authoritative for content: copy every character, value, formula, and expression from it.
The attached paper/image is authoritative for structure and question numbering: follow it where the OCR scrambles multi-column layouts, table columns, or question numbers.
Never copy text from the attached paper's own text layer: it flattens mathematical expressions, exponents, and subscripts (for example, 10^{3} becomes 103).

Rules:
- question_number: the printed question number (integer).
- subject: the subject heading this question belongs to (e.g. Physics, Chemistry, Mathematics), or null if no subject heading is present or the key is a flat list.
- answer: the exact answer printed.
  * For multiple-choice questions (MCQs), use the option letter(s) (A, B, C, D). If multiple options are correct, separate them with a comma (e.g. "A, C").
  * For numerical questions, output the exact value as printed (e.g. "80", "24.5", "156").
  * If the key gives numeric labels (1, 2, 3, 4) for MCQ choices, convert to (A, B, C, D).
- Skip entries where the answer is missing, cancelled, or shown as a dash/asterisk unless a specific answer is stated."""

MCQ_LETTER_PATTERN = re.compile(r'\(?([A-Da-d])\)?')
NUMERIC_ANSWER_PATTERN = re.compile(r'^-?\d+(\.\d+)?$')


class AnswerKeyExtractionError(PaperExtractionError):
    """Raised when answer-key extraction fails."""


def _plain_answer(ans: str) -> str:
    """Convert LaTeX-wrapped short answers like '$80 \\mu \\mathrm{C}$' to plain '80 μC'."""
    t = ans.strip().strip('$').strip()
    t = re.sub(r'\\(?:mathrm|text|mathbf)\{([^}]*)\}', r'\1', t)
    t = re.sub(r'\\mu\s*', 'μ', t).replace(r'\times', '×').replace(r'\Omega', 'Ω')
    return re.sub(r'\s+', ' ', t).strip()


def normalize_answer(answer: str, is_mcq: bool = False) -> str:
    """Normalize extracted answer string.

    MCQ answers: '(A)' -> 'A', '(a), (c)' -> 'A, C', 'A and C' -> 'A, C',
    and numeric MCQ labels ('1, 3' when is_mcq=True) -> 'A, C'.
    Numerical / text answers: trimmed plain string.
    """
    raw = str(answer or '').strip()
    if not raw:
        return ''

    # Split on connectors ("and", "or") and delimiters while keeping tokens intact
    # so words like "and" are never parsed as letters 'A' and 'D'.
    connector_cleaned = re.sub(r'\b(?:and|or)\b', ',', raw, flags=re.IGNORECASE)
    tokens = [t for t in re.split(r'[\s,;/|&+]+', connector_cleaned) if t]

    parsed_letters: List[str] = []
    all_tokens_valid = bool(tokens)
    for token in tokens:
        stripped = re.sub(r'^[\(\[\.]+|[\)\]\.]+$', '', token)
        if not stripped:
            continue
        if len(stripped) == 1 and stripped.upper() in 'ABCDEFGH':
            parsed_letters.append(stripped.upper())
        elif is_mcq and stripped.isdigit() and 1 <= int(stripped) <= 8:
            parsed_letters.append(chr(ord('A') + int(stripped) - 1))
        elif len(stripped) >= 2 and all(ch.upper() in 'ABCDEFGH' for ch in stripped):
            parsed_letters.extend(ch.upper() for ch in stripped)
        else:
            all_tokens_valid = False
            break

    if all_tokens_valid and parsed_letters:
        return ', '.join(dict.fromkeys(parsed_letters))

    return _plain_answer(raw)

def extract_answer_key(file_path: str, content_type: str = '') -> List[Dict]:
    """Run Mathpix OCR + structured Gemini call on an answer-key document.

    Returns a list of dicts:
        [{'question_number': int, 'subject': Optional[str], 'answer': str}]
    """
    markdown = ocr_document(file_path)
    if not markdown or len(markdown.strip()) < 10:
        raise AnswerKeyExtractionError('OCR found no text in the document.')

    model = getattr(settings, 'EXTRACTION_GEMINI_MODEL', getattr(settings, 'GEMINI_MODEL', 'gemini-3.1-flash-lite'))
    try:
        data, usage = call_gemini(
            system_prompt=ANSWER_KEY_SYSTEM_PROMPT,
            markdown=markdown,
            model=model,
            file_path=file_path,
            schema=ANSWER_KEY_SCHEMA,
        )
    except PaperExtractionError:
        raise
    except Exception as e:
        logger.error(f"Gemini answer-key call failed: {e}", exc_info=True)
        raise AnswerKeyExtractionError(f"Answer-key extraction failed: {e}")

    raw_answers = data.get('answers') or []
    entries: List[Dict] = []
    for item in raw_answers:
        if not isinstance(item, dict):
            continue
        try:
            q_no = int(item.get('question_number'))
        except (TypeError, ValueError):
            continue
        subj = item.get('subject')
        if subj is not None:
            subj = str(subj).strip() or None

        ans = normalize_answer(str(item.get('answer') or ''))
        if not ans:
            continue

        entries.append({
            'question_number': q_no,
            'subject': subj,
            'answer': ans,
        })

    return entries


def match_answers_to_exam(entries: List[Dict], exam) -> List[Dict]:
    """Match extracted answer entries to questions in the exam.

    Returns a list of dicts for creating ExtractedAnswer rows:
        [{
            'question_number': int,
            'subject': str,
            'extracted_answer': str,
            'matched_question': Optional[Question],
            'current_answer': str,
            'match_status': 'matched' | 'unmatched',
            'review_flags': List[str],
        }]
    """
    questions = list(
        exam.questions.filter(is_active=True)
        .order_by('pattern_section_id', 'question_number', 'id')
    )

    exam_subjects = list(dict.fromkeys(q.subject for q in questions if q.subject))
    if exam.pattern:
        pattern_subjects = list(dict.fromkeys(exam.pattern.sections.values_list('subject', flat=True)))
        for s in pattern_subjects:
            if s and s not in exam_subjects:
                exam_subjects.append(s)

    by_subject_and_num: Dict[Tuple[str, int], any] = {}
    by_subject_and_pattern_num: Dict[Tuple[str, int], any] = {}
    by_subject_and_paper_num: Dict[Tuple[str, int], any] = {}
    by_question_number: Dict[int, any] = {}
    by_paper_question_number: Dict[int, any] = {}
    by_subject_ordered: Dict[str, List[any]] = {}
    by_section_qs: Dict[Optional[int], List[any]] = {}

    for q in questions:
        norm_subj = map_subject(q.subject, exam_subjects).lower() if q.subject else ''
        if norm_subj and q.question_number is not None:
            by_subject_and_num.setdefault((norm_subj, q.question_number), q)
        if norm_subj and q.question_number_in_pattern is not None:
            by_subject_and_pattern_num.setdefault((norm_subj, q.question_number_in_pattern), q)
        if norm_subj and getattr(q, 'paper_question_number', None) is not None:
            by_subject_and_paper_num.setdefault((norm_subj, q.paper_question_number), q)

        if q.question_number is not None and q.question_number not in by_question_number:
            by_question_number[q.question_number] = q
        if getattr(q, 'paper_question_number', None) is not None and q.paper_question_number not in by_paper_question_number:
            by_paper_question_number[q.paper_question_number] = q

        if norm_subj:
            by_subject_ordered.setdefault(norm_subj, []).append(q)
        by_section_qs.setdefault(q.pattern_section_id, []).append(q)

    # Pre-compute section-resemblance targets per subject when a key matches one section's count
    entries_by_subj: Dict[Optional[str], List[Dict]] = {}
    for entry in entries:
        s_key = map_subject(entry['subject'], exam_subjects).lower() if entry.get('subject') else None
        entries_by_subj.setdefault(s_key, []).append(entry)

    def _resemblance_score(sec_qs: List[any], subj_entries: List[Dict]) -> int:
        if not sec_qs:
            return 0
        q_types = {q.question_type for q in sec_qs}
        score = 0
        for e in subj_entries:
            ans = str(e.get('answer') or '').strip()
            is_num = bool(NUMERIC_ANSWER_PATTERN.match(ans))
            letters = re.findall(r'\b[A-Ha-h]\b', ans)
            if is_num and 'numerical' in q_types:
                score += 1
            elif len(letters) > 1 and 'multiple_mcq' in q_types:
                score += 2
            elif len(letters) == 1 and ('single_mcq' in q_types or 'multiple_mcq' in q_types):
                score += 1
        return score

    section_scope_by_subj: Dict[Optional[str], List[any]] = {}
    for s_key, subj_entries in entries_by_subj.items():
        candidate_secs = []
        for sec_id, sec_qs in by_section_qs.items():
            if sec_id is None or not sec_qs:
                continue
            if s_key is not None:
                sec_subj = map_subject(sec_qs[0].subject, exam_subjects).lower() if sec_qs[0].subject else ''
                if sec_subj != s_key:
                    continue
            if len(sec_qs) == len(subj_entries):
                candidate_secs.append(sec_qs)
        if candidate_secs:
            best_sec_qs = max(candidate_secs, key=lambda sq: _resemblance_score(sq, subj_entries))
            section_scope_by_subj[s_key] = best_sec_qs

    # Track duplicates in the extracted entries
    key_counts: Dict[Tuple[Optional[str], int], int] = {}
    num_counts: Dict[int, int] = {}
    for entry in entries:
        s_key = (map_subject(entry['subject'], exam_subjects).lower() if entry.get('subject') else None)
        key_counts[(s_key, entry['question_number'])] = key_counts.get((s_key, entry['question_number']), 0) + 1
        num_counts[entry['question_number']] = num_counts.get(entry['question_number'], 0) + 1

    results: List[Dict] = []
    for entry in entries:
        q_no = entry['question_number']
        raw_subj = entry.get('subject')
        norm_subj = map_subject(raw_subj, exam_subjects).lower() if raw_subj else None
        answer = entry['answer']

        matched_q = None

        # Priority 0: If extracted entries for this subject match a specific section by count & type resemblance
        scoped_qs = section_scope_by_subj.get(norm_subj)
        if scoped_qs:
            subj_entries = entries_by_subj.get(norm_subj, [])
            min_entry_no = min((e['question_number'] for e in subj_entries), default=1)
            first_q_no = getattr(scoped_qs[0], 'question_number', 1) or 1
            matched_q = next(
                (q for q in scoped_qs if getattr(q, 'paper_question_number', None) == q_no),
                None,
            ) or next(
                (q for q in scoped_qs if q.question_number_in_pattern == q_no),
                None,
            )
            if not matched_q and min_entry_no == 1 and first_q_no > 1 and 1 <= q_no <= len(scoped_qs):
                # Key is 1-based (e.g. 1..25) while exam section is offset (e.g. Q6..Q30)
                matched_q = scoped_qs[q_no - 1]
            if not matched_q:
                matched_q = next((q for q in scoped_qs if q.question_number == q_no), None)
            if not matched_q and 1 <= q_no <= len(scoped_qs):
                matched_q = scoped_qs[q_no - 1]

        # Priority 1: Match with subject if subject is specified
        if not matched_q and norm_subj:
            matched_q = by_subject_and_paper_num.get((norm_subj, q_no))
            if not matched_q:
                matched_q = by_subject_and_pattern_num.get((norm_subj, q_no))
            if not matched_q:
                matched_q = by_subject_and_num.get((norm_subj, q_no))
            if not matched_q and norm_subj in by_subject_ordered:
                subj_qs = by_subject_ordered[norm_subj]
                if 1 <= q_no <= len(subj_qs):
                    matched_q = subj_qs[q_no - 1]

        # Priority 2: Match without subject or fallback
        if not matched_q:
            matched_q = by_paper_question_number.get(q_no)
        if not matched_q:
            matched_q = by_question_number.get(q_no)
        if not matched_q:
            if 1 <= q_no <= len(questions):
                matched_q = questions[q_no - 1]

        effective_subject = raw_subj or (matched_q.subject if matched_q else '')
        flags: List[str] = []

        # Duplicate flag
        is_dupe = (key_counts.get((norm_subj, q_no), 0) > 1) or (norm_subj is None and num_counts.get(q_no, 0) > 1)
        if is_dupe:
            subj_desc = f" in {effective_subject}" if effective_subject else ""
            flags.append(f"duplicate question number {q_no}{subj_desc}")

        if not matched_q:
            subj_desc = f" for {effective_subject}" if effective_subject else ""
            flags.append(f"question number {q_no} not found in exam{subj_desc}")
            results.append({
                'question_number': q_no,
                'subject': effective_subject,
                'extracted_answer': answer,
                'matched_question': None,
                'current_answer': '',
                'match_status': 'unmatched',
                'review_flags': flags,
            })
            continue

        # Matched question validations
        if matched_q.question_type in ('single_mcq', 'multiple_mcq'):
            opts = matched_q.options or []
            normalized_mcq = normalize_answer(answer, is_mcq=True)
            if normalized_mcq:
                answer = normalized_mcq
            if len(opts) < 2:
                flags.append('MCQ has fewer than 2 options')
            letters = re.findall(r'[A-Za-z]', answer)
            if letters:
                for l in letters:
                    if ord(l.upper()) - ord('A') >= len(opts):
                        flags.append(f"answer {answer} does not match the {len(opts)} options")
                        break
            elif not any(str(opt).strip().lower() == answer.strip().lower() for opt in opts):
                flags.append(f"answer \"{answer}\" is not a valid option label")

        elif matched_q.question_type == 'numerical':
            if parse_numeric_value(answer) is None:
                flags.append(f"numerical answer \"{answer}\" is not a number")

        results.append({
            'question_number': q_no,
            'subject': effective_subject,
            'extracted_answer': answer,
            'matched_question': matched_q,
            'current_answer': matched_q.correct_answer or '',
            'match_status': 'matched',
            'review_flags': flags,
        })

    return results
