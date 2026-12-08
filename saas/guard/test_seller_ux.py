from django.test import SimpleTestCase
from .seller_ux import protection_state


class SellerProtectionPresentationTests(SimpleTestCase):
    def state(self, **changes):
        args = dict(enabled=True, read_only=False, token_readonly=False,
                    reconnecting=False, expired=False, permitted=True,
                    checks_enabled=True, emergency_stop=False, write_hold=False,
                    error=False, stale=False)
        args.update(changes)
        return protection_state(**args)["key"]

    def test_only_confirmed_ready_state_is_on(self):
        self.assertEqual(self.state(), "on")
        self.assertEqual(self.state(enabled=False), "off")
        for field in ("read_only","token_readonly"):
            self.assertEqual(self.state(**{field:True}), "readonly")
        for field in ("reconnecting","emergency_stop"):
            self.assertEqual(self.state(**{field:True}), "paused")
        for field in ("permitted","checks_enabled"):
            self.assertEqual(self.state(**{field:False}), "paused")
        for field in ("expired","write_hold","error","stale"):
            self.assertEqual(self.state(**{field:True}), "attention")

    def test_readonly_and_reconnect_not_active_even_if_enabled(self):
        self.assertEqual(self.state(enabled=True,read_only=True,stale=True),"readonly")
        self.assertEqual(self.state(enabled=True,read_only=True,reconnecting=True),"paused")
