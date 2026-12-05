"""Same-origin raw audio endpoint; STT only, never runs a chat command."""
from uuid import UUID

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse, Http404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .agent_actions import ActionUnavailable
from .manual_price_edits import EditError
from .stores import owned_store
from .smart_voice import MAX_BYTES, MIN_BYTES, VoiceBusy, recognize, voice_configured


@login_required
@never_cache
@require_POST
def transcribe(request):
    if not (settings.NOSALE_SMART_CHAT_READY and settings.NOSALE_SMART_ACTION_PROPOSALS_READY
            and voice_configured()):
        raise Http404
    if request.user.is_superuser or not request.user.is_active:
        return JsonResponse({"error": "Только кабинет продавца"}, status=403)
    account = owned_store(request, request.headers.get("X-Store-ID"), marketplace="wb")
    if request.headers.get("X-Voice-Consent") != "1":
        return JsonResponse({"error": "Подтвердите отправку записи."}, status=400)
    if request.content_type != "audio/wav":
        return JsonResponse({"error": "Нужен формат WAV."}, status=415)
    try:
        size = int(request.META.get("CONTENT_LENGTH") or 0)
        request_id = UUID(request.headers.get("X-Voice-Request-ID", ""))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Некорректная запись."}, status=400)
    if not MIN_BYTES <= size <= MAX_BYTES:
        return JsonResponse({"error": "Запись слишком короткая или длинная."}, status=413)
    try:
        raw = request.body
        if len(raw) != size:
            raise EditError("Размер записи не совпадает.")
        result = recognize(user_id=request.user.pk, store_id=account.pk, request_id=request_id, raw=raw)
    except RequestDataTooBig:
        return JsonResponse({"error": "Запись слишком длинная."}, status=413)
    except EditError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except VoiceBusy as exc:
        return JsonResponse({"error": str(exc)}, status=429)
    except ActionUnavailable as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    return JsonResponse({"transcript": result})
