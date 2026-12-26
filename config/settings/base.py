import os
from pathlib import Path
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load environment variables from .env file
load_dotenv(BASE_DIR / '.env')

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv('SECRET_KEY', 'insecure-default-development-key-change-in-env')

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'whitenoise.runserver_nostatic',
    'django.contrib.staticfiles',

    # Phase 1: Authentication & User Settings
    'apps.accounts',

    # Phase 2: Common Application Infrastructure
    'apps.common',

    # Phase 3: Routines, Activities & Recurrence Engine
    'apps.routines',

    # Phase 4: Tasks, Subtasks & Hierarchy
    'apps.tasks',

    # Phase 5: Habit Tracking & Goal Management
    'apps.habits',
    'apps.goals',
    # Phase 6: Time Tracking & Activity Timer
    'apps.time_tracking',
    # Phase 7: Notes & Daily Journal
    'apps.notes',
    'apps.journal',
    # Phase 8: Personal Finance Management
    'apps.finance',
    # Phase 9: Study Management
    'apps.study',
    # Phase 10: Ideas Management
    'apps.ideas',
    # Phase 11: Events & Reminders
    'apps.events',
    # Phase 12 (Milestone 1): Steps & Walking Prototype
    'apps.steps',
    # Milestone R1: Private Document Vault
    'apps.vault',
    # Workstream D (M1): Unified Multi-Module Calendar
    'apps.calendarapp',
    # Workstream B (M2): Customizable Modular Dashboard
    'apps.dashboard',
    # Workstream C (M5): Progressive Web App & Offline Sync
    'apps.pwa',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.accounts.context_processors.user_preferences',
                'apps.time_tracking.context_processors.active_timer_context',
                'apps.events.context_processors.events_notification_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Custom User Model
AUTH_USER_MODEL = 'accounts.User'

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {'min_length': 8},
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Authentication URLs
LOGIN_URL = 'accounts:login'
LOGIN_REDIRECT_URL = 'accounts:profile'
LOGOUT_REDIRECT_URL = 'accounts:login'
ALLOW_PUBLIC_SIGNUP = os.getenv('ALLOW_PUBLIC_SIGNUP', 'true').strip().lower() in ('1', 'true', 'yes', 'on')

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = Path(os.getenv('STATIC_ROOT', str(BASE_DIR / 'staticfiles')))

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Events & Reminders: Optional Closed-Browser Push Configuration (disabled unless explicitly configured)
VAPID_PUBLIC_KEY = os.getenv('VAPID_PUBLIC_KEY', '')
VAPID_PRIVATE_KEY = os.getenv('VAPID_PRIVATE_KEY', '')
VAPID_SUBJECT = os.getenv('VAPID_SUBJECT', '')
INTERNAL_CRON_TOKEN = os.getenv('INTERNAL_CRON_TOKEN', '')

# Private Document Vault & Cloudinary (backend-only credentials; zero client exposure)
CLOUDINARY_URL = os.getenv('CLOUDINARY_URL', '')
VAULT_MAX_FILE_SIZE_BYTES = int(os.getenv('VAULT_MAX_FILE_SIZE_BYTES', 25 * 1024 * 1024))
VAULT_SIGNED_URL_TTL_SECONDS = 300
VAULT_MAX_IMAGE_PIXELS = 40_000_000
VAULT_MAX_FOLDER_DEPTH = 25

# Structured Application Logging
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {
            '()': 'config.logging_utils.SecretRedactingFormatter',
            'format': '[%(asctime)s] %(levelname)s in %(name)s: %(message)s',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps': {
            'handlers': ['console'],
            'level': 'DEBUG',
            'propagate': False,
        },
    },
}
