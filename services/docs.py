import asyncio
import random
import re
from io import BytesIO
import docx


def _trim(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit - 3].rstrip() + "...", True


def _parse_logic(file_bytes: bytes) -> tuple[list[dict], dict]:
    doc = docx.Document(BytesIO(file_bytes))
    savollar = []
    joriy_savol = None
    report = {
        "skipped_no_answer": 0,
        "skipped_few_options": 0,
        "trimmed": 0,
        "multi_answer_fixed": 0
    }

    def finalize_question(q: dict):
        if len(q["variantlar"]) < 2:
            report["skipped_few_options"] += 1
            return
        if not q["has_correct"]:
            report["skipped_no_answer"] += 1
            return
        if q["correct_count"] > 1:
            report["multi_answer_fixed"] += 1

        q_text, q_trimmed = _trim(q["savol"], 275)
        if q_trimmed:
            report["trimmed"] += 1

        cleaned_options = []
        seen = set()
        correct_item = None

        for opt_text, is_ok in q["variantlar"]:
            trimmed_opt, opt_trimmed = _trim(opt_text, 100)
            if opt_trimmed:
                report["trimmed"] += 1
            key = trimmed_opt.lower()
            if key in seen:
                if is_ok and correct_item is None:
                    for idx, (existing_text, _) in enumerate(cleaned_options):
                        if existing_text.lower() == key:
                            cleaned_options[idx] = (existing_text, True)
                            correct_item = existing_text
                            break
                continue
            seen.add(key)
            cleaned_options.append((trimmed_opt, is_ok))
            if is_ok:
                correct_item = trimmed_opt

        if len(cleaned_options) < 2 or correct_item is None:
            report["skipped_few_options"] += 1
            return

        if len(cleaned_options) > 10:
            correct_entry = next(item for item in cleaned_options if item[1])
            others = [item for item in cleaned_options if not item[1]][:9]
            cleaned_options = [correct_entry] + others

        random.shuffle(cleaned_options)
        togri_index = next(i for i, (_, is_ok) in enumerate(cleaned_options) if is_ok)

        savollar.append({
            "savol": q_text,
            "variantlar": [text for text, _ in cleaned_options],
            "togri": togri_index
        })

    question_pattern = re.compile(r'^\d+[\.\)](?:\s+|(?=[A-Za-zА-Яа-яЁёЎўҚқҒғҲҳ\'\"«\(]))')

    for p in doc.paragraphs:
        text = p.text.replace('\xa0', ' ').strip()
        if not text:
            continue

        is_question = False
        clean_text = text

        if question_pattern.match(text):
            is_question = True
            clean_text = question_pattern.sub('', text).strip()
        elif text.endswith('?') and (not joriy_savol or len(joriy_savol["variantlar"]) >= 2):
            is_question = True

        if is_question:
            if joriy_savol is not None:
                finalize_question(joriy_savol)
            if clean_text:
                joriy_savol = {
                    "savol": clean_text,
                    "variantlar": [],
                    "has_correct": False,
                    "correct_count": 0
                }
            else:
                joriy_savol = None
        elif joriy_savol is not None:
            is_correct = False
            if text.startswith('*'):
                text = text.lstrip('*').strip()
                if text:
                    joriy_savol["correct_count"] += 1
                    if not joriy_savol["has_correct"]:
                        joriy_savol["has_correct"] = True
                        is_correct = True
            else:
                text = re.sub(r'^[\-\+]\s+', '', text).strip()

            if text:
                joriy_savol["variantlar"].append((text, is_correct))

    if joriy_savol is not None:
        finalize_question(joriy_savol)

    return savollar, report


async def async_parse_docx(file_bytes: bytes) -> tuple[list[dict], dict]:
    return await asyncio.to_thread(_parse_logic, file_bytes)