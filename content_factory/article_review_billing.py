"""What a new picture for an article costs."""
from django.conf import settings

from .billing import is_free_content_factory_domain


def image_regeneration_cost(domain):
    """Return the advertised integer price, including the existing free domain."""
    if is_free_content_factory_domain(domain):
        return 0
    value = getattr(settings, "CONTENT_FACTORY_IMAGE_REGENERATION_COST_POINTS", None)
    return value if type(value) is int and value >= 0 else None
