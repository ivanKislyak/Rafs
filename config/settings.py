import os
import sys
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured
from django.core.management.utils import get_random_secret_key
from django.utils.translation import gettext_lazy as _
from celery.schedules import crontab

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / '.env')

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

DEBUG = os.getenv("DJANGO_DEBUG", "False").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
TESTING = "test" in sys.argv
TMDB_IMAGE_PROXY_PREFIX = "" if TESTING else "/tmdb-media/"

# SECURITY WARNING: keep the secret key used in production secret!
# Production must set it in .env. Only a dev server (DEBUG) or the test runner may
# start without one: they get a random key, so sessions do not survive a restart.
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY:
    if not (DEBUG or TESTING):
        raise ImproperlyConfigured(
            "SECRET_KEY is not set. Add SECRET_KEY=... to .env (generate one with: "
            "python -c \"from django.core.management.utils import get_random_secret_key; "
            "print(get_random_secret_key())\"), or set DJANGO_DEBUG=True for local development."
        )
    SECRET_KEY = get_random_secret_key()

ALLOWED_HOSTS = [
    "rafs.app",
    "www.rafs.app",
    "test.rafs.app",
    "localhost",
    "127.0.0.1",
]

CSRF_TRUSTED_ORIGINS = [
    "https://rafs.app",
    "https://www.rafs.app",
    "https://test.rafs.app",
]

SESSION_COOKIE_AGE = 60 * 60 * 24 * 365
SESSION_SAVE_EVERY_REQUEST = True
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Security headers, set by SecurityMiddleware and XFrameOptionsMiddleware.
# Off in DEBUG so a local http://127.0.0.1 is never pinned to HTTPS by the browser.
if not DEBUG:
    # HSTS: "only ever open rafs.app over HTTPS" for this many seconds. Start at one hour
    # and raise it from .env step by step (86400 -> 604800 -> 31536000) once the site
    # works without problems. No includeSubDomains/preload until every subdomain is
    # HTTPS: browsers remember both for the whole max-age, so they are hard to undo.
    SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "3600"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = False
    SECURE_HSTS_PRELOAD = False
    SECURE_CONTENT_TYPE_NOSNIFF = True
    # Other sites see only "https://rafs.app", never the full path (private playlist links).
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
    X_FRAME_OPTIONS = "DENY"

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / "media"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

if DEBUG or TESTING:
    STORAGES["staticfiles"]["BACKEND"] = (
        "django.contrib.staticfiles.storage.StaticFilesStorage"
    )

WHITENOISE_AUTOREFRESH = DEBUG
WHITENOISE_USE_FINDERS = DEBUG

# Application definition

INSTALLED_APPS = [
    # Built-in Django apps
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'whitenoise.runserver_nostatic',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'django.contrib.postgres',
    'django.contrib.sitemaps',

    # Third-party apps
    'parler',
    'rest_framework',
    'taggit',
    'axes',

    # Local / project apps
    'accounts',
    'movies',
    'core',
    'feedback',
    'notifications',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Last, as django-axes asks: it turns a locked-out login into the lockout page.
    'axes.middleware.AxesMiddleware',
]

AUTHENTICATION_BACKENDS = [
    # First: refuses a login while the client is locked out, before the password is checked.
    'axes.backends.AxesStandaloneBackend',
    'django.contrib.auth.backends.ModelBackend',
]

# django-axes: brute-force protection for the login form (site and admin).
# 10 failed logins -> 15 minutes of lockout. Counted per IP and per "username + IP",
# never per username alone: otherwise anyone could lock a contest leader out of their
# account by typing a wrong password for them.
AXES_FAILURE_LIMIT = 10
AXES_COOLOFF_TIME = timedelta(minutes=15)
AXES_LOCKOUT_PARAMETERS = ["ip_address", ["username", "ip_address"]]
# A successful login does NOT clear the failures: axes would also clear the per-IP
# counter, so an attacker could log into their own account every 9 guesses and go on.
AXES_RESET_ON_SUCCESS = False
AXES_CLIENT_IP_CALLABLE = "core.client_ip.client_ip"
AXES_LOCKOUT_CALLABLE = "accounts.lockout.lockout_response"
# Failed attempts are kept (and expire after the cool-off); successful logins are not logged.
AXES_DISABLE_ACCESS_LOG = True

ROOT_URLCONF = 'config.urls'

# Where the Django admin lives. Not "admin/": bots knock on /admin/ of every site.
# Production sets its own value in .env; the default is public in this repository.
# Always "some/path/" (no leading slash, one trailing slash); links use reverse("admin:...").
ADMIN_URL_PATH = os.getenv("ADMIN_URL_PATH", "rafs-staff/").strip().strip("/")
if not ADMIN_URL_PATH:
    raise ImproperlyConfigured("ADMIN_URL_PATH must not be empty: the admin would take over the home page.")
ADMIN_URL_PATH += "/"
LOGIN_URL = 'login'

LOGIN_REDIRECT_URL = '/'

LOGOUT_REDIRECT_URL = '/'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'core.context_processors.site_event',
                'core.context_processors.privacy_notice',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Seasonal appearance switch, e.g. SITE_EVENT=halloween-2026. Empty means the
# ordinary site: event-only markup (and therefore its images) is not rendered.
SITE_EVENT = os.getenv("SITE_EVENT", "").strip()


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DB_ENGINE = os.getenv("DB_ENGINE", "sqlite").lower()

if DB_ENGINE == "postgres":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("DB_NAME", "rafs_dev"),
            "USER": os.getenv("DB_USER", "rafs_user"),
            "PASSWORD": os.getenv("DB_PASSWORD", ""),
            "HOST": os.getenv("DB_HOST", "127.0.0.1"),
            "PORT": os.getenv("DB_PORT", "5432"),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/
LANGUAGE_CODE = 'en'
TIME_ZONE = 'Asia/Almaty'
USE_I18N = True
USE_TZ = True
LANGUAGES = [
    ("en", _("English")),
    ("ru", _("Russian")),
    ("uk", _("Ukrainian")),
    ("kk", _("Kazakh")),
    ("es", _("Spanish")),
    ("de", _("German")),
]

LOCALE_PATHS = [
    BASE_DIR / 'locale'
]

# Parler
PARLER_DEFAULT_LANGUAGE_CODE = "en"
PARLER_LANGUAGES = {
    None: (
        {"code": "en"},
        {"code": "ru"},
        {"code": "uk"},
        {"code": "kk"},
        {"code": "es"},
        {"code": "de"}
    ),
    "default": {
        "fallbacks": ["en", "ru"],
        "hide_untranslated": False,
    },
}

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

STATICFILES_DIRS = [
    BASE_DIR / "static"
]

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    # The HTML "browsable API" is a developer tool: in production it would show every
    # endpoint, its fields and forms to anyone, so there the API answers only JSON.
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
        *(['rest_framework.renderers.BrowsableAPIRenderer'] if DEBUG else []),
    ],
    # Scopes used by core.throttling: per user when signed in, per real IP for guests.
    'DEFAULT_THROTTLE_RATES': {
        "feedback": "5/hour",
        "register": "30/hour",  # per IP: a whole university behind one Wi-Fi still fits
        "review": "20/hour",
        "vote_burst": "30/min",
        "vote_day": "300/day",
        "reply": "30/hour",  # new replies and edits together
        "playlist_save": "60/hour",  # save and unsave together
        "search": "60/min",  # one request per page of results while scrolling
    },
    'EXCEPTION_HANDLER': 'core.api.exception_handler',
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 25
}

AUTH_USER_MODEL = "accounts.User"

# Celery config
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "")
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULE = {
    'cleanup-read-notifications-daily': {
        'task': 'notifications.tasks.cleanup_read_notifications',
        'schedule': crontab(hour=14, minute=40),
    },
    
    'resend-unsent-feedback-every-30-min': {
        'task': 'feedback.tasks.resend_unsent_feedback',
        'schedule': crontab(minute="*/30"),
    },

    'import-titles-daily' : {
        'task': 'movies.tasks.import_daily',
        'schedule': crontab(hour=22, minute=32, day_of_month="*/3"),
    }
}

# Cache
# CACHE_URL is a separate Redis database (redis://127.0.0.1:6381/1): /0 is the Celery broker.
# Empty CACHE_URL -> LocMemCache. Tests (manage.py test) always use LocMemCache,
# so they never read or clear the cache of the live site.
CACHE_URL = os.getenv("CACHE_URL", "").strip()
if CACHE_URL and not TESTING:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": CACHE_URL,
            "KEY_PREFIX": "rafs",
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "KEY_PREFIX": "rafs",
        }
    }

# Email: Resend SMTP. The key lives only in .env (API_RESEND).
# Console by default: this server is also production, so real sending is switched on
# from .env (EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend), not in code.
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = "smtp.resend.com"
EMAIL_PORT = 587
EMAIL_USE_TLS = True
EMAIL_HOST_USER = "resend"
EMAIL_HOST_PASSWORD = os.getenv("API_RESEND", "")
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = "RAFS <noreply@rafs.app>"
FEEDBACK_EMAIL = "hello@rafs.app"
