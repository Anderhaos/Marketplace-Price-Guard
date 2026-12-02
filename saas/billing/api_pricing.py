"""WB API price-list import and exact entity counting.

This module deliberately supports only the documented XLSX table and a small,
non-executable subset of JSONPath. Missing data is unknown, never zero.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException
from fractions import Fraction
from hashlib import sha256
from io import BytesIO
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


MAX_UPLOAD = 2_000_000
MAX_EXPANDED = 12_000_000
MAX_ROWS = 5000
X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
METHOD = re.compile(r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (/[A-Za-z0-9_./{}-]+)")
FIELD = re.compile(r"\.[A-Za-z_][A-Za-z0-9_]*|\[\*\]")
SEGMENT = re.compile(r"[A-Za-z0-9_.-]+|\{[A-Za-z_][A-Za-z0-9_]*\}")


class PriceListError(ValueError):
    pass


@dataclass(frozen=True)
class ParsedPriceList:
    effective_date: object
    digest: str
    rules: list

    @property
    def package_count(self):
        return len({r["package"] for r in self.rules})


def _xml(z, name):
    info = z.getinfo(name)
    if info.file_size > MAX_EXPANDED:
        raise PriceListError("Слишком большой XML в прайсе.")
    data = z.read(info)
    # The supported OOXML format needs neither declarations of entities nor DTD.
    # Reject UTF-16/NUL too, so declarations cannot bypass the byte check.
    if b"\x00" in data or b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise PriceListError("Недопустимый XML в прайсе.")
    return ET.fromstring(data)


def _text(element):
    return "".join(t.text or "" for t in element.iter(X + "t"))


def _rows(z):
    book = _xml(z, "xl/workbook.xml")
    rels = _xml(z, "xl/_rels/workbook.xml.rels")
    targets = {r.attrib["Id"]: r for r in rels.findall(REL + "Relationship")}
    sheets = [s for s in book.iter(X + "sheet") if s.get("name", "").startswith("Прайс-лист WB API")]
    if len(sheets) != 1:
        raise PriceListError("Не найден единственный лист «Прайс-лист WB API».")
    relation = targets[sheets[0].attrib[R + "id"]]
    if relation.get("TargetMode") == "External":
        raise PriceListError("Внешние ссылки в прайсе не поддерживаются.")
    target = relation.attrib["Target"]
    path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
    if not re.fullmatch(r"xl/worksheets/[A-Za-z0-9_.-]+\.xml", path):
        raise PriceListError("Некорректный путь листа.")
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        shared = [_text(si) for si in _xml(z, "xl/sharedStrings.xml").findall(X + "si")]
    sheet = _xml(z, path)
    result = {}
    for row in sheet.iter(X + "row"):
        number = int(row.attrib["r"])
        if not 1 <= number <= MAX_ROWS or number in result:
            raise PriceListError("Некорректная нумерация строк.")
        values = {}
        for cell in row.findall(X + "c"):
            coordinate = cell.get("r", "")
            match = re.fullmatch(r"([A-G])(\d+)", coordinate)
            if not match:
                continue
            if int(match[2]) != number or match[1] in values:
                raise PriceListError("Некорректная ячейка.")
            if cell.find(X + "f") is not None:
                raise PriceListError("Формулы в прайсе не поддерживаются.")
            value = cell.findtext(X + "v", default="")
            if cell.get("t") == "s":
                index = int(value)
                if not 0 <= index < len(shared):
                    raise PriceListError("Некорректная ссылка на строку.")
                value = shared[index]
            elif cell.get("t") == "inlineStr":
                value = _text(cell)
            elif cell.get("t") in ("e", "b"):
                raise PriceListError("Недопустимое значение в прайсе.")
            if len(value) > 1024:
                raise PriceListError("Слишком длинное значение в прайсе.")
            values[match[1]] = value.strip()
        result[number] = values
    return result


def _integer(value):
    num = Decimal(value)
    if not num.is_finite() or num != num.to_integral_value() or not 1 <= num <= 1_000_000_000:
        raise PriceListError("Некорректный размер пакета или цена.")
    return int(num)


def _selector_tokens(selector):
    if not isinstance(selector, str) or not selector.startswith("$") or len(selector) > 200:
        raise PriceListError("Неподдерживаемый селектор сущностей.")
    tokens = FIELD.findall(selector[1:])
    if not tokens or "".join(tokens) != selector[1:] or tokens[-1] != "[*]":
        raise PriceListError("Неподдерживаемый селектор сущностей.")
    return tokens


def parse_wb_price_list(data):
    """Parse original WB workbook; no formulas, network, extraction or eval."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD:
        raise PriceListError("Загрузите XLSX размером до 2 МБ.")
    try:
        with ZipFile(BytesIO(data)) as z:
            infos = z.infolist()
            if len(infos) > 256 or len({i.filename for i in infos}) != len(infos) or sum(i.file_size for i in infos) > MAX_EXPANDED:
                raise PriceListError("Недопустимый размер или структура XLSX.")
            rows = _rows(z)
        head = rows.get(6, {})
        expected = ("Название пакета", "API-метод", "Тип списания сущностей",
                    "Область подсчёта", "Объект в API", "Размер пакета, шт.", "Цена пакета, руб.")
        if tuple(head.get(k, "").strip() for k in "ABCDEFG") != expected:
            raise PriceListError("Структура таблицы WB изменилась. Импорт остановлен.")
        effective = datetime.strptime(rows[2]["B"], "%d.%m.%Y").date()
        if rows.get(1, {}).get("A") != f"Прайс-лист WB API от {effective:%d.%m.%Y}":
            raise PriceListError("Дата в заголовке не совпадает с датой действия.")
        rules = []
        packages = {}
        seen = set()
        package = None
        for number, row in sorted(rows.items()):
            if number <= 6 or not any(row.values()):
                continue
            if row.get("A"):
                package = row["A"]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", package) or package in packages:
                    raise PriceListError("Повторный или некорректный пакет.")
                packages[package] = (_integer(row["F"]), _integer(Decimal(row["G"]) * 100))
            elif row.get("F") or row.get("G"):
                raise PriceListError("Размер и цена без названия пакета.")
            method = METHOD.fullmatch(row.get("B", ""))
            if not package or method is None:
                raise PriceListError(f"Некорректный метод в строке {number}.")
            verb, path = method.groups()
            if any(not SEGMENT.fullmatch(s) or s in (".", "..") for s in path[1:].split("/")):
                raise PriceListError("Некорректный путь API.")
            canonical = re.sub(r"\{[^}]+\}", "{}", path)
            key = (verb, canonical)
            if key in seen:
                raise PriceListError("Неоднозначный метод в прайсе.")
            seen.add(key)
            basis = row.get("C", "")
            selector = row.get("E", "")
            scope = row.get("D", "")
            if basis == "За количество вызовов метода" and not selector and not scope:
                basis = "call"
            elif basis == "За количество сущностей" and scope in ("В запросе", "В ответе"):
                _selector_tokens(selector)
                basis = "request" if scope == "В запросе" else "response"
            else:
                raise PriceListError("Неподдерживаемый способ списания.")
            size, kopecks = packages[package]
            rules.append(dict(package=package, method=verb, path=path, basis=basis,
                              selector=selector, size=size, price_kopecks=kopecks))
        if not rules:
            raise PriceListError("Прайс не содержит методов.")
        return ParsedPriceList(effective, sha256(data).hexdigest(), rules)
    except PriceListError:
        raise
    except (BadZipFile, ET.ParseError, KeyError, ValueError, IndexError, TypeError, DecimalException, OSError, RuntimeError) as exc:
        raise PriceListError("Не удалось прочитать структуру XLSX WB.") from exc


def match_rule(rules, method, path):
    """Exact match wins; template paths only match whole non-empty segments."""
    exact = [r for r in rules if r["method"] == method and r["path"] == path]
    if exact:
        return exact[0]
    matches = []
    for rule in rules:
        if rule["method"] != method or "{" not in rule["path"]:
            continue
        pattern = "/".join(r"[^/]+" if s.startswith("{") else re.escape(s)
                           for s in rule["path"].split("/"))
        if re.fullmatch(pattern, path):
            matches.append(rule)
    if len(matches) > 1:
        raise PriceListError("Неоднозначный шаблон метода.")
    return matches[0] if matches else None


def entity_count(selector, data):
    """Return integer count or None for missing/malformed shape, not guessed zero."""
    values = [data]
    for token in _selector_tokens(selector):
        next_values = []
        for value in values:
            if token == "[*]":
                if not isinstance(value, list):
                    return None
                next_values.extend(value)
            else:
                field = token[1:]
                if not isinstance(value, dict) or field not in value:
                    return None
                next_values.append(value[field])
        values = next_values
    return len(values)


def charge_units(rule, status, request_data=None, response_data=None):
    if status is None:
        return None  # transport outcome may be unknown
    if not 200 <= status < 300:
        return 0
    if rule["basis"] == "call":
        return 1
    return entity_count(rule["selector"], request_data if rule["basis"] == "request" else response_data)


def marginal_kopecks(rule, units):
    """Fraction, not rounded per entity; aggregate before converting to display money."""
    if units is None:
        return None
    if type(units) is not int or units < 0:
        raise ValueError("Invalid unit count")
    return Fraction(rule["price_kopecks"] * units, rule["size"])
