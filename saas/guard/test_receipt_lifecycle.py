from datetime import timedelta
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from django.db import transaction,IntegrityError
from .models import (GuardAccount,SmartActionProposal,SmartAdPauseReceipt,SmartReplyReceipt,SmartCardEditReceipt)
from .receipt_lifecycle import prioritized_receipts,discard_unsent

class ReceiptLifecycleTests(TestCase):
    def setUp(self):
        self.account=GuardAccount.objects.create(user=get_user_model().objects.create_user("receipt-owner"))
        self.other=GuardAccount.objects.create(user=get_user_model().objects.create_user("receipt-other"))
    def proposal(self,account=None,action="fixture"):
        now=timezone.now()
        return SmartActionProposal.objects.create(pk=uuid4(),account=account or self.account,request_id=uuid4(),
            action=action,arguments={},rows=[],preview_token="synthetic-sensitive",consent_revision=uuid4(),
            policy_revision=now,observed_at=now,expires_at=now+timedelta(minutes=10))
    def receipt(self,model,p,state,n=1):
        extra=({"nm_id":n,"encrypted_plan":"synthetic-private-plan","plan_digest":"b"*64} if model is SmartCardEditReceipt
            else {"campaign":n} if model is SmartAdPauseReceipt else {"target_hash":format(n,"064x")})
        return model.objects.create(proposal=p,identity="a"*64,state=state,**extra)
    def test_bulk_delete_erase_plan_preserve_sent_fences(self):
        for model in (SmartAdPauseReceipt,SmartReplyReceipt,SmartCardEditReceipt):
            receipts=[]
            for n,state in enumerate(("prepared","ready","sending","submitted","unknown"),1):
                receipts.append(self.receipt(model,self.proposal(),state,n))
            SmartActionProposal.objects.filter(pk__in=[x.proposal_id for x in receipts]).delete()
            for item,state in zip(receipts,("cancelled","cancelled","sending","submitted","unknown")):
                item.refresh_from_db()
                self.assertIsNone(item.proposal_id);self.assertEqual(item.state,state)
                if model is SmartCardEditReceipt: self.assertEqual(item.encrypted_plan,"")
            # Only cancelled receipts may be replaced; an uncertain write
            # remains fenced even when its proposal and account are gone.
            self.receipt(model,self.proposal(),"prepared",1)
            with self.assertRaises(IntegrityError),transaction.atomic():
                self.receipt(model,self.proposal(),"prepared",5)
    def test_store_cascade_and_other_store_isolation(self):
        old=self.receipt(SmartCardEditReceipt,self.proposal(),"unknown",1)
        other=self.receipt(SmartCardEditReceipt,self.proposal(self.other),"ready",2)
        self.account.delete()
        old.refresh_from_db();other.refresh_from_db()
        self.assertIsNone(old.proposal_id);self.assertEqual(old.encrypted_plan,"")
        self.assertEqual(old.state,"unknown")
        self.assertIsNotNone(other.proposal_id);self.assertEqual(other.encrypted_plan,"synthetic-private-plan")
    def test_writer_revocation_only_unsent(self):
        old=self.receipt(SmartCardEditReceipt,self.proposal(),"ready",1)
        sent=self.receipt(SmartCardEditReceipt,self.proposal(),"submitted",2)
        other=self.receipt(SmartCardEditReceipt,self.proposal(self.other),"ready",3)
        with transaction.atomic():
            discard_unsent(self.account,"fixture",SmartCardEditReceipt)
        old.refresh_from_db();sent.refresh_from_db();other.refresh_from_db()
        self.assertEqual(old.state,"cancelled");self.assertIsNone(old.proposal_id)
        self.assertEqual(old.encrypted_plan,"")
        self.assertEqual(sent.state,"submitted");self.assertIsNotNone(sent.proposal_id)
        self.assertEqual(sent.encrypted_plan,"synthetic-private-plan")
        self.assertIsNotNone(other.proposal_id)
    def test_old_active_receipt_not_hidden_by_history(self):
        old=self.receipt(SmartReplyReceipt,self.proposal(),"unknown",1)
        for n in range(2,15):
            self.receipt(SmartReplyReceipt,self.proposal(),"cancelled",n)
        rows=prioritized_receipts(SmartReplyReceipt.objects.all(),("prepared","ready","unknown"))
        self.assertEqual(len(rows),10);self.assertEqual(rows[0].pk,old.pk)
    def test_reply_moderation_and_terminal_single_send_fences_survive(self):
        for n,state in enumerate(("moderation","confirmed","rejected"),1):
            p=self.proposal();item=self.receipt(SmartReplyReceipt,p,state,n)
            p.delete();item.refresh_from_db()
            self.assertEqual(item.state,state);self.assertIsNone(item.proposal_id)
            with self.assertRaises(IntegrityError),transaction.atomic():
                self.receipt(SmartReplyReceipt,self.proposal(),"prepared",n)
