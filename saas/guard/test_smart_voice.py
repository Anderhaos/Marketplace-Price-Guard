from datetime import timedelta
import io
import json
import struct
import wave
from unittest.mock import patch, Mock
from urllib.error import HTTPError
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase, SimpleTestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant, OwnerAISettings
from .agent_actions import ActionUnavailable, set_action_consent
from .manual_price_edits import EditError
from .models import GuardAccount, AssistantAIRequest, AssistantMessage, SmartActionProposal, WBManualPriceEdit
from .smart_voice import validate_wav, normalize_transcript, recognize, voice_configured, _provider, VoiceBusy


def wav(seconds=1, silent=False):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<h", 0 if silent else 1000)*int(16000*seconds))
    return out.getvalue()


class VoiceFormatTests(SimpleTestCase):
    def test_strict_wav(self):
        self.assertEqual(validate_wav(wav()), wav())
        for data in (b"", wav(.1), wav(13), wav(silent=True), wav()[:-2],
                     wav()[:24]+struct.pack("<I", 8000)+wav()[28:]):
            with self.subTest(length=len(data)), self.assertRaises(EditError):
                validate_wav(data)

    def test_russian_cardinals_preserve_ambiguity(self):
        self.assertEqual(normalize_transcript("Артикул 101 цена две тысячи пятьсот рублей скидка пятнадцать процентов"),
                         "Артикул 101 цена 2500 рублей скидка 15 процентов")
        self.assertEqual(normalize_transcript("артикул сто один цена 2500"), "артикул 101 цена 2500")
        self.assertEqual(normalize_transcript("скидка один пять процентов"), "скидка один пять процентов")
        self.assertEqual(normalize_transcript("минус пять рублей"), "минус пять рублей")
        self.assertEqual(normalize_transcript("скидка пятнадцать %"), "скидка 15 %")
        self.assertEqual(normalize_transcript("сумка три медведя"), "сумка три медведя")

    @override_settings(NOSALE_SMART_VOICE_READY=True,NOSALE_STT_COST_CAP_CONFIRMED=True,
        NOSALE_STT_RESERVE_KOPEKS=1,NOSALE_STT_TOKEN="s"*32,
        NOSALE_STT_URL="http://example.test/v1/audio/transcriptions")
    def test_only_tls(self):
        self.assertFalse(voice_configured())

    def test_provider_raw_audio_and_bounded_result(self):
        response = Mock(status=200)
        response.read.return_value = json.dumps({"text":"артикул 101"}).encode()
        with patch("guard.smart_voice.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value = response
            config = ("https://example.test/v1/audio/transcriptions","s"*32,1)
            self.assertEqual(_provider(wav(),config),"артикул 101")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.data,wav())
            self.assertEqual(request.get_header("Authorization"),"Bearer "+"s"*32)
            self.assertEqual(request.get_header("Content-type"),"audio/wav")
            response.read.return_value = json.dumps({"text":"token: abcdefghijklmnopqrstuvwxyz"}).encode()
            with self.assertRaises(ActionUnavailable):
                _provider(wav(),config)


@override_settings(NOSALE_SMART_CHAT_READY=True,NOSALE_SMART_ACTION_PROPOSALS_READY=True,
    NOSALE_SMART_VOICE_READY=True,NOSALE_STT_COST_CAP_CONFIRMED=True,
    NOSALE_STT_URL="https://example.test/v1/audio/transcriptions",NOSALE_STT_TOKEN="s"*32,
    NOSALE_STT_RESERVE_KOPEKS=10,NOSALE_STT_DAILY_LIMIT=2,NOSALE_STT_GLOBAL_DAILY_LIMIT=3,
    SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False)
class VoiceScopeTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="voice-seller")
        self.other=User.objects.create_user(username="voice-foreign")
        self.account=GuardAccount.objects.create(user=self.user)
        self.foreign=GuardAccount.objects.create(user=self.other)
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="voice-test",
            plan="smart",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"ai_enabled":True,"gateway_model_id":"test",
            "monthly_budget_kopeks":100,"ai_platform_cost_cap_confirmed":True})
        self.scope={"user_id":self.user.pk,"store_id":self.account.pk}
        self.client.force_login(self.user)

    def consent(self,enabled=True):
        return set_action_consent(**self.scope,enabled=enabled)

    def post(self, **headers):
        values={"X-Store-ID":str(self.account.pk),"X-Voice-Consent":"1","X-Voice-Request-ID":str(uuid4())}
        return self.client.post(reverse("smart_voice"),data=wav(),content_type="audio/wav",headers=values|headers)

    @patch("guard.smart_voice._provider",return_value="артикул 101 цена две тысячи пятьсот рублей")
    def test_explicit_consent_owned_scope_and_no_execution(self,provider):
        self.assertEqual(self.post().status_code,403)
        self.consent()
        self.assertEqual(self.post(**{"X-Store-ID":str(self.foreign.pk)}).status_code,404)
        self.assertEqual(self.post(**{"X-Voice-Consent":"0"}).status_code,400)
        self.assertEqual(self.post(**{"X-Voice-Request-ID":"bad"}).status_code,400)
        secure=Client(enforce_csrf_checks=True)
        secure.force_login(self.user)
        self.assertEqual(secure.post(reverse("smart_voice"),data=wav(),content_type="audio/wav",
            headers={"X-Store-ID":str(self.account.pk)}).status_code,403)
        provider.assert_not_called()
        key=str(uuid4())
        response=self.post(**{"X-Voice-Request-ID":key})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json(),{"transcript":"артикул 101 цена 2500 рублей"})
        self.assertEqual(self.post(**{"X-Voice-Request-ID":key}).status_code,400)
        provider.assert_called_once()
        receipt=AssistantAIRequest.objects.get(source="voice")
        self.assertEqual(receipt.status,"success")
        self.assertEqual(receipt.reserved_kopeks,10)
        self.assertFalse(AssistantMessage.objects.exists())
        self.assertFalse(SmartActionProposal.objects.exists())
        self.assertFalse(WBManualPriceEdit.objects.exists())

    @patch("guard.smart_voice._provider",return_value="товар")
    def test_budget_and_daily_limits(self,provider):
        self.consent()
        self.assertEqual(self.post().status_code,200)
        self.assertEqual(self.post().status_code,200)
        self.assertEqual(self.post().status_code,403)
        self.assertEqual(provider.call_count,2)

    @patch("guard.smart_voice._provider")
    def test_revocation_while_recognizing(self,provider):
        self.consent()
        def revoke(*args):
            self.consent(False)
            return "артикул 101"
        provider.side_effect=revoke
        response=self.post()
        self.assertEqual(response.status_code,403)
        self.assertNotIn("артикул",response.content.decode())
        self.assertEqual(AssistantAIRequest.objects.get(source="voice").status,"failed")

    @override_settings(NOSALE_SMART_VOICE_READY=False)
    @patch("guard.smart_voice._provider")
    def test_disabled(self,provider):
        self.assertEqual(self.post().status_code,404)
        provider.assert_not_called()

    @patch("guard.smart_voice._provider")
    def test_revoked_smart_and_budget(self,provider):
        self.consent()
        self.grant.plan="standard"
        self.grant.save(update_fields=["plan"])
        self.assertEqual(self.post().status_code,403)
        self.grant.plan="smart"
        self.grant.save(update_fields=["plan"])
        OwnerAISettings.objects.filter(pk=1).update(monthly_budget_kopeks=5)
        self.assertEqual(self.post().status_code,403)
        provider.assert_not_called()


    @patch("guard.smart_voice._provider",return_value="товар")
    def test_single_slot_admission_and_expired_lease(self,provider):
        self.consent()
        receipt=AssistantAIRequest.objects.create(user=self.user,account=self.account,
            request_id=uuid4(),source="voice",model_id="gigaam/stt",reserved_kopeks=10)
        self.assertEqual(self.post().status_code,429)
        provider.assert_not_called()
        AssistantAIRequest.objects.filter(pk=receipt.pk).update(created_at=timezone.now()-timedelta(seconds=46))
        self.assertEqual(self.post().status_code,200)
        provider.assert_called_once()

    @patch("guard.smart_voice.build_opener")
    def test_provider_busy_does_not_retry(self,opener):
        self.consent()
        opener.return_value.open.side_effect=HTTPError("https://example.test",429,"busy",{},None)
        self.assertEqual(self.post().status_code,429)
        opener.return_value.open.assert_called_once()
        self.assertEqual(AssistantAIRequest.objects.get(source="voice").status,"failed")
