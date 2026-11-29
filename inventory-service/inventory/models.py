from decimal import Decimal
from django.db import models
from django.utils import timezone


# Represents an entertainment event, concert, or theatrical performance hosted at a physical venue.
class Event(models.Model):
    # Stores the event title shown to customers and used to identify the event in the inventory.
    name = models.CharField(max_length=200)
    # Stores the physical venue; blank values are allowed when a venue has not been specified.
    venue = models.CharField(max_length=200, blank=True, default="")
    # Stores the event commencement timestamp in UTC to coordinate localized ticket display and schedule reminders.
    starts_at = models.DateTimeField(null=True, blank=True)
    # Captures when Django first creates the event record; later saves do not change this timestamp.
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        # Uses the event title as its readable label in Django admin and diagnostic output.
        return self.name


class Seat(models.Model):

    # Defines the seat lifecycle: AVAILABLE can be held, HELD is temporarily claimed, and BOOKED is confirmed.
    class Status(models.TextChoices):
        # The seat has no active reservation and can be claimed by a buyer.
        AVAILABLE = "AVAILABLE"
        # The seat is temporarily claimed while its distributed transaction is in progress.
        HELD = "HELD"
        # The seat is confirmed as purchased and cannot be claimed by another buyer.
        BOOKED = "BOOKED"

    # Associates each seat with its event; deleting the event also deletes its seats.
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="seats")
    # Stores the venue's row label so seats can be displayed and searched by location.
    row = models.CharField(max_length=10)
    # Stores the seat's label within its row; kept as text to support non-numeric labels.
    seat_number = models.CharField(max_length=10)
    # Declares the admission price using fixed-point Decimal to prevent floating-point rounding errors during financial charge calculations.
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("500.00"))
    # Stores the current lifecycle state and indexes it for status-based inventory queries.
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.AVAILABLE,
        db_index=True,
    )
    # Records the precise UTC instant when an in-flight hold expires, enabling background sweepers and queries to evict stale locks.
    held_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when the ephemeral 10-minute hold expires.",
    )
    # Binds the physical seat to the holding or booking saga transaction UUID to enforce mutual exclusion across distributed buyers.
    held_by_transaction_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Transaction ID currently holding or booking the seat.",
    )
    # Stores the buyer identifier associated with the current hold or booking, when available.
    user_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text="User ID holding or booking the seat.",
    )
    # Stores the buyer email associated with the current hold or booking, when available.
    user_email = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        help_text="User email holding or booking the seat.",
    )

    class Meta:
        # Prevents duplicate physical seat records at the database engine level, guaranteeing coordinate integrity within each venue event.
        unique_together = [("event", "row", "seat_number")]
        # Gives query results a consistent event, row, then seat-number ordering.
        ordering = ["event", "row", "seat_number"]
        indexes = [
            # Optimizes transactional lookups during saga confirmations and compensations by indexing transaction UUID and seat status together.
            models.Index(fields=["held_by_transaction_id", "status"], name="idx_seat_tx_status"),
            # Speeds up lookups for a user's seats by state and hold-expiration time.
            models.Index(fields=["user_id", "status", "held_until"], name="idx_seat_user_status_until"),
        ]

    @property
    def is_available(self):
        # Provides a boolean check for callers that need to branch on an unclaimed seat.
        return self.status == self.Status.AVAILABLE

    @property
    def is_held(self):
        # Provides a boolean check for callers that need to branch on a temporarily claimed seat.
        return self.status == self.Status.HELD

    @property
    def is_booked(self):
        # Provides a boolean check for callers that need to branch on a confirmed seat.
        return self.status == self.Status.BOOKED

    # Compares the seat's held_until timestamp against current UTC time to evaluate whether an unconfirmed hold has elapsed.
    def is_expired(self, now=None):
        # A seat without an expiration timestamp has no timed hold to expire.
        if not self.held_until:
            return False
        # Uses the current timezone-aware time unless the caller supplies a consistent comparison time.
        if now is None:
            now = timezone.now()
        # Treats a hold as expired only once its deadline is earlier than the comparison time.
        return self.held_until < now

    # Formats readable seat coordinate descriptor (e.g. "Concert - Row A Seat 12 (HELD)") for admin and debug logging.
    def __str__(self):
        return f"{self.event.name} - Row {self.row} Seat {self.seat_number} ({self.status})"


# Provides an append-friendly audit log tracking every seat lease, confirmation, and compensation across distributed saga transactions.
class Reservation(models.Model):

    # Represents the reservation journal's states, including the inventory service's externally reported state names.
    class Status(models.TextChoices):
        # A seat has been claimed temporarily for this transaction.
        RESERVED = "INVENTORY_RESERVED"
        # The reservation has been confirmed after the transaction completed.
        BOOKED = "BOOKED"
        # A previously active reservation was released.
        RELEASED = "INVENTORY_RELEASED"
        # Inventory was not reserved for the transaction.
        NOT_RESERVED = "NOT_RESERVED"

    # Associates this audit entry with its seat; null is permitted for entries without an associated seat.
    seat = models.ForeignKey(
        Seat,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="reservations",
    )
    # Indexes the parent saga transaction UUID to accelerate saga confirmation lookups and rollback release sweeps.
    transaction_id = models.UUIDField(db_index=True)
    # Records the buyer identifier associated with this reservation, when available.
    user_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text="User ID holding the reservation.",
    )
    # Records the buyer email associated with this reservation, when available.
    user_email = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        help_text="User email holding the reservation.",
    )
    # Stores the journal entry's lifecycle state, defaulting new entries to an active reservation.
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RESERVED,
    )
    # Records a forensic audit reason code (EXPIRED_HOLD, USER_CANCELLED, COORDINATOR_COMPENSATED) explaining why a seat reservation was released.
    released_reason = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Audit reason for release: e.g. ADMIN_RESET, EXPIRED_HOLD, USER_CANCELLED, COORDINATOR_COMPENSATED",
    )
    # Captures when Django first creates the journal entry.
    created_at = models.DateTimeField(auto_now_add=True)
    # Refreshes the timestamp whenever the journal entry is saved.
    updated_at = models.DateTimeField(auto_now=True)


    class Meta:
        constraints = [
            # Prevents duplicate journal rows for the same non-null seat and transaction pair.
            models.UniqueConstraint(fields=["seat", "transaction_id"], name="unique_seat_transaction"),
            # Critical concurrency guard: uses a PostgreSQL partial unique index to enforce that no physical seat can ever have more than ONE active reservation.
            models.UniqueConstraint(
                fields=["seat"],
                condition=models.Q(status__in=["INVENTORY_RESERVED", "BOOKED"]),
                name="unique_active_seat_reservation",
            ),
        ]
        indexes = [
            # Speeds up lookups for reservations by their parent transaction and current state.
            models.Index(fields=["transaction_id", "status"], name="idx_res_tid_status"),
        ]

    # Generates structured diagnostic representation linking the transaction UUID, seat ID, and final reservation status.
    def __str__(self):
        return f"Reservation({self.transaction_id}, seat={self.seat_id}, {self.status})"