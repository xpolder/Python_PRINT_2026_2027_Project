"""Сбор вакансий hh.ru: поиск -> карточки -> CSV.

Запуск:
    uv run python collect.py

Полезные варианты:
    uv run python collect.py --search-only      # только выдача, без описаний
    uv run python collect.py --details-only     # догрузить описания
    uv run python collect.py --details-limit 100
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from hh_parser import config
from hh_parser.client import HHBlockedError, HHClient, HHParseError
from hh_parser.parser import (
    normalize_vacancy,
    parse_detail,
    parse_search,
    search_url,
    vacancy_url,
)

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
log = logging.getLogger("collect")

CSV_COLUMNS = [
    "vacancy_id",
    "name",
    "url",
    "source_role",
    "employer_id",
    "employer_name",
    "employer_rating",
    "employer_reviews_count",
    "employer_accredited_it",
    "area_id",
    "area_name",
    "address_city",
    "metro",
    "experience",
    "experience_name",
    "employment_form",
    "work_formats",
    "work_formats_names",
    "schedule",
    "salary_from",
    "salary_to",
    "salary_currency",
    "salary_gross",
    "salary_mode",
    "salary_frequency",
    "salary_from_month",
    "salary_to_month",
    "salary_mid_month",
    "salary_mid_month_gross",
    "professional_role_ids",
    "professional_roles",
    "published_at",
    "responses_count",
    "description_text",
    "description_len",
    "key_skills",
    "valid_to",
    "detail_status",
]

LIST_COLUMNS = [
    "work_formats",
    "work_formats_names",
    "professional_role_ids",
    "professional_roles",
    "key_skills",
]


def read_jsonl(path: Path):
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                log.warning("пропущена битая строка в %s", path)


def append_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")



def write_status(**fields) -> None:
    """Пишет текущий прогресс в logs/status.json — удобно смотреть, не листая лог."""
    LOG_DIR.mkdir(exist_ok=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **fields,
    }
    try:
        (LOG_DIR / "status.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except OSError as exc:
        log.warning("не удалось записать status.json: %s", exc)


def collect_search(client: HHClient, data_dir: Path) -> int:
    """Собирает выдачу по всем IT-ролям, по возможности ровно NUM_VACANCIES."""
    path = data_dir / "search.jsonl"
    existing = list(read_jsonl(path))
    if len(existing) >= config.NUM_VACANCIES:
        log.info("Поиск уже собран: %s вакансий, пропускаю", len(existing))
        return len(existing)

    seen = {row.get("vacancy_id") for row in existing if row.get("vacancy_id")}
    base_target = max(1, config.NUM_VACANCIES // len(config.IT_ROLES))

    info = {
        role_id: {"name": name, "page": 0, "collected": 0, "total": None}
        for role_id, name in config.IT_ROLES.items()
    }

    def fetch_page(role_id: int, limit: int | None = None) -> int:
        st = info[role_id]
        if st["page"] >= config.MAX_PAGES_PER_ROLE:
            return 0
        if st["total"] is not None and st["collected"] >= st["total"]:
            return 0

        url = search_url(role_id, st["page"])
        log.info("GET %s", url)
        state = client.get_state(url)
        vacancies, total = parse_search(state)
        st["total"] = total
        st["page"] += 1

        fresh = []
        for vacancy in vacancies:
            record = normalize_vacancy(vacancy, st["name"])
            vacancy_id = record["vacancy_id"]
            if vacancy_id is None or vacancy_id in seen:
                continue
            seen.add(vacancy_id)
            fresh.append(record)
        if limit is not None:
            fresh = fresh[:limit]
        if fresh:
            append_jsonl(path, fresh)
        st["collected"] += len(fresh)
        return len(fresh)

    log.info("Поиск: цель %s вакансий, по %s на роль", config.NUM_VACANCIES, base_target)

    for role_id, st in info.items():
        while st["collected"] < base_target:
            new = fetch_page(role_id)
            log.info(
                "  %-35s стр. %2s  +%-3s  всего в выдаче %s",
                st["name"][:35], st["page"], new, st["total"],
            )
            if new == 0:
                break

    total = sum(st["collected"] for st in info.values())

    # Если в маленьких ролях вакансий меньше 200 — добираем из крупных.
    while total < config.NUM_VACANCIES:
        progressed = False
        for role_id in sorted(info, key=lambda key: info[key]["total"] or 0, reverse=True):
            if total >= config.NUM_VACANCIES:
                break
            st = info[role_id]
            if st["total"] is not None and st["collected"] >= st["total"]:
                continue
            new = fetch_page(role_id, limit=config.NUM_VACANCIES - total)
            if new:
                total += new
                progressed = True
                log.info("  добор %-25s +%s -> %s", st["name"][:25], new, total)
        if not progressed:
            break

    meta = {
        str(role_id): {
            "name": st["name"],
            "total_in_search": st["total"],
            "collected": st["collected"],
        }
        for role_id, st in info.items()
    }
    (data_dir / "search_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    log.info("Поиск завершён: %s вакансий", total)
    write_status(stage="details_pending", vacancies=total, details_done=0, details_total=total, percent=0)
    return total


def collect_details(client: HHClient, data_dir: Path, limit: int = 0) -> int:
    """Догружает описания и навыки для собранных вакансий."""
    search_path = data_dir / "search.jsonl"
    details_path = data_dir / "details.jsonl"
    records = list(read_jsonl(search_path))
    done = {row.get("vacancy_id") for row in read_jsonl(details_path)}
    todo = [row for row in records if row.get("vacancy_id") not in done]
    if limit:
        todo = todo[:limit]

    if not todo:
        log.info("Описания: всё уже собрано")
        return 0

    log.info("Описания: %s вакансий", len(todo))
    write_status(
        stage="details",
        vacancies=len(records),
        details_done=len(done),
        details_total=len(records),
        percent=round(100 * len(done) / len(records), 1) if records else 0,
    )
    started = time.time()
    saved = 0
    for index, record in enumerate(todo, start=1):
        vacancy_id = record["vacancy_id"]
        try:
            state = client.get_state(vacancy_url(vacancy_id))
            detail = parse_detail(state)
        except HHBlockedError as exc:
            log.error("hh.ru блокирует запросы: %s", exc)
            log.error("Останавливаюсь; при повторном запуске сбор продолжится")
            break
        except HHParseError as exc:
            detail = {
                "vacancy_id": vacancy_id,
                "detail_status": "error",
                "error": str(exc)[:200],
            }
        append_jsonl(details_path, [detail])
        saved += 1

        if index % 25 == 0 or index == len(todo):
            elapsed = time.time() - started
            rate = index / elapsed if elapsed else 0
            left = (len(todo) - index) / rate / 60 if rate else 0
            log.info(
                "  описания %s/%s (%.0f%%), осталось ~%.0f мин | %s",
                index, len(todo), 100 * index / len(todo), left,
                vacancy_url(vacancy_id),
            )
            write_status(
                stage="details",
                vacancies=len(records),
                details_done=len(done) + index,
                details_total=len(records),
                percent=round(100 * (len(done) + index) / len(records), 1),
                eta_minutes=round(left),
            )
    write_status(
        stage="details_done",
        vacancies=len(records),
        details_done=len(done) + saved,
        details_total=len(records),
        percent=round(100 * (len(done) + saved) / len(records), 1) if records else 0,
    )
    return saved


def build_csv(data_dir: Path) -> pd.DataFrame:
    """Склеивает search.jsonl и details.jsonl в vacancies.csv."""
    search = {row["vacancy_id"]: row for row in read_jsonl(data_dir / "search.jsonl")}
    details = {row["vacancy_id"]: row for row in read_jsonl(data_dir / "details.jsonl")}
    rows = []
    for vacancy_id, record in search.items():
        row = dict(record)
        row.update({key: value for key, value in details.get(vacancy_id, {}).items() if key != "vacancy_id"})
        rows.append(row)

    df = pd.DataFrame(rows)
    if df.empty:
        log.warning("Нет данных для CSV")
        return df

    df = df.reindex(columns=CSV_COLUMNS)
    for column in LIST_COLUMNS:
        df[column] = df[column].apply(
            lambda value: "; ".join(str(item) for item in value) if isinstance(value, list) else ""
        )
    path = data_dir / "vacancies.csv"
    df.to_csv(path, index=False, encoding="utf-8-sig")

    write_status(
        stage="done",
        vacancies=len(search),
        details_done=len(details),
        details_total=len(search),
        percent=round(100 * len(details) / len(search), 1) if search else 0,
        csv_rows=len(df),
    )
    salary = int(df["salary_mid_month"].notna().sum())
    log.info(
        "CSV: %s | строк %s | с зарплатой %s (%.0f%%)",
        path, len(df), salary, 100 * salary / len(df) if len(df) else 0,
    )
    return df


def main() -> None:
    parser = argparse.ArgumentParser(description="Сбор вакансий hh.ru")
    parser.add_argument("--search-only", action="store_true", help="только выдача")
    parser.add_argument("--details-only", action="store_true", help="только описания")
    parser.add_argument("--details-limit", type=int, default=0, help="сколько описаний скачать")
    args = parser.parse_args()

    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOG_DIR / "collect.log", encoding="utf-8"),
        ],
    )

    data_dir = BASE_DIR / config.DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    log.info("Старт: %s вакансий, area=%s, period=%s дн.", config.NUM_VACANCIES, config.AREA_ID, config.PERIOD_DAYS)
    write_status(stage="search", vacancies=0, details_done=0, details_total=config.NUM_VACANCIES)
    client = HHClient(delay=config.DELAY_SECONDS, cache_dir=data_dir / "cache")

    if not args.details_only:
        collect_search(client, data_dir)
    if not args.search_only:
        collect_details(client, data_dir, limit=args.details_limit)
    build_csv(data_dir)


if __name__ == "__main__":
    main()
