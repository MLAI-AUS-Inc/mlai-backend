#!/usr/bin/env python3
"""Run unified-provider tests using only a disposable SQLite database."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY='synthetic-unified-auth-test-secret-only', DEBUG=True,
    INSTALLED_APPS=['django.contrib.auth','django.contrib.contenttypes',
                    'django.contrib.sessions','oauth2_provider','unified_auth.apps.UnifiedAuthConfig'],
    DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}},
    ROOT_URLCONF='unified_auth.tests.test_provider',
    MIDDLEWARE=['django.contrib.sessions.middleware.SessionMiddleware',
                'django.contrib.auth.middleware.AuthenticationMiddleware',
                'django.middleware.csrf.CsrfViewMiddleware'],
    TEMPLATES=[{'BACKEND':'django.template.backends.django.DjangoTemplates',
                'APP_DIRS':True}],
    DEFAULT_CHARSET='utf-8',USE_TZ=True,ALLOWED_HOSTS=['testserver'],
    REST_FRAMEWORK={'DEFAULT_THROTTLE_RATES':{'unified_login':'100/minute'}},
    OAUTH2_PROVIDER={
        'OAUTH2_VALIDATOR_CLASS':'unified_auth.validators.UnifiedOAuthValidator',
        'SCOPES':{'profile':'Read MLAI identity'},'DEFAULT_SCOPES':['profile'],
        'ACCESS_TOKEN_EXPIRE_SECONDS':900,'AUTHORIZATION_CODE_EXPIRE_SECONDS':60,
        'PKCE_REQUIRED':True,'COMPLIANT_BCP_RFC9700_PKCE_METHOD':True,
        'COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT':True,
        'COMPLIANT_BCP_RFC9700_PASSWORD_GRANT':True,
        'COMPLIANT_BCP_RFC9700_ACCESS_TOKEN_TRANSPORT':True,
        'COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS':True,
        'COMPLIANT_BCP_RFC9700_TOKEN_STORAGE':True,
        'OIDC_ISS_ENDPOINT':'http://testserver',
        'ALLOW_URI_WILDCARDS':False,'ALLOW_LOCALHOST_LOOPBACK':False,
        'ROTATE_REFRESH_TOKEN':True,'REFRESH_TOKEN_REUSE_PROTECTION':True,
    },
)
import django
django.setup()
from django.test.runner import DiscoverRunner
labels = sys.argv[1:] or ['unified_auth.tests.test_provider']
if labels != ['unified_auth.tests.test_provider']:
    raise SystemExit('This isolated runner selects only unified_auth.tests.test_provider')
failures=DiscoverRunner(verbosity=1).run_tests(labels)
raise SystemExit(bool(failures))
