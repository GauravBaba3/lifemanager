import uuid
from django.db import models
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin, BaseUserManager
from django.utils.translation import gettext_lazy as _

class CustomUserManager(BaseUserManager):
    """
    Custom user model manager where email is the unique identifier
    for authentication instead of usernames.
    """
    def create_user(self, email, username, password=None, **extra_fields):
        if not email:
            raise ValueError(_("The Email must be set."))
        if not username:
            raise ValueError(_("The Username must be set."))
        email = self.normalize_email(email).lower()
        user = self.model(email=email, username=username, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email, username, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('is_active', True)

        if extra_fields.get('is_staff') is not True:
            raise ValueError(_("Superuser must have is_staff=True."))
        if extra_fields.get('is_superuser') is not True:
            raise ValueError(_("Superuser must have is_superuser=True."))

        return self.create_user(email, username, password, **extra_fields)

class User(AbstractBaseUser, PermissionsMixin):
    """
    Custom User model using UUID as primary key and Email for login.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_('email address'), unique=True, db_index=True)
    username = models.CharField(_('username'), max_length=50, unique=True, db_index=True)
    first_name = models.CharField(_('first name'), max_length=50, blank=True)
    last_name = models.CharField(_('last name'), max_length=50, blank=True)
    is_active = models.BooleanField(_('active'), default=True)
    is_staff = models.BooleanField(_('staff status'), default=False)
    date_joined = models.DateTimeField(_('date joined'), auto_now_add=True)

    objects = CustomUserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    class Meta:
        verbose_name = _('user')
        verbose_name_plural = _('users')
        ordering = ['-date_joined']

    def __str__(self):
        return self.email

    @property
    def full_name(self):
        name = f"{self.first_name} {self.last_name}".strip()
        return name if name else self.username

class UserProfile(models.Model):
    """
    Personal Profile details.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    profile_picture_url = models.URLField(max_length=500, blank=True)
    date_of_birth = models.DateField(_('date of birth'), null=True, blank=True)
    stride_length_cm = models.DecimalField(
        _('stride length (cm)'),
        max_digits=5,
        decimal_places=2,
        default=76.2,
        help_text=_("Default estimated stride length (76.20 cm default estimate). You can adjust this to your measured stride length for accurate distance calculations.")
    )
    body_weight_kg = models.DecimalField(
        _('body weight (kg)'),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_("Optional body weight used for calorie burn estimates.")
    )
    bio = models.TextField(_('bio'), blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile of {self.user.email}"

class UserSettings(models.Model):
    """
    Global user preferences (theme, timezone, currency, date/time formatting).
    """
    THEME_CHOICES = [
        ('system', _('System Default')),
        ('light', _('Light Mode')),
        ('dark', _('Dark Mode')),
    ]

    TIME_FORMAT_CHOICES = [
        ('12h', _('12-Hour (e.g. 02:30 PM)')),
        ('24h', _('24-Hour (e.g. 14:30)')),
    ]

    NUMBER_FORMAT_CHOICES = [
        ('indian', _('Indian (1,00,000.00)')),
        ('western', _('Western (100,000.00)')),
    ]

    FIRST_DAY_CHOICES = [
        (0, _('Monday')),
        (6, _('Sunday')),
        (5, _('Saturday')),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='settings')
    theme = models.CharField(max_length=10, choices=THEME_CHOICES, default='system')
    timezone = models.CharField(max_length=50, default='Asia/Kolkata')
    date_format = models.CharField(max_length=20, default='DD/MM/YYYY')
    time_format = models.CharField(max_length=5, choices=TIME_FORMAT_CHOICES, default='12h')
    first_day_of_week = models.PositiveSmallIntegerField(choices=FIRST_DAY_CHOICES, default=0)
    currency_code = models.CharField(max_length=5, default='INR')
    currency_symbol = models.CharField(max_length=5, default='₹')
    number_format = models.CharField(max_length=10, choices=NUMBER_FORMAT_CHOICES, default='indian')
    recycle_bin_retention_days = models.PositiveIntegerField(
        default=30,
        help_text=_("Global fallback retention period (days) before soft-deleted items are purged. Serves as baseline for module-specific retention policies.")
    )
    enable_wake_lock_default = models.BooleanField(
        default=False,
        help_text=_("Keep screen awake during active walking sessions by default.")
    )
    enable_browser_notifications = models.BooleanField(
        default=False,
        help_text=_("Enable browser notifications when app is active.")
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Settings for {self.user.email}"
