#!/usr/bin/env python3
"""Run only database-free Company Context auth tests, without Django's DB runner."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from django.conf import settings

settings.configure(
    SECRET_KEY='synthetic-company-context-auth-tests-only',
    INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    DEFAULT_CHARSET='utf-8', USE_TZ=True, ALLOWED_HOSTS=['testserver'],
)
import django

django.setup()
suite = unittest.defaultTestLoader.loadTestsFromName('core.tests.test_company_context_auth')
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not result.wasSuccessful())
