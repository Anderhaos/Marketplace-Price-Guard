"""Bounded Russian STT adapter; audio and transcript are not persisted.

GigaAM-compatible raw WAV protocol reused from TV Launcher, with independent
NoSale service credentials. This is not the TV intent/pairing gateway.
"""
import io
import json
import re
import struct
from datetime import timedelta
from urllib.parse import urlsplit
from urllib.request import Request, ProxyHandler, build_opener
from urllib.error import URLError, HTTPError
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from billing.models import OwnerAISettings
from .ai_gateway import NoRedirect
from .ai_safety import contains_credential
from .agent_actions import ActionUnavailable
from .manual_price_edits import EditError
from .models import AssistantAIRequest
from .smart_chat import _gate

RATE = 16000
MAX_SECONDS = 12
MAX_BYTES = 44 + RATE * 2 * MAX_SECONDS
MIN_BYTES = 44 + RATE * 2 // 5
# Existing GigaAM has one inference slot. Do not let voice occupy all web workers.
VOICE_LEASE_SECONDS = 45


class VoiceBusy(ActionUnavailable):
    pass


def _config():
    url = getattr(settings, "NOSALE_STT_URL", "")
    token = getattr(settings, "NOSALE_STT_TOKEN", "")
    reserve = getattr(settings, "NOSALE_STT_RESERVE_KOPEKS", 0)
    try:
        parts = urlsplit(url)
        valid = (parts.scheme == "https" and parts.hostname and not parts.username
                 and not parts.password and parts.path == "/v1/audio/transcriptions"
                 and not parts.query and not parts.fragment and parts.port in (None, 443))
    except (ValueError, TypeError):
        valid = False
    if not (getattr(settings, "NOSALE_SMART_VOICE_READY", False)
            and getattr(settings, "NOSALE_STT_COST_CAP_CONFIRMED", False)
            and valid and isinstance(token, str) and len(token) >= 32
            and not any(ch.isspace() for ch in token)
            and type(reserve) is int and reserve > 0):
        return None
    return url, token, reserve


def voice_configured():
    return _config() is not None


def validate_wav(raw):
    """Only our canonical 44-byte WAV header, mono PCM16 16 kHz, <=12s.
    Reject arbitrary RIFF metadata, compressed data and mismatched length.
    """
    if type(raw) is not bytes or not MIN_BYTES <= len(raw) <= MAX_BYTES or len(raw) % 2:
        raise EditError("Запись должна длиться от 0,2 до 12 секунд.")
    try:
        header = struct.unpack("<4sI4s4sIHHIIHH4sI", raw[:44])
    except struct.error as exc:
        raise EditError("Некорректная запись.") from exc
    if header != (b"RIFF", len(raw)-8, b"WAVE", b"fmt ", 16, 1, 1, RATE, RATE*2, 2, 16, b"data", len(raw)-44):
        raise EditError("Неподдерживаемый формат записи.")
    if not any(raw[44:]):
        raise EditError("Запись пустая.")
    return raw


def _provider(raw, config):
    url, token, _ = config
    req = Request(url, data=raw, method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "audio/wav",
        "Accept": "application/json",
    })
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=22) as response:
            if response.status != 200:
                raise ValueError("STT status")
            payload = response.read(8193)
        if len(payload) > 8192:
            raise ValueError("STT size")
        result = json.loads(payload)
        value = result.get("text") if isinstance(result, dict) else None
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 400 or contains_credential(value):
            raise ValueError("STT text")
        return value.strip()
    except HTTPError as exc:
        if exc.code == 429:
            raise VoiceBusy("Сервер распознавания занят. Повторите запись или введите текст.") from exc
        raise ActionUnavailable("Не удалось распознать речь. Повторите запись или введите текст.") from exc
    except (URLError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise ActionUnavailable("Не удалось распознать речь. Повторите запись или введите текст.") from exc


# Normalize only explicit, unambiguous canonical cardinal groups next to units.
# Never infer articles from a title, split arbitrary digit groups, or execute.
_UNITS = {word: n for n, word in enumerate(
    "ноль один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать".split())}
_UNITS.update({"одна": 1, "две": 2})
_TENS = {word: 20+i*10 for i, word in enumerate("двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто".split())}
_HUNDREDS = {word: (i+1)*100 for i, word in enumerate("сто двести триста четыреста пятьсот шестьсот семьсот восемьсот девятьсот".split())}
_SCALES = {"тысяча": 1000, "тысячи": 1000, "тысяч": 1000, "миллион": 1000000, "миллиона": 1000000, "миллионов": 1000000}
_WORDS = set(_UNITS) | set(_TENS) | set(_HUNDREDS) | set(_SCALES)
_RUN = re.compile(r"(?<![а-яё])(?:" + "|".join(sorted(_WORDS, key=lambda x: (-len(x), x))) + r")(?:\s+(?:" + "|".join(sorted(_WORDS, key=lambda x: (-len(x), x))) + r"))*(?![а-яё])", re.I)


def _small(words):
    if not words:
        return None
    result = 0
    if words and words[0] in _HUNDREDS:
        result += _HUNDREDS[words.pop(0)]
    if words and words[0] in _TENS:
        result += _TENS[words.pop(0)]
        if words and 1 <= _UNITS.get(words[0], -1) <= 9:
            result += _UNITS[words.pop(0)]
    elif words and words[0] in _UNITS:
        number = _UNITS[words.pop(0)]
        if number == 0 and result:
            return None
        result += number
    return None if words else result


def _cardinal(phrase):
    group, total, last = [], 0, 10**12
    for word in phrase.lower().split():
        if word in _SCALES:
            scale = _SCALES[word]
            amount = _small(group[:])
            if amount is None or amount <= 0 or scale >= last:
                return None
            total += amount*scale
            last, group = scale, []
        else:
            group.append(word)
    if group:
        amount = _small(group[:])
        if amount is None:
            return None
        total += amount
    return total if total <= 2147483647 else None


def normalize_transcript(text):
    def replace(match):
        prefix, suffix = text[:match.start()], text[match.end():]
        # Limit normalization to clear target units or explicit article marker.
        if not (re.match(r"\s*(?:(?:рубл(?:ей|я|ь)|процент(?:ов|а)?)\b|%)", suffix, re.I)
                or re.search(r"\b(?:артикул|wb|вб)\s*[:№]?\s*$", prefix, re.I)):
            return match.group()
        # A partial phrase adjacent to decimal/digit/negation is ambiguous.
        if re.search(r"(?:\d|минус|точка|запятая|целых)\s*$", prefix, re.I) or re.match(r"\s*(?:\d|целых|с половиной|тысячных|десятых|сотых)", suffix, re.I):
            return match.group()
        value = _cardinal(match.group())
        return str(value) if value is not None else match.group()
    return _RUN.sub(replace, text)


def recognize(*, user_id, store_id, request_id, raw):
    if not isinstance(request_id, UUID):
        raise EditError("Некорректный идентификатор записи.")
    config = _config()
    if not config:
        raise ActionUnavailable("Голосовое управление недоступно.")
    validate_wav(raw)
    with transaction.atomic():
        account, _, consent = _gate(user_id, store_id, locked=True)
        policy = OwnerAISettings.objects.select_for_update().get(pk=1)
        if not policy.ready_for_gateway or not policy.ai_platform_cost_cap_confirmed:
            raise ActionUnavailable("AI отключён.")
        if AssistantAIRequest.objects.filter(account=account, request_id=request_id).exists():
            raise EditError("Запись уже обработана. Начните новую.")
        now = timezone.now()
        if AssistantAIRequest.objects.filter(source="voice", status="reserved",
                created_at__gte=now-timedelta(seconds=VOICE_LEASE_SECONDS)).exists():
            raise VoiceBusy("Распознавание занято. Повторите чуть позже или введите текст.")
        voice = AssistantAIRequest.objects.filter(source="voice", created_at__gte=now-timedelta(days=1))
        daily = min(60, max(0, settings.NOSALE_STT_DAILY_LIMIT))
        global_daily = min(10000, max(0, settings.NOSALE_STT_GLOBAL_DAILY_LIMIT))
        if (voice.filter(user_id=user_id).count() >= daily or voice.count() >= global_daily
                or voice.filter(user_id=user_id, created_at__gte=now-timedelta(minutes=1)).count() >= 3):
            raise ActionUnavailable("Лимит голосовых команд исчерпан.")
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        spent = AssistantAIRequest.objects.filter(created_at__gte=month).aggregate(total=Sum("reserved_kopeks"))["total"] or 0
        if spent + config[2] > policy.monthly_budget_kopeks:
            raise ActionUnavailable("Бюджет распознавания исчерпан.")
        receipt = AssistantAIRequest.objects.create(user_id=user_id, account=account,
            request_id=request_id, source="voice", model_id="gigaam/stt", reserved_kopeks=config[2])
        policy_revision, consent_revision = policy.updated_at, consent.revision
    try:
        # No raw audio, transcript or error body written into DB or logs.
        value = normalize_transcript(_provider(raw, config))
        with transaction.atomic():
            _, policy, consent = _gate(user_id, store_id, locked=True)
            if policy.updated_at != policy_revision or consent.revision != consent_revision or _config() != config:
                raise ActionUnavailable("Разрешения изменились. Запись отброшена.")
            receipt.status = "success"
            receipt.save(update_fields=["status"])
        return value
    except Exception:
        AssistantAIRequest.objects.filter(pk=receipt.pk).update(status="failed")
        raise
