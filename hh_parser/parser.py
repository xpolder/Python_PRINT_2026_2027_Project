"""Разбор страниц hh.ru в плоские записи для CSV/JSONL."""

from __future__ import annotations

import html
import re
from urllib.parse import urlencode

from . import config
from .client import BASE_URL, HHParseError

EXPERIENCE_NAMES = {
    "noExperience": "Нет опыта",
    "between1And3": "1–3 года",
    "between3And6": "3–6 лет",
    "moreThan6": "Более 6 лет",
}

FORMAT_NAMES = {
    "ON_SITE": "Офис",
    "REMOTE": "Удалённо",
    "HYBRID": "Гибрид",
    "FIELD_WORK": "Разъездная",
}


def search_url(role_id: int, page: int = 0) -> str:
    """Ссылка на страницу поиска вакансий."""
    params = {
        "professional_role": role_id,
        "area": config.AREA_ID,
        "items_on_page": config.PAGE_SIZE,
        "page": page,
        "order_by": "publication_time",
        "search_period": config.PERIOD_DAYS,
    }
    return f"{BASE_URL}/search/vacancy?{urlencode(params)}"


def vacancy_url(vacancy_id: int | str) -> str:
    return f"{BASE_URL}/vacancy/{vacancy_id}"


def html_to_text(raw: str) -> str:
    """HTML описания -> обычный текст."""
    if not raw:
        return ""
    text = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    text = re.sub(r"(?i)</(p|div|li|h[1-6]|tr)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    lines = []
    for line in text.splitlines():
        line = re.sub(r"[ \t\u00a0]+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _flatten(values, key: str) -> list:
    """hh.ru отдаёт списки вида [{"workFormatsElement": ["REMOTE"]}]."""
    result: list = []
    for item in values or []:
        if isinstance(item, dict):
            inner = item.get(key)
            if isinstance(inner, list):
                result.extend(inner)
            elif inner is not None:
                result.append(inner)
        elif item is not None:
            result.append(item)
    return result


def parse_search(state: dict) -> tuple[list[dict], int]:
    """Возвращает (вакансии со страницы, всего найдено)."""
    if state.get("errorCode"):
        raise HHParseError(f"hh.ru вернул errorCode={state['errorCode']}")
    result = state.get("vacancySearchResult")
    if not isinstance(result, dict):
        raise HHParseError("Нет vacancySearchResult — изменилась вёрстка")
    return result.get("vacancies") or [], _int(result.get("totalResults")) or 0


def parse_salary(comp: dict | None) -> dict:
    """Зарплата из карточки: диапазон, валюта, gross/net, приведение к месяцу."""
    empty = {
        "salary_from": None,
        "salary_to": None,
        "salary_currency": None,
        "salary_gross": None,
        "salary_mode": None,
        "salary_frequency": None,
        "salary_from_month": None,
        "salary_to_month": None,
        "salary_mid_month": None,
        "salary_mid_month_gross": None,
    }
    if not comp or "noCompensation" in comp:
        return empty

    salary_from = _int(comp.get("from"))
    salary_to = _int(comp.get("to"))
    if salary_from is None and salary_to is None:
        return empty

    mode = comp.get("mode") or "MONTH"
    gross = comp.get("gross")
    gross = bool(gross) if gross is not None else None

    # В месяц пересчитываем только MONTH: день/час/смена — другие единицы.
    from_month = salary_from if mode == "MONTH" else None
    to_month = salary_to if mode == "MONTH" else None
    if from_month is not None and to_month is not None:
        mid = (from_month + to_month) // 2
    else:
        mid = from_month if from_month is not None else to_month

    def to_gross(value: int | None) -> int | None:
        if value is None or gross is None:
            return None
        return value if gross else round(value / 0.87)  # gross=false — «на руки»

    return {
        "salary_from": salary_from,
        "salary_to": salary_to,
        "salary_currency": comp.get("currencyCode") or "RUR",
        "salary_gross": gross,
        "salary_mode": mode,
        "salary_frequency": comp.get("frequency"),
        "salary_from_month": from_month,
        "salary_to_month": to_month,
        "salary_mid_month": mid,
        "salary_mid_month_gross": to_gross(mid),
    }


def normalize_vacancy(vacancy: dict, source_role: str) -> dict:
    """Одна вакансия из выдачи -> строка датасета."""
    company = vacancy.get("company") or {}
    reviews = company.get("employerReviews") or {}
    area = vacancy.get("area") or {}
    address = vacancy.get("address") if isinstance(vacancy.get("address"), dict) else {}
    metros = ((address or {}).get("metroStations") or {}).get("metro") or []
    metro = metros[0].get("name") if metros and isinstance(metros[0], dict) else None

    role_ids = sorted({_int(r) for r in _flatten(vacancy.get("professionalRoleIds"), "professionalRoleId")})
    role_ids = [int(r) for r in role_ids if r is not None]
    work_formats = _flatten(vacancy.get("workFormats"), "workFormatsElement")
    experience = vacancy.get("workExperience")

    return {
        "vacancy_id": _int(vacancy.get("vacancyId")),
        "name": vacancy.get("name"),
        "url": (vacancy.get("links") or {}).get("desktop") or vacancy_url(vacancy.get("vacancyId")),
        "source_role": source_role,
        "employer_id": _int(company.get("id")),
        "employer_name": company.get("name"),
        "employer_rating": _float(reviews.get("totalRating")),
        "employer_reviews_count": _int(reviews.get("reviewsCount")),
        "employer_accredited_it": bool(company.get("accreditedITEmployer")),
        "area_id": _int(area.get("@id")),
        "area_name": area.get("name"),
        "address_city": (address or {}).get("city"),
        "metro": metro,
        "experience": experience,
        "experience_name": EXPERIENCE_NAMES.get(experience, experience),
        "employment_form": vacancy.get("employmentForm"),
        "work_formats": work_formats,
        "work_formats_names": [FORMAT_NAMES.get(f, f) for f in work_formats],
        "schedule": vacancy.get("@workSchedule"),
        **parse_salary(vacancy.get("compensation")),
        "professional_role_ids": role_ids,
        "professional_roles": [config.IT_ROLES.get(r, str(r)) for r in role_ids],
        "published_at": (vacancy.get("publicationTime") or {}).get("$"),
        "responses_count": _int(vacancy.get("responsesCount")),
        "description_text": None,
        "description_len": None,
        "key_skills": [],
        "valid_to": None,
    }


def parse_detail(state: dict) -> dict:
    """Страница вакансии -> описание, навыки, срок действия."""
    if state.get("errorCode"):
        raise HHParseError(f"hh.ru вернул errorCode={state['errorCode']}")
    full = (state.get("vacancyView") or {}).get("vacancyFull") or {}
    vacancy = full.get("vacancy")
    if not isinstance(vacancy, dict):
        raise HHParseError("Нет vacancyView.vacancyFull.vacancy")

    description = html_to_text(vacancy.get("description") or "")
    skills = [str(s).strip() for s in (vacancy.get("keySkills") or []) if str(s).strip()]
    status = vacancy.get("status") or {}
    if status.get("archived"):
        detail_status = "archived"
    elif status.get("disabled"):
        detail_status = "disabled"
    else:
        detail_status = "active"

    return {
        "vacancy_id": _int(vacancy.get("vacancyId")),
        "description_text": description,
        "description_len": len(description),
        "key_skills": skills,
        "valid_to": vacancy.get("validToTimeIso"),
        "detail_status": detail_status,
    }
