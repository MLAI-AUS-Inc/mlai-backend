"""What GitHub tells us about a founder's code: where it is now, what it is called, and whether we may still open it."""
from django.test import override_settings

from content_factory.models import NotificationChannel, OrganizationContentConfig, ResearchAutomation
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation

from .. import heard_from_github, is_ready, owner_left
from .support import founder
from .test_connecting import ON, _Founder


@override_settings(**ON)
class _Ready(_Founder):
    """Ada's website is ready for articles. Its code is ada/site."""

    def setUp(self):
        super().setUp()
        self.connected()
        self.made_ready()

    def hears(self, action, name="ada/site", **about):
        """GitHub tells us of the repository, with the name that it has now."""
        with self.github:
            heard_from_github("repository", {"action": action, "repository": {"id": 1000, "full_name": name, **about}, "installation": {"id": 123}})

    def stands(self):
        """The connection, and what other code reads of it in the settings of the startup."""
        config = OrganizationContentConfig.objects.get(organization=self.company.organization)
        connection = config.website_connection
        self.assertEqual((config.github_repo, config.github_installation_id), (connection.github_repo, connection.installation_id))
        return connection.state, connection.github_repo, connection.installation_id

    def moves(self, name, to):
        """Their code belongs to another account from now on."""
        self.github.repositories[0].update(full_name=name, at=to)
        self.hears("transferred", name)


class TheRepository(_Ready):
    def test_another_name(self):
        for action, name in (("renamed", "ada/banksia-website"), ("privatized", "ada/banksia-website"), ("archived", "ada/put_away.2026")):
            self.hears(action, name)
            self.assertEqual((self.stands(), is_ready(self.connection)), (("connected", name, "123"), True), action)
        self.assertEqual(self.jobs(), [("connect", "done")], "nothing has to be done for that")

    def test_what_is_no_name_or_about_another_one(self):
        for action, name, about in (("renamed", "", {}), ("renamed", "ada", {}), ("renamed", "ada/site/../x", {}), ("renamed", None, {}), ("starred", "ada/other", {}),
                                    ("renamed", "ada/other", {"id": 7}), ("renamed", "ada/other", {"id": "1000"}), ("renamed", "ada/other", {"id": True})):
            self.hears(action, name, **about)
        for odd in (None, [], {}, {"action": "renamed"}, {"action": "renamed", "repository": "ada/other"}):
            heard_from_github("repository", odd)
        self.assertEqual(self.stands(), ("connected", "ada/site", "123"))

    def test_an_account_that_let_us_in_as_well(self):
        """We open it with the key of that account from then on."""
        self.github.also_in("456", "wattle-labs")
        GitHubInstallation.objects.create(user=self.user, installation_id="789", github_user_name="ada-codes", account_login="somebody-else")
        GitHubInstallation.objects.create(user=self.user, installation_id="456", github_user_name="ada-codes", account_login="Wattle-Labs")
        self.moves("wattle-labs/site", to="456")
        self.assertEqual((self.stands(), is_ready(self.connection)), (("connected", "wattle-labs/site", "456"), True))
        self.assertNotIn("789", " ".join(address for _, address in self.github.asked), "the account by that name is asked first")

    def test_an_account_that_did_not(self):
        self.moves("wattle-labs/site", to="456")
        self.assertEqual(self.stands(), ("revoked", "wattle-labs/site", "123"))
        now = self.app.website()
        self.assertEqual((now["state"], now["button"]["does"]), ("not_connected", "reconnect_github"))

    def test_while_github_is_away_nobody_decides_that(self):
        self.github.repositories[0].update(full_name="wattle-labs/site", at="456")
        self.github.away = True
        with self.assertLogs("website_adapter.access", "ERROR"):
            self.hears("transferred", "wattle-labs/site")
        self.assertEqual(self.stands(), ("connected", "wattle-labs/site", "123"), "whoever works on it next finds out")

    def test_one_that_was_deleted(self):
        self.hears("deleted")
        self.assertEqual(self.stands(), ("revoked", "ada/site", "123"))
        self.assertEqual(self.app.website()["button"]["does"], "reconnect_github")


class OurAccess(_Ready):
    def test_what_goes_with_it_and_what_stays(self):
        """A founder's own keys to GitHub, from before this app, are taken back with ours. The topics that we send them every day need no access."""
        organization = self.company.organization
        channel = NotificationChannel.objects.create(organization=organization, user=self.user, channel_type="email", route_id="ada@example.test", consent_state="active")
        research = ResearchAutomation.objects.create(organization=organization, user=self.user, notification_channel=channel)
        OrganizationContentConfig.objects.update(daily_discovery_enabled=True, github_token_encrypted="theirs", github_refresh_token_encrypted="theirs")
        heard_from_github("installation_repositories", {"action": "removed", "installation": {"id": 123}, "repositories_removed": [{"id": 1000}]})
        config = OrganizationContentConfig.objects.get()
        research.refresh_from_db()
        self.assertEqual((config.website_connection.state, config.github_token_encrypted, config.github_refresh_token_encrypted), ("revoked", "", ""))
        self.assertEqual((config.daily_discovery_enabled, research.status), (True, "active"))

    def test_an_owner_who_leaves_the_startup(self):
        """What they had let us open stays closed, whatever they do on GitHub later. Whoever stays connects it again."""
        owner_left(self.company.organization, founder("bo", "456"))
        self.assertEqual(self.connection.state, "connected", "somebody else left")
        owner_left(self.company.organization, self.user)
        self.assertEqual((self.connection.state, self.connection.installation_id, is_ready(self.connection)), ("revoked", "", False))
        for event, said in (("installation", {"action": "unsuspend"}), ("installation_repositories", {"action": "added", "repositories_added": [{"id": 1000}]})):
            heard_from_github(event, {"installation": {"id": 123}, **said})
        self.assertEqual(self.connection.state, "revoked")

    def test_an_owner_who_had_disconnected_it(self):
        WebsiteConnection.objects.update(state="disconnected")
        owner_left(self.company.organization, self.user)
        self.assertEqual(self.connection.state, "disconnected")
