"""Explicitly register a first-party public authorization-code client."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Register a unified-login client with exact callback URIs (no schema changes)."

    def add_arguments(self, parser):
        parser.add_argument('--client-id', required=True)
        parser.add_argument('--name', required=True)
        parser.add_argument('--redirect-uri', action='append', required=True)

    def handle(self, *args, **options):
        if not settings.MLAI_UNIFIED_AUTH_ENABLED:
            raise CommandError('Enable MLAI_UNIFIED_AUTH_ENABLED after applying its schema.')
        from unified_auth.redirects import valid_redirect
        from oauth2_provider.models import get_application_model
        if (not options['client_id'] or len(options['client_id']) > 100
                or not all(valid_redirect(uri) for uri in options['redirect_uri'])):
            raise CommandError('Use a client ID and exact HTTPS or HTTP loopback callbacks.')
        application = get_application_model()
        application.objects.update_or_create(client_id=options['client_id'], defaults={
            'name': options['name'], 'client_type': application.CLIENT_PUBLIC,
            'authorization_grant_type': application.GRANT_AUTHORIZATION_CODE,
            'redirect_uris': ' '.join(dict.fromkeys(options['redirect_uri'])),
            'skip_authorization': False,
        })
        self.stdout.write(self.style.SUCCESS('Registered unified login client: ' + options['client_id']))
