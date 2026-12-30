import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver

from shopper_interface.models import Cart

# Create your models here.

User = settings.AUTH_USER_MODEL

# Local Egyptian mobiles or E.164-style international numbers.
PHONE_PATTERN = re.compile(
    r"^(?:01[0125]\d{8}|(?:\+20|0020)?1[0125]\d{8}|\+?[1-9]\d{6,14})$"
)


def normalize_phone(value):
    """Strip formatting and convert Egyptian +20/0020 mobile prefixes to a local
    01... number. Raises ValidationError when the result isn't plausible."""
    raw = re.sub(r"[\s().-]", "", str(value or "")).strip()
    if not raw:
        raise ValidationError("Enter a phone number.")
    # +201012345678 / 00201012345678 / 201012345678 -> 01012345678
    if raw.startswith("+20") and len(raw) == 13 and raw[3] == "1":
        raw = "0" + raw[3:]
    elif raw.startswith("0020") and len(raw) == 14 and raw[4] == "1":
        raw = "0" + raw[4:]
    elif raw.startswith("20") and len(raw) == 12 and raw[2] == "1":
        raw = "0" + raw[2:]
    if len(raw) > 20 or not PHONE_PATTERN.fullmatch(raw):
        raise ValidationError(
            "Enter a valid phone number (e.g. 01012345678 or +201012345678)."
        )
    return raw


def validate_phone(value):
    normalize_phone(value)


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_related(sender, instance, created, **kwargs):
    if created:
        Profile.objects.create(user=instance)
        UserSettings.objects.create(user=instance)
        Cart.objects.create(user=instance)


class Profile(models.Model):
    GENDER_CHOICES = (
        ("M", "Male"),
        ("F", "Female"),
    )

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    is_merchant = models.BooleanField(default=False)
    is_delivery_person = models.BooleanField(default=False)
    is_warehouse_staff = models.BooleanField(default=False)
    birthday = models.DateField(null=True, blank=True)
    picture = models.ImageField(upload_to="profile_pics/", null=True, blank=True)
    gender = models.CharField(
        max_length=1, choices=GENDER_CHOICES, null=True, blank=True
    )
    country = models.CharField(max_length=100, null=True, blank=True)
    phone = models.CharField(max_length=20, blank=True, null=True, validators=[validate_phone])
    address1 = models.CharField(max_length=255, null=True, blank=True)
    address2 = models.CharField(max_length=255, null=True, blank=True)
    address3 = models.CharField(max_length=255, null=True, blank=True)

    def clean(self):
        super().clean()
        if self.phone:
            self.phone = normalize_phone(self.phone)

    def save(self, *args, **kwargs):
        if self.phone:
            self.phone = normalize_phone(self.phone)
        super().save(*args, **kwargs)

    def __str__(self):
        return str(self.user)


class UserSettings(models.Model):

    THEME_CHOICES = [
        ("light", "Light"),
        ("dark", "Dark"),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    theme = models.CharField(max_length=10, choices=THEME_CHOICES, default="dark")

