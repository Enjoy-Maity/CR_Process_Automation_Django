import os
import sys
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

from db_backend import POSTGRESQL, SQLITE, resolve_backend

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / 'dashboard' / '.env')

# WhiteNoise lets Django itself serve static files in production, so the app is
# self-contained on Windows and Linux (a reverse proxy is then optional).
try:
    import whitenoise  # noqa: F401
    _HAS_WHITENOISE = True
except ImportError:  # pragma: no cover - static serving falls back to Django
    _HAS_WHITENOISE = False

# Content Security Policy middleware exists from Django 6.0 onwards.
try:
    from django.middleware.csp import ContentSecurityPolicyMiddleware  # noqa: F401
    _HAS_CSP = True
except ImportError:  # pragma: no cover - older Django
    _HAS_CSP = False


def env_bool(name, default='False'):
    val = os.getenv(name, default).strip().lower()
    return val in ('1', 'true', 'yes', 'on')


def env_list(name, default=''):
    val = os.getenv(name, default)
    if not val:
        return []
    return [x.strip() for x in val.replace(',', ' ').split() if x.strip()]


SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-change-me')
DEBUG = env_bool('DJANGO_DEBUG', 'True')

# Read the path from the environment, fallback to a local 'downloads' folder
HOST_DOWNLOAD_DIR = os.environ.get(
    'DJANGO_DOWNLOAD_DIR', 
    os.path.join(
        os.path.abspath(os.sep) if sys.platform=='win32' else os.path.expanduser('~'),
        "Automation", 
        "PS_Core_Automation", 
        "Task_Wise_Automation"
    )
)

# Public name used by task output paths:
#   HOST_DOWNLOAD_FOLDER/{date}/{Task-Wise folder}/{Region-name}
# HOST_DOWNLOAD_DIR remains as the legacy name so existing settings keep working.
HOST_DOWNLOAD_FOLDER = HOST_DOWNLOAD_DIR

# Hosts allowed to reach the app. Defaults to '*' so a client can connect using
# the server's IP/hostname out of the box; set DJANGO_ALLOWED_HOSTS (comma or
# space separated, e.g. "10.0.0.5,cr-app.internal,localhost") to restrict it.
ALLOWED_HOSTS = env_list('DJANGO_ALLOWED_HOSTS', '') or ['*']

# Origins allowed to submit POSTs (Django's CSRF check compares Origin/Referer
# against these). Needed when the app is reached through nginx/TLS or by a host
# name other than the Host header, e.g.
#   DJANGO_CSRF_TRUSTED_ORIGINS=https://cr-app.internal,http://10.0.0.5
CSRF_TRUSTED_ORIGINS = env_list('DJANGO_CSRF_TRUSTED_ORIGINS', '')

# Running behind a reverse proxy (nginx)? Trust its forwarding headers so Django
# builds correct absolute URLs and knows when the client used HTTPS.
if env_bool('DJANGO_BEHIND_PROXY', 'False'):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    USE_X_FORWARDED_HOST = True

# Optional hardened cookie flags for HTTPS deployments.
if env_bool('DJANGO_SECURE_COOKIES', 'False'):
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Login sessions are stored in the DB so they survive a Waitress restart.
SESSION_ENGINE = 'django.contrib.sessions.backends.db'

# Idle timeout. SESSION_COOKIE_AGE alone is an absolute lifetime; the
# SessionIdleTimeoutMiddleware below refreshes it on real user activity only,
# which turns it into an inactivity timeout. Dashboard polling is excluded.
SESSION_COOKIE_AGE = int(os.getenv('USER_IDLE_TIMEOUT_SECONDS', '1800'))
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
USER_IDLE_TIMEOUT_SECONDS = SESSION_COOKIE_AGE

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'dashboard.apps.DashboardConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    *(['whitenoise.middleware.WhiteNoiseMiddleware'] if _HAS_WHITENOISE else []),
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'dashboard.middleware.LogContextMiddleware',
    'dashboard.middleware.SingleDeviceSessionMiddleware',
    'dashboard.middleware.SessionIdleTimeoutMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'dashboard.middleware.CustomExceptionMiddleware',
]

# ── Security headers ─────────────────────────────────────────────────────
# CSP must sit high in the stack (right after SecurityMiddleware).
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'same-origin'

if _HAS_CSP and env_bool('DJANGO_ENABLE_CSP', 'True'):
    MIDDLEWARE.insert(1, 'django.middleware.csp.ContentSecurityPolicyMiddleware')
    # The app relies on inline scripts/styles, same-origin iframes, the
    # loopback Outlook helper (HTTP) and WebSockets for live updates.
    SECURE_CSP = {
        'default-src': ["'self'"],
        'script-src': ["'self'", "'unsafe-inline'"],
        'style-src': ["'self'", "'unsafe-inline'"],
        'img-src': ["'self'", 'data:', 'blob:'],
        'font-src': ["'self'", 'data:'],
        'connect-src': [
            "'self'", 'ws:', 'wss:',
            'http://127.0.0.1:8765', 'http://localhost:8765',
        ],
        'frame-src': ["'self'"],
        'frame-ancestors': ["'self'"],
        'form-action': ["'self'"],
        'base-uri': ["'self'"],
        'object-src': ["'none'"],
        'media-src': ["'self'"],
    }

# HSTS / HTTPS redirect are opt-in because the app may be served over plain HTTP
# on an intranet. Enable them (with real TLS) in production:
#   DJANGO_HSTS_SECONDS=31536000 DJANGO_SSL_REDIRECT=True
SECURE_HSTS_SECONDS = int(os.getenv('DJANGO_HSTS_SECONDS', '0'))
if SECURE_HSTS_SECONDS:
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool('DJANGO_HSTS_INCLUDE_SUBDOMAINS', 'False')
    SECURE_HSTS_PRELOAD = env_bool('DJANGO_HSTS_PRELOAD', 'False')
if env_bool('DJANGO_SSL_REDIRECT', 'False'):
    SECURE_SSL_REDIRECT = True

# Uploads: the mail API accepts multipart attachments and inline images, so the
# request body limits are raised above Django's 2.5 MB default.
DATA_UPLOAD_MAX_MEMORY_SIZE = int(
    os.getenv('DJANGO_MAX_UPLOAD_BYTES', str(52 * 1024 * 1024))
)
DATA_UPLOAD_MAX_NUMBER_FILES = int(os.getenv('DJANGO_MAX_UPLOAD_FILES', '40'))

ROOT_URLCONF = 'cr_process_automation.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / "templates"],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'dashboard.context_processors.selected_regions',
            ],
        },
    },
]

WSGI_APPLICATION = 'cr_process_automation.wsgi.application'

# ASGI (Channels) - WebSockets for live updates (team availability, mail queue).
# Plain HTTP keeps working through WSGI; run daphne (or another ASGI server) to
# enable WebSocket features - the frontend falls back to polling otherwise.
ASGI_APPLICATION = 'cr_process_automation.asgi.application'

# One process -> in-memory layer. Set CHANNEL_REDIS_URL (and install
# channels-redis) when running several ASGI worker processes.
if os.getenv('CHANNEL_REDIS_URL'):
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {'hosts': [os.getenv('CHANNEL_REDIS_URL')]},
        }
    }
else:
    CHANNEL_LAYERS = {
        'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}
    }

# DB_BACKEND / DJANGO_DB_BACKEND select the active database:
#   sqlite     - local file-backed database; Docker is never contacted
#   postgresql - Docker Compose master/replica stack (or explicit DB_* host)
#   auto       - PostgreSQL when the Docker Engine is reachable, else SQLite
try:
    DB_BACKEND = resolve_backend()
except ValueError as exc:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(str(exc)) from exc

if DB_BACKEND == SQLITE:
    _SQLITE_PRIMARY = BASE_DIR / 'db.master.sqlite3'
    _SQLITE_OPTIONS = {
        'timeout': 60,
        'transaction_mode': 'IMMEDIATE',
        'init_command': 'PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;',
    }
    _SQLITE_TEST = {}
    _sqlite_test_name = os.getenv('DJANGO_TEST_DB_NAME', '')
    if _sqlite_test_name:
        # Opt-in file-backed test DB (browser/live-server tests need SQLite's
        # busy timeout to serialize threads; the default in-memory shared-cache
        # DB raises "database table is locked" immediately). Other suites rely
        # on the default in-memory DB, so this is never enabled implicitly.
        if not os.path.isabs(_sqlite_test_name):
            _sqlite_test_name = str(BASE_DIR / _sqlite_test_name)
        _SQLITE_TEST = {'NAME': _sqlite_test_name}
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': _SQLITE_PRIMARY,
            'OPTIONS': _SQLITE_OPTIONS,
            'TEST': _SQLITE_TEST,
        },
        # The router migrates 'default' only. Point reads at the same file so a
        # separate, unmigrated replica file can never serve empty/stale data.
        'replica': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': _SQLITE_PRIMARY,
            'OPTIONS': _SQLITE_OPTIONS,
            'TEST': {
                'MIRROR': 'default',
            },
        },
    }
elif DB_BACKEND == POSTGRESQL:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('DB_NAME', 'master_db'),
            'USER': os.getenv('DB_USER'),
            'PASSWORD': os.getenv('DB_PASSWORD'),
            'HOST': os.getenv('DB_HOST', '127.0.0.1'),
            'PORT': os.getenv('DB_PORT', '5432'),
        },
        'replica': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('DB_NAME_REPLICA', os.getenv('DB_NAME', 'master_db')),
            'USER': os.getenv('DB_USER_REPLICA', os.getenv('DB_USER')),
            'PASSWORD': os.getenv('DB_PASSWORD_REPLICA', os.getenv('DB_PASSWORD')),
            'HOST': os.getenv('DB_HOST_REPLICA', '127.0.0.1'),
            'PORT': os.getenv('DB_PORT_REPLICA', '5433'),
            'TEST': {
                'MIRROR': 'default',
            }
        }
    }
else:  # pragma: no cover - resolve_backend() only returns the two values above
    raise RuntimeError(f'Unsupported database backend: {DB_BACKEND}')

# DB_REPLICA_PATH = BASE_DIR / "db.replica.sqlite3"
# DB_RESTORE_PATH = BASE_DIR / "db.master.sqlite3"

DATABASE_ROUTERS = ['cr_process_automation.routers.CoWRouter',]

# BASE_DIR = Path(__file__).resolve().parent.parent
# LOGS_DIR = BASE_DIR / 'logs'
LOGS_DIR = Path(HOST_DOWNLOAD_DIR) / 'logs'
try:
    # Create the download directory tree if needed. The base path may not
    # exist on every host (e.g. a deploy box where DJANGO_DOWNLOAD_DIR is not
    # set yet), so create parents instead of assuming the folder exists.
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    # Fall back to a logs folder beside the project so settings import (and
    # therefore every management command) can never fail on a missing path.
    LOGS_DIR = BASE_DIR / 'logs'
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        # Project-wide line format:
        # [30-Dec-2026, 11:27:00 AM] - [user] - [Role] - [Task] - [INFO]:- message
        'bridge': {
            '()': 'dashboard.utils.log_format.BridgeFormatter',
        },
        'verbose': {
            'format': '{levelname} {asctime} {module} {process:d} {thread:d} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'file': {
            'level': 'ERROR',
            'class': 'logging.FileHandler',
            'filename': LOGS_DIR / 'errors.log',
            'formatter': 'bridge',
        },
        'console': {
            'level': 'ERROR',
            'class': 'logging.StreamHandler',
            'formatter': 'bridge',
        },
        'notice_file': {
            'level': 'INFO',
            'class': 'logging.FileHandler',
            'filename': LOGS_DIR / 'notice_timing.log',
            'formatter': 'bridge',
        },
        'app_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'app.log',
            'maxBytes': 5 * 1024 * 1024,
            'backupCount': 3,
            'formatter': 'bridge',
        },
    },
    'root': {
        'handlers': ['file', 'console'],
        'level': 'ERROR',
    },
    'loggers': {
        'dashboard': {
            'handlers': ['file', 'console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'dashboard.notice': {
            'handlers': ['notice_file'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}


AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
USE_I18N = True
USE_TZ = True
TIME_ZONE = 'Asia/Kolkata'


STATIC_URL = '/static/'
STATICFILES_DIRS = []
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = '/media/'
# MEDIA_ROOT = BASE_DIR / 'media'
MEDIA_ROOT = Path(HOST_DOWNLOAD_DIR) / 'media'

# Static files are served by WhiteNoise (when installed) so the deployment does
# not require nginx/Apache just to deliver CSS/JS. With a reverse proxy in front
# you can additionally point /static/ at STATIC_ROOT for extra performance.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        # The manifest storage requires a collectstatic'd manifest, which
        # development deliberately skips (WhiteNoise serves via finders when
        # DEBUG). Using it in DEBUG makes any newly added static file 500 the
        # page it is referenced from until collectstatic runs.
        'BACKEND': (
            'whitenoise.storage.CompressedManifestStaticFilesStorage'
            if _HAS_WHITENOISE and not DEBUG
            else 'django.contrib.staticfiles.storage.StaticFilesStorage'
        ),
    },
}

if _HAS_WHITENOISE:
    # During development serve straight from the app dirs (no collectstatic);
    # in production serve the collected, hashed files from STATIC_ROOT.
    WHITENOISE_USE_FINDERS = DEBUG
    WHITENOISE_AUTOREFRESH = DEBUG
    WHITENOISE_MAX_AGE = 0 if DEBUG else 31536000

# LOGIN_URL = '/admin/login/'
# LOGIN_REDIRECT_URL = '/'
# LOGOUT_REDIRECT_URL = '/admin/login/'

AUTH_USER_MODEL = "dashboard.UserManagement"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "cr_planning"
LOGOUT_REDIRECT_URL = "login"

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# CACHES = {
#     "default": {
#         "BACKEND": "django_redis.cache.RedisCache",
#         # Update this URL if your Redis is hosted elsewhere (e.g., AWS ElastiCache)
#         "LOCATION": "redis://127.0.0.1:6379/1", 
#         "OPTIONS": {
#             "CLIENT_CLASS": "django_redis.client.DefaultClient",
#         }
#     }
# }

X_FRAME_OPTIONS = 'SAMEORIGIN'



CR_WISE_STATUS_FIELDS = [
    "id", "sno", "execution_date", "cr_no", "activity_description", "region", "circle",
    "CR_Hygiene_Checks", "Install_Test_Plan_Downloads",
    "MOP_Attachment", "CR_Approvals",
]

SELECTED_DATE_TABLE_FIELDS = [
    "id", "sno", "ms_project", "execution_date", "maintenance_window", "cr_no",
    "priority", "risk", "region", "circle", "activity_description", "node_details", "node_count",
    "bpms_cr_yes_no", "planning_status", "activity_executor",
    "auditor_name", "activity_status", "reason_for_rollback_cancel", "technical_validator",
    "service_affecting", "impact", "test_cases", "kpi_name", "kpi_spoc_night",
    "kpi_spoc_morning", "inter_domain_activity", "inter_domain_kpi_required",
    "inter_domain_measuring_kpis", "activity_type", "vendor", "protocol",
    "execution_type", "cli_availability", "team", "scheduled_start_date",
    "scheduled_end_date", "niam_ticket_required", "niam_node_type", "additional_info",
    # CoW metadata fields for context
    "is_active", "version", "parent_reference_id",
]


PLANNING_SHEET_COLUMNS = [
    "S.No.", "MS/Project", "Execution Date", "Maintainence Window", "CR No", "Priority", "Risk", "Region", 
    "Circle", "Node Details", "Node Count", "Activity Description", "BPMS CR (Yes/No)", "Planning Status", 
    "Activity Executor", "Auditor Name", "Activity Status", "Reason For Rollback/Cancel", "Technical Validator", 
    "Service Affecting", "Impact", "Test Cases", "KPI Name", "KPI SPOC (Night)", "KPI SPOC (Morning)", "Inter-Domain Activity", 
    "Inter-Domain KPI Required", "Inter-Domain Measuring KPIs", "Activity Type",	"Vendor", "Protocol", "Execution Type", 
    "CLI Availability", "Team",	"Scheduled Start Date+", "Scheduled End Date+", "NIAM Ticket Required (Yes/No)", 
    "NIAM Node Type", "Additional Info"
]


PL_TO_DB_COLUMNS_MAPPING = {
        "S.No.": "sno", "MS/Project": "ms_project", "Execution Date": "execution_date",
        "Maintainence Window": "maintenance_window", "CR No": "cr_no", "Priority": "priority",
        "Risk": "risk", "Region": "region", "Circle": "circle", "Node Details": "node_details",
        "Node Count": "node_count", "Activity Description": "activity_description",
        "BPMS CR (Yes/No)": "bpms_cr_yes_no", "Planning Status": "planning_status",
        "Activity Executor": "activity_executor", "Auditor Name": "auditor_name",
        "Activity Status": "activity_status", "Reason For Rollback/Cancel": "reason_for_rollback_cancel",
        "Technical Validator": "technical_validator", "Service Affecting": "service_affecting",
        "Impact": "impact", "Test Cases": "test_cases", "KPI Name": "kpi_name",
        "KPI SPOC (Night)": "kpi_spoc_night", "KPI SPOC (Morning)": "kpi_spoc_morning",
        "Inter-Domain Activity": "inter_domain_activity",
        "Inter-Domain KPI Required": "inter_domain_kpi_required",
        "Inter-Domain Measuring KPIs": "inter_domain_measuring_kpis",
        "Activity Type": "activity_type", "Vendor": "vendor", "Protocol": "protocol",
        "Execution Type": "execution_type", "CLI Availability": "cli_availability", "Team": "team",
        "Scheduled Start Date+": "scheduled_start_date", "Scheduled End Date+": "scheduled_end_date",
        "NIAM Ticket Required (Yes/No)": "niam_ticket_required", "NIAM Node Type": "niam_node_type",
        "Additional Info": "additional_info",
    }

DB_TO_PL_COLUMNS_MAPPING = {
    value : key for key, value in PL_TO_DB_COLUMNS_MAPPING.items()
}

DB_TO_NIAM_CIRCLE_COLUMNS_MAPPING = {
    "sno": "SNO", "circle": "Circle", "niam_circles": "NIAM Circles",
    "circle_name": "NIAM Circle Name"
}



BMC_REMEDY_IFRAME_MODAL_WATCHER_JS = r"""
(() => {
  if (window.__bmcModalWatcherInstalled) return;
  window.__bmcModalWatcherInstalled = true;

  window.__remedyModalState = {
    handled: false,
    type: null,
    message: null
  };

  function isRemedyModal(el) {
    if (!(el instanceof HTMLElement)) return false;
    const header = el.querySelector('.x-window-header, .x-window-header-text');
    const buttons = el.querySelectorAll('button');
    return header && buttons.length > 0;
  }

  function txt(el) {
    return (el.innerText || el.value || '').toLowerCase();
  }

  function record(type, message) {
    window.__remedyModalState.handled = true;
    window.__remedyModalState.type = type;
    window.__remedyModalState.message = message.slice(0, 300);
  }

  function handle(modal) {
    const text = txt(modal);

    // Confirm Save Request → YES
    if (
      text.includes("confirm save request") ||
      text.includes("do you want to save the current request")
    ) {
      //const yesBtn = [...modal.querySelectorAll('button')]
      //  .find(b => txt(b).includes('yes'));
      //if (yesBtn) {
      //  yesBtn.click();
      //  record("confirm_save", text);
      //  return;

      const noBtn = [...modal.querySelectorAll('button')]
        .find(b => txt(b).includes('no'));
      if (noBtn) {
        noBtn.click();
        record("confirm_save", text);
        return;
      }
    }

    // All other Remedy popups → OK
    const okBtn = [...modal.querySelectorAll('button')]
      .find(b => txt(b).includes('ok'));
    if (okBtn) {
      okBtn.click();
      record("error_or_info", text);
    }
  }

  const observer = new MutationObserver(muts => {
    for (const m of muts) {
      for (const n of m.addedNodes) {
        if (isRemedyModal(n)) handle(n);
      }
    }
  });

  observer.observe(document.body, { childList: true, subtree: true });
})();
"""


