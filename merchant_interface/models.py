from decimal import Decimal
import uuid
from datetime import date, timedelta

from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

# Create your models here.

User = settings.AUTH_USER_MODEL


class Niche(models.Model):
    name = models.CharField(max_length=100, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Store(models.Model):
    name = models.CharField(max_length=50, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    niche = models.ForeignKey(Niche, on_delete=models.PROTECT, db_index=True)
    inauguration_date = models.DateField(auto_now_add=True, blank=True, null=True)
    main_picture = models.ImageField(upload_to="store_pics/", null=True, blank=True)
    cover_picture = models.ImageField(upload_to="store_pics/", null=True, blank=True)
    nationality = models.CharField(max_length=100, null=True, blank=True)
    enabled = models.BooleanField(default=True)
    # Owner-set ceilings on what staff can be offered without breaching pay
    # limits. Salaries are paid before owner profit, so these protect the treasury.
    max_staff_salary = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("5000.00"),
        validators=[MinValueValidator(0)],
    )
    max_staff_commission = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("25.00"),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )

    class Meta:
        ordering = ["-inauguration_date"]

    def __str__(self):
        return self.name or f"Store #{self.pk}"


class Membership(models.Model):
    ROLE_CHOICES = [
        ("owner", "Owner"),
        ("helper", "Helper"),
        ("manager", "Manager"),
    ]

    WAGE_CHOICES = [
        ("salary", "Salary"),
        ("percentage", "Percentage"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=7, choices=ROLE_CHOICES, default="helper")
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    join_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    wage_type = models.CharField(max_length=10, choices=WAGE_CHOICES, default="salary")
    wage = models.DecimalField(
        null=True,
        blank=True,
        decimal_places=2,
        max_digits=10,
        validators=[MinValueValidator(0)],
    )
    class Meta:
        ordering = ["join_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "store"],
                condition=models.Q(is_active=True),
                name="unique_active_membership_per_store",
            ),
            models.CheckConstraint(
                condition=models.Q(wage_type="salary")
                | models.Q(wage_type="percentage", wage__lte=100),
                name="percentage_wage_capped_at_100",
            ),
            models.CheckConstraint(
                condition=models.Q(wage__isnull=True) | models.Q(wage__gte=0),
                name="membership_wage_not_negative",
            ),
        ]

    def clean(self):
        super().clean()
        if self.role == "owner" and self.wage_type != "percentage":
            raise ValidationError(
                "Owners are paid in profit percentage, not salary — "
                "set wage type to percentage."
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        is_create = self.pk is None
        old = None if is_create else Membership.objects.filter(pk=self.pk).first()
        today = timezone.now().date()
        pay_changed = (
            old is None
            or old.role != self.role
            or old.wage_type != self.wage_type
            or old.wage != self.wage
            or old.is_active != self.is_active
        )
        join_changed = old is not None and old.join_date != self.join_date
        super().save(*args, **kwargs)
        # Record pay history with effective dates. Changing role/pay closes the
        # old term at the end of yesterday and opens a new one today, so a raise
        # or departure prorates the month instead of rewriting past months.
        if pay_changed:
            MembershipTerm.objects.filter(
                membership=self, effective_to__isnull=True
            ).update(effective_to=today - timedelta(days=1))
        if not self.is_active:
            return
        if old is not None and not pay_changed:
            open_term = MembershipTerm.objects.filter(
                membership=self, effective_to__isnull=True
            ).first()
            if open_term:
                if join_changed:
                    open_term.effective_from = self.join_date or date.min
                    open_term.save(update_fields=["effective_from"])
                return
        start = today if (old is not None and pay_changed) else (self.join_date or date.min)
        if not MembershipTerm.objects.filter(
            membership=self,
            effective_to__isnull=True,
            role=self.role,
            wage_type=self.wage_type,
            wage=self.wage,
            effective_from=start,
        ).exists():
            MembershipTerm.objects.create(
                membership=self,
                role=self.role,
                wage_type=self.wage_type,
                wage=self.wage,
                effective_from=start,
            )

    def __str__(self):
        return f"{self.user} @ {self.store} ({self.role})"


class MembershipInvitation(models.Model):

    STATUS_CHOICES = [
        ("accepted", "Accepted"),
        ("rejected", "Rejected"),
        ("pending", "Pending"),
    ]

    inviter = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="sent_invitations"
    )
    invitee_email = models.EmailField(max_length=254, null=True, blank=True)
    invitee = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="received_invitations",
        null=True,
        blank=True,
    )
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    role = models.CharField(
        max_length=7, choices=Membership.ROLE_CHOICES, default="helper"
    )
    wage_type = models.CharField(
        max_length=10, choices=Membership.WAGE_CHOICES, default="salary"
    )
    wage = models.DecimalField(
        null=True,
        blank=True,
        decimal_places=2,
        max_digits=10,
        validators=[MinValueValidator(0)],
    )
    sent_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default="pending", db_index=True
    )
    # Manager-issued invitations and pay terms take effect only once an owner
    # approves them; this also records approval of any staff change.
    requires_owner_approval = models.BooleanField(default=False)
    owner_approved = models.BooleanField(default=False)
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    expires_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = uuid.uuid4()
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(days=7)
        super().save(*args, **kwargs)

    @property
    def is_expired(self):
        return bool(self.expires_at and self.expires_at <= timezone.now())

    def accept_path(self):
        from django.urls import reverse

        return reverse("accept_invitation", kwargs={"token": self.token})

    class Meta:
        ordering = ["-sent_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["store", "invitee_email"],
                condition=models.Q(status="pending"),
                name="one_pending_invite_per_email_per_store",
            ),
        ]

    def __str__(self):
        return f"{self.invitee_email} -> {self.store} ({self.status})"


class SuggestedNiche(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
    ]

    name = models.CharField(max_length=100, unique=True, null=True, blank=True)
    suggested_by = models.ForeignKey(User, on_delete=models.CASCADE)
    suggestion_time = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")

    class Meta:
        ordering = ["-suggestion_time"]

    def __str__(self):
        return f"{self.name} ({self.status})"


class MembershipChangeRequest(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("accepted", "Accepted"),
        ("rejected", "Rejected"),
    ]

    membership = models.ForeignKey(
        Membership, on_delete=models.CASCADE, related_name="change_requests"
    )
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE)
    new_role = models.CharField(max_length=7, choices=Membership.ROLE_CHOICES)
    new_wage_type = models.CharField(max_length=10, choices=Membership.WAGE_CHOICES)
    new_wage = models.DecimalField(
        null=True,
        blank=True,
        decimal_places=2,
        max_digits=10,
        validators=[MinValueValidator(0)],
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)
    requires_owner_approval = models.BooleanField(default=False)
    owner_approved = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["membership"],
                condition=models.Q(status="pending"),
                name="one_pending_change_request_per_membership",
            ),
        ]

    def __str__(self):
        return f"Change for {self.membership} ({self.status})"


class Promotion(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    date = models.DateField()
    old_position = models.CharField(max_length=100, null=True, blank=True)
    new_position = models.CharField(max_length=100, null=True, blank=True)
    old_wage_type = models.CharField(max_length=20, null=True, blank=True)
    new_wage_type = models.CharField(max_length=20, null=True, blank=True)
    old_wage = models.DecimalField(
        null=True, blank=True, decimal_places=2, max_digits=10
    )
    new_wage = models.DecimalField(
        null=True, blank=True, decimal_places=2, max_digits=10
    )
    enabled = models.BooleanField(default=True)
    Giver = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="given_promotions"
    )
    Receiver = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="received_promotions"
    )

    class Meta:
        ordering = ["-date"]

    def __str__(self):
        return f"{self.old_position} -> {self.new_position} ({self.store})"

class MembershipTerm(models.Model):
    """Pay-history term for a membership. Payroll uses the term(s) that applied
    during each month (pro-rated by days) so raises/departures don't rewrite the
    past. Terms are append-only except for closing effective_to."""

    membership = models.ForeignKey(
        Membership, on_delete=models.CASCADE, related_name="terms"
    )
    role = models.CharField(max_length=7, choices=Membership.ROLE_CHOICES)
    wage_type = models.CharField(max_length=10, choices=Membership.WAGE_CHOICES)
    wage = models.DecimalField(null=True, blank=True, decimal_places=2, max_digits=10)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["effective_from", "id"]
        indexes = [models.Index(fields=["membership", "effective_from"])]

    def __str__(self):
        return f"{self.membership} {self.role} {self.wage_type} {self.wage} ({self.effective_from}..{self.effective_to or 'now'})"
