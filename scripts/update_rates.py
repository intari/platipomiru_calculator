#!/usr/bin/env python3
"""Обновляет data/rates.json курсами ЦБ РФ. Запускать локально перед деплоем.

Дата курса берётся из ответа ЦБ (атрибут Date корневого элемента XML_daily.asp),
а не из локальных часов. Это важно: ЦБ не публикует новый курс в выходные и
праздники, поэтому date.today() в субботу записал бы субботнюю дату с курсом
пятницы — файл выглядел бы свежее, чем есть.

Формат на выходе идентичен тому, что пишет .github/workflows/update-rates.yml
(JSON indent=2, перевод строки в конце), чтобы ручной запуск и CI не создавали
ложных diff'ов.
"""
import json
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
TIMEOUT = 20
ATTEMPTS = 6

# Разумные границы: защита от «усохшего» или подменённого ответа.
RATE_BOUNDS = {"USD": (20.0, 300.0), "EUR": (20.0, 400.0)}
RATIO_BOUNDS = (0.7, 2.5)  # EUR/USD


class CbrError(RuntimeError):
    """Не удалось получить или разобрать ответ ЦБ."""


def fetch_cbr_xml(attempts: int = ATTEMPTS) -> bytes:
    """Скачивает XML ЦБ с ретраями. cbr.ru периодически отдаёт пустое/битое."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(
                CBR_URL,
                timeout=TIMEOUT,
                headers={"User-Agent": "platipomiru-calculator/1.0"},
            )
            resp.raise_for_status()
            # ЦБ отдаёт windows-1251; декодируем явно, не доверяя заголовку.
            body = resp.content
            if b"<ValCurs" not in body:
                raise CbrError("в ответе нет корневого элемента ValCurs")
            return body
        except (requests.RequestException, CbrError) as exc:
            last = exc
            print(f"  попытка {attempt}/{attempts}: {exc}", file=sys.stderr)
            if attempt < attempts:
                time.sleep(attempt * 2)
    raise CbrError(f"не удалось получить курс ЦБ за {attempts} попыток: {last}")


def parse_cbr(body: bytes) -> dict:
    """Разбирает XML ЦБ. Возвращает {date, usd, eur}.

    Дата берётся из атрибута Date корневого ValCurs (формат DD.MM.YYYY) и
    приводится к ISO. Значение Value делится на Nominal: ЦБ указывает курс
    за Nominal единиц (для USD/EUR это 1, но для JPY, например, 100).
    """
    text = body.decode("windows-1251", errors="replace")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise CbrError(f"битый XML от ЦБ: {exc}") from exc

    if root.tag != "ValCurs":
        raise CbrError(f"неожиданный корневой элемент: {root.tag}")

    raw_date = (root.get("Date") or "").strip()
    if not raw_date:
        raise CbrError("в ответе ЦБ отсутствует атрибут Date")

    try:
        rate_date = datetime.strptime(raw_date, "%d.%m.%Y").date()
    except ValueError as exc:
        raise CbrError(f"неразборчивая дата курса: {raw_date!r}") from exc

    values = {}
    for valute in root.findall("Valute"):
        code_el = valute.find("CharCode")
        value_el = valute.find("Value")
        nominal_el = valute.find("Nominal")
        if code_el is None or value_el is None:
            continue
        code = (code_el.text or "").strip()
        if code not in RATE_BOUNDS:
            continue
        try:
            nominal = int((nominal_el.text or "1").strip()) if nominal_el is not None else 1
            value = float((value_el.text or "").replace(",", ".").strip())
        except ValueError as exc:
            raise CbrError(f"неразборчивое значение для {code}") from exc
        if nominal <= 0:
            raise CbrError(f"некорректный Nominal для {code}: {nominal}")
        values[code] = value / nominal

    missing = [c for c in ("USD", "EUR") if c not in values]
    if missing:
        raise CbrError(f"в ответе нет курсов: {', '.join(missing)}")

    return {"date": rate_date, "usd": values["USD"], "eur": values["EUR"]}


def validate(rates: dict) -> None:
    """Проверяет, что курс правдоподобен. Ничего не меняет — только бросает."""
    for code, key in (("USD", "usd"), ("EUR", "eur")):
        low, high = RATE_BOUNDS[code]
        if not (low < rates[key] < high):
            raise CbrError(f"{code} вне разумных границ: {rates[key]}")

    ratio = rates["eur"] / rates["usd"]
    low, high = RATIO_BOUNDS
    if not (low < ratio < high):
        raise CbrError(f"EUR/USD неправдоподобен: {ratio:.3f}")

    tomorrow = date.today() + timedelta(days=1)
    if rates["date"] > tomorrow:
        raise CbrError(f"дата курса в будущем: {rates['date']}")


def build_payload(rates: dict) -> dict:
    """Собирает JSON в том же порядке ключей, что и workflow (jq)."""
    return {
        "date": rates["date"].isoformat(),
        "usd": rates["usd"],
        "eur": rates["eur"],
        "source": "cbr.ru",
    }


def main() -> int:
    try:
        body = fetch_cbr_xml()
        rates = parse_cbr(body)
        validate(rates)
    except CbrError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

    data_dir = Path(__file__).parent.parent / "data"
    data_dir.mkdir(exist_ok=True)
    out = data_dir / "rates.json"

    payload = build_payload(rates)
    # Перевод строки в конце — как у `jq -r` в workflow, чтобы файлы совпадали
    # побайтово и ручной запуск не создавал ложный diff.
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(
        f"Обновлено: {payload['date']}  "
        f"USD={payload['usd']:.4f}  EUR={payload['eur']:.4f}  → {out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
