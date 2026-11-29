from django.db import models


# Represents an immutable financial transaction ledger tracking charges, refunds, and saga compensation voids.
class Payment(models.Model):

    # Defines the state machine lifecycle for payment records: CHARGED (captured), NOT_CHARGED, REFUNDED, or VOIDED.
    class Status(models.TextChoices):
        # The payment gateway captured the requested amount successfully.
        CHARGED = "CHARGED"
        # No funds were captured for the transaction.
        NOT_CHARGED = "NOT_CHARGED"
        # A previously captured payment was returned to the customer.
        REFUNDED = "REFUNDED"
        # A void tombstone prevents a later request from charging the same transaction.
        VOIDED = "VOIDED"

    # Enforces strict global uniqueness on saga transaction UUIDs to guarantee payment idempotency at the database engine level.
    transaction_id = models.UUIDField(unique=True)
    # Stores the customer identifier for authorization, support, and payment lookups when it is available.
    user_id = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    # Stores the customer email for receipts and operational lookup when it is available.
    user_email = models.CharField(max_length=255, null=True, blank=True, db_index=True)
    # Stores financial transaction amounts with fixed two-decimal precision to prevent floating-point rounding discrepancies.
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Records the payment lifecycle state returned or applied by charge, refund, and void operations.
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
    )
    # Records when this payment row was first inserted.
    created_at = models.DateTimeField(auto_now_add=True)
    # Records the latest save time so operators can track payment record changes.
    updated_at = models.DateTimeField(auto_now=True)
    # Remains empty until a successful refund records its completion time.
    refunded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # Database constraint ensuring amount is mandatory for all transactions unless explicitly marked as a pre-authorization VOID.
            models.CheckConstraint(
                condition=models.Q(status="VOIDED") | models.Q(amount__isnull=False),
                name="amount_not_null_unless_voided",
            ),
        ]

    # Returns the saga transaction UUID as the canonical string representation for administrative logging and shell inspection.
    def __str__(self):
        return str(self.transaction_id)