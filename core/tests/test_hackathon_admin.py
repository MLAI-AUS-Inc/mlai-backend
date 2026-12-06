from django.test import TestCase
from django.urls import reverse

from core.models import Hackathon, User


class HackathonAdminTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser(
            email='admin@example.com',
            password='AdminPass123!',
        )
        self.client.force_login(self.admin_user)

    def test_changelist_loads(self):
        Hackathon.objects.create(
            name='Existing',
            slug='existing',
            description='',
            start_date='2026-01-01',
            end_date='2026-01-02',
        )
        response = self.client.get(reverse('admin:core_hackathon_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'existing')

    def test_admin_can_create_hackathon_by_slug(self):
        response = self.client.post(
            reverse('admin:core_hackathon_add'),
            {
                'name': 'Hacks of Kindness',
                'slug': 'kindness',
                'description': 'Random Hacks of Kindness 2026',
                'start_date': '2026-12-04',
                'end_date': '2026-12-05',
                'bg_image_url': '',
                '_save': 'Save',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Hackathon.objects.filter(slug='kindness').exists())
