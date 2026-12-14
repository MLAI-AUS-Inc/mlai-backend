#!/usr/bin/env python3
"""Run unified-provider tests using only a disposable SQLite database."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY='synthetic-unified-auth-test-secret-only', DEBUG=True,
    INSTALLED_APPS=['django.contrib.auth','django.contrib.contenttypes',
                    'django.contrib.sessions','oauth2_provider'],
    DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}},
    ROOT_URLCONF='core.tests.test_unified_auth',
    MIDDLEWARE=['django.contrib.sessions.middleware.SessionMiddleware',
                'django.contrib.auth.middleware.AuthenticationMiddleware',
                'django.middleware.csrf.CsrfViewMiddleware'],
    TEMPLATES=[{'BACKEND':'django.template.backends.django.DjangoTemplates',
                'DIRS':[str(Path(__file__).resolve().parents[1]/'core/templates')], 'APP_DIRS':True}],
    DEFAULT_CHARSET='utf-8',USE_TZ=True,ALLOWED_HOSTS=['testserver'],
    REST_FRAMEWORK={'DEFAULT_THROTTLE_RATES':{'auth_endpoint':'100/minute'}},
    OAUTH2_PROVIDER={
        'OAUTH2_VALIDATOR_CLASS':'core.unified_auth.UnifiedOAuthValidator',
        'SCOPES':{'profile':'Read MLAI identity'},'DEFAULT_SCOPES':['profile'],
        'ACCESS_TOKEN_EXPIRE_SECONDS':900,'AUTHORIZATION_CODE_EXPIRE_SECONDS':60,
        'PKCE_REQUIRED':True,'COMPLIANT_BCP_RFC9700_PKCE_METHOD':True,
        'ALLOW_URI_WILDCARDS':False,'ALLOW_LOCALHOST_LOOPBACK':False,
        'ROTATE_REFRESH_TOKEN':True,'REFRESH_TOKEN_REUSE_PROTECTION':True,
    },
)
import django
django.setup()
from core import unified_auth_signals  # noqa: F401
from django.test.runner import DiscoverRunner
labels = sys.argv[1:] or ['core.tests.test_unified_auth']
if labels != ['core.tests.test_unified_auth']:
    raise SystemExit('This isolated runner selects only core.tests.test_unified_auth')
failures=DiscoverRunner(verbosity=1).run_tests(labels)
raise SystemExit(bool(failures))
