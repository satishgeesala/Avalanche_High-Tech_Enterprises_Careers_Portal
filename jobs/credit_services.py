
from django.db import models, transaction
from django.core.exceptions import ValidationError

from jobs.models import Payment, JobCreditBalance


@transaction.atomic
def award_payment_credits(payment_id):
    """
    Award purchased credits once, after payment is confirmed as captured.
    """
    payment = Payment.objects.select_for_update().get(pk=payment_id)

    if payment.status != "captured":
        raise ValidationError("Payment must be captured before awarding credits.")

    if payment.credits_awarded:
        return False

    balance, created = JobCreditBalance.objects.get_or_create(
        user=payment.user
    )

    balance = JobCreditBalance.objects.select_for_update().get(
        pk=balance.pk
    )

    balance.available_credits += payment.job_credits

    if not payment.credit_tracking_enabled:
        balance.legacy_credits += payment.job_credits

    balance.save(update_fields=[
        "available_credits",
        "legacy_credits",
        "updated_at",
    ])

    payment.credits_awarded = True
    payment.save(update_fields=["credits_awarded", "updated_at"])

    return True


@transaction.atomic
def consume_job_credits(user, credits_to_consume=1):
    """
    Consume legacy credits first, then tracked purchase credits.

    All balance and purchase updates happen in one transaction.
    """

    if not isinstance(credits_to_consume, int) or isinstance(
        credits_to_consume, bool
    ) or credits_to_consume <= 0:
        raise ValidationError("Credit amount must be a positive integer.")

    # Lock tracked payment records first.
    tracked_payments = list(
        Payment.objects.select_for_update().filter(
            user=user,
            status="captured",
            credits_awarded=True,
            credit_tracking_enabled=True,
        ).exclude(
            credits_consumed__gte=models.F("job_credits")
        ).order_by("created_at", "id")
    )

    # Lock the user's credit balance after locking payments.
    balance = (
        JobCreditBalance.objects
        .select_for_update()
        .filter(user=user)
        .first()
    )

    if balance is None or balance.available_credits < credits_to_consume:
        raise ValidationError("Insufficient job credits.")

    legacy_available = balance.legacy_credits
    legacy_used = min(legacy_available, credits_to_consume)

    remaining_to_consume = credits_to_consume - legacy_used

    tracked_available = sum(
        payment.job_credits - payment.credits_consumed
        for payment in tracked_payments
    )

    if tracked_available < remaining_to_consume:
        raise ValidationError(
            "Credit balance does not match the available purchase credits."
        )

    balance.legacy_credits -= legacy_used

    for payment in tracked_payments:
        if remaining_to_consume == 0:
            break

        unused = payment.job_credits - payment.credits_consumed
        used = min(unused, remaining_to_consume)

        payment.credits_consumed += used
        payment.save(update_fields=["credits_consumed", "updated_at"])

        remaining_to_consume -= used

    balance.available_credits -= credits_to_consume
    balance.save(update_fields=[
        "available_credits",
        "legacy_credits",
        "updated_at",
    ])

    return balance


@transaction.atomic
def refund_payment_credits(payment_id):
    """
    Revoke only unused credits belonging to a tracked refunded payment.
    """

    payment = Payment.objects.select_for_update().get(pk=payment_id)

    if payment.status != "refunded":
        raise ValidationError("Payment must be refunded first.")

    if not payment.credit_tracking_enabled or not payment.credits_awarded:
        return 0

    unused_credits = (
        payment.job_credits
        - payment.credits_consumed
        - payment.credits_revoked
    )

    if unused_credits <= 0:
        return 0

    balance = (
        JobCreditBalance.objects.select_for_update()
        .filter(user=payment.user)
        .first()
    )

    if balance is None:
        raise ValidationError(
            "Credit balance not found for this refunded payment."
        )

    if balance.available_credits < unused_credits:
        raise ValidationError(
            "Available credit balance is lower than the refundable credits."
        )

    balance.available_credits -= unused_credits
    balance.save(update_fields=["available_credits", "updated_at"])

    payment.credits_revoked += unused_credits
    payment.save(update_fields=["credits_revoked", "updated_at"])

    return unused_credits
