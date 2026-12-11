"""Proposal lifetime and minimal durable send fences.

Django ORM delete/cascade calls the same pre_delete hook in the delete
transaction. Never release a sending/submitted/unknown/moderation fence
on deletion or assume the provider did not receive a request.
"""
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from .models import SmartActionProposal,SmartAdPauseReceipt,SmartReplyReceipt,SmartCardEditReceipt

UNSENT=("prepared","ready")

@receiver(pre_delete,sender=SmartActionProposal,dispatch_uid="guard.smart_receipt_lifecycle")
def erase_deleted_proposal(sender,instance,using,**kwargs):
    # Conditional updates preserve any state advanced to sending. ORM
    # collector subsequently SET_NULLs the proposal FK in this transaction.
    for model in (SmartAdPauseReceipt,SmartReplyReceipt,SmartCardEditReceipt):
        rows=model.objects.using(using).filter(proposal_id=instance.pk)
        updates={"state":"cancelled"}
        if model is SmartCardEditReceipt:
            updates["encrypted_plan"]=""
        rows.filter(state__in=UNSENT,sent_at__isnull=True).update(**updates)
        if model is SmartCardEditReceipt:
            rows.exclude(encrypted_plan="").update(encrypted_plan="")


def discard_unsent(account,action,model):
    """Call under the customer lock when reader/writer consent changes.

    Delete only definitely unsent proposals. The conditional receipt update
    precedes deletion; sent or unresolved proposals stay available for readback
    while the reader remains authorized. Cancelled receipts contain no payload.
    """
    rows=model.objects.filter(proposal__account=account,proposal__action=action,
        state__in=UNSENT,sent_at__isnull=True,proposal__approved_at__isnull=True)
    ids=list(rows.values_list("proposal_id",flat=True))
    if not ids: return
    updates={"state":"cancelled"}
    if model is SmartCardEditReceipt: updates["encrypted_plan"]=""
    rows.filter(proposal_id__in=ids).update(**updates)
    SmartActionProposal.objects.filter(pk__in=model.objects.filter(proposal_id__in=ids,
        state="cancelled",sent_at__isnull=True).values("proposal_id"),
        approved_at__isnull=True).delete()


def prioritized_receipts(query,active,limit=10):
    """Active operations first, then recent history; never bury old holds."""
    pending=list(query.filter(state__in=active).order_by("-pk")[:limit])
    return pending+list(query.exclude(state__in=active).order_by("-pk")[:limit-len(pending)]) if len(pending)<limit else pending
