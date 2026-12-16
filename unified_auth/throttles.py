"""Rate policy for the Unified Auth login screen."""
from rest_framework.throttling import AnonRateThrottle


class UnifiedLoginRateThrottle(AnonRateThrottle):
    scope = 'unified_login'
