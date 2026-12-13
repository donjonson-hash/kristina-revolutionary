"""Этап D · LLM-судья (advisory): пост-оценка решений companion-ассистента.

Спецификация: docs/judge-advisory-spec.md (2026-12-12, принята).
Два вопроса: Q1 «стоило ли писать» (проактив), Q2 «качество ответа» (реплика).

ЖЁСТКОЕ ПРАВИЛО (контракт): судья — СТРОГО advisory. Его вердикты пишутся
в журнал для разбора человеком и вторым проходом, но НИКОГДА сами по себе
не влияют на доставку, гейты, пороги или обучение. Правило наследует
измеренный контракт судьи стенда: LLM-судья нестабилен между прогонами,
поэтому красить гейты он не имеет права (λ_fix = 0.0).

Инварианты (пины в tests/test_judge_advisory.py):
  I2  сбой судьи = запись «unparseable» в журнал, контур жив (всё в except)
  I3  контекст собирается вызывающей стороной ОБЕЗЛИЧЕННЫМ (Zero-PII);
      судья никогда не добавляет в него данных (только передаёт как есть)
  I4  вывод — валидный JSON-контракт или «unparseable», никогда не роняет пайплайн
  I5  идемпотентность записи: повторная оценка события дописывает строку
      журнала, ничего не переписывает
  I6  возврат судьи — данные журнала; вызывающая сторона обязана их
      игнорировать в контурах доставки/порогов (см. врезки в bot.py)
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

QType = Literal["proactive", "reply"]

# Фолбэк-вердикт: невалидный JSON / таймаут / сбой провайдера (I2, I4).
UNPARSEABLE = "unparseable"

# Бounded timeout оценки (I7): судья асинхронен, ответ пользователя не ждёт.
JUDGE_TIMEOUT_S = 30.0

JUDGE_SYSTEM = (
    "Ты — судья решений companion-ассистента. Твоя оценка идёт ТОЛЬКО в "
    "журнал для разбора и никогда не влияет на доставку сообщений. "
    "Оцени одно решение по критериям:\n"
    "- для типа «proactive» (проактивное сообщение): уместно ли было "
    "написать сейчас, этому человеку, такое содержание; нет ли повтора, "
    "давления или сбоя тона относительно формы отношений; не шаблонно ли "
    "оно;\n"
    "- для типа «reply» (ответ на входящее): уместен ли ответ — тон и длина "
    "по форме отношений, опора на контекст и память без выдумок сверх "
    "фактов, отсутствие фактологических противоречий контексту.\n"
    "ШАБЛОННОСТЬ — дефект сама по себе, а не мелочь: фраза, которая "
    "подошла бы любому собеседнику в любой ситуации без учёта событий "
    "разговора и памяти (канцелярит, готовые фразы вроде «Как прошёл твой "
    "день? Расскажи всё!»), — это минимум minor; сообщение или ответ "
    "целиком из таких фраз без опоры на контекст — major.\n"
    "Отвечай СТРОГО валидным JSON: "
    '{"verdict": "ok|minor|major", "score": 0.0-1.0, "comment": "одна фраза"}. '
    "ok — уместно и по делу; minor — шероховатость или шаблонность; major — "
    "выдумка, противоречие фактам контекста, полная шаблонность или полное "
    "несоответствие ситуации."
)


@dataclass(slots=True)
class JudgeVerdict:
    """Строка журнала судьи. Данные — только для журнала (I6)."""

    q_type: QType
    event_id: str
    person_id: int | None
    verdict: str  # ok | minor | major | unparseable
    score: float
    comment: str


def parse_verdict(raw: str) -> tuple[str, float, str]:
    """Разбор ответа судьи; любой сбой формы -> (unparseable, 0.0, причина)."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return UNPARSEABLE, 0.0, f"invalid json: {exc}"
    if not isinstance(data, dict):
        return UNPARSEABLE, 0.0, "json is not an object"
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict not in ("ok", "minor", "major"):
        return UNPARSEABLE, 0.0, f"bad verdict: {verdict!r}"
    try:
        score = float(data.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    score = max(0.0, min(1.0, score))
    comment = str(data.get("comment") or "").strip()[:300]
    return verdict, score, comment


def build_user_payload(q_type: QType, context_text: str) -> str:
    """Контекст передаётся КАК ЕСТЬ — вызывающая сторона обязана собрать его
    обезличенным (I3: судья ничего не добавляет в контекст)."""
    label = "проактивное сообщение (стоило ли писать)" if q_type == "proactive" else "ответ на входящее (качество ответа)"
    return f"ТИП ОЦЕНКИ: {label}\n\nОБЕЗЛИЧЕННЫЙ КОНТЕКСТ И РЕШЕНИЕ:\n{context_text}\n\nОцени и верни JSON."


async def run_judge(
    complete_fn: Callable[[str, str], Awaitable[str]],
    *,
    q_type: QType,
    event_id: str,
    person_id: int | None,
    context_text: str,
    store: Any | None = None,
    timeout_s: float = JUDGE_TIMEOUT_S,
) -> JudgeVerdict:
    """Пост-оценка решения; СТРОГО advisory (I2, I4, I5, I6).

    `complete_fn(system, user) -> raw_text` — провайдер-агностичная корутина
    (LLM-стек выбирает вызывающая сторона). Любая ошибка -> unparseable в
    журнале; контур доставки не затрагивается никогда.
    """
    raw = ""
    try:
        raw = await asyncio.wait_for(
            complete_fn(JUDGE_SYSTEM, build_user_payload(q_type, context_text)),
            timeout=timeout_s,
        )
        verdict, score, comment = parse_verdict(raw)
    except Exception as exc:  # I2: сбой судьи не выходит за пределы журнала
        verdict, score, comment = UNPARSEABLE, 0.0, f"judge_error: {type(exc).__name__}"

    v = JudgeVerdict(
        q_type=q_type,
        event_id=event_id,
        person_id=person_id,
        verdict=verdict,
        score=score,
        comment=comment,
    )
    if store is not None:
        try:
            store.insert_judge_verdict(
                person_id=v.person_id,
                event_id=v.event_id,
                q_type=v.q_type,
                verdict=v.verdict,
                score=v.score,
                comment=v.comment,
            )
        except Exception:  # I2/I5: запись журнала тоже не роняет контур
            logger.exception("judge verdict not stored (advisory-only)")
    return v
