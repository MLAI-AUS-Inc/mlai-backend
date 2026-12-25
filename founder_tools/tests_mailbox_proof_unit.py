"""DB/network-free coverage of the proof that somebody holds a mailbox at a company's own domain.

Domain matching is pure. The proof itself reads two models, which these tests
replace with in-memory rows (``Rows``) supporting just the lookups it uses.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from itertools import count
from types import SimpleNamespace as NS
from unittest.mock import patch

from django.test import SimpleTestCase

from founder_tools import mailbox_proof as proof
from founder_tools.mailbox_proof import covers, free_mail, public_host, registrable_domain

NOW = datetime(2026, 10, 30, tzinfo=dt_timezone.utc)
LOOKUPS = {"isnull", "iendswith", "gte", "lt"}


def _value(row, parts):
    for part in parts:
        row = row.get(part) if isinstance(row, dict) else getattr(row, part, None)
    return row


def _same(got, want):
    if hasattr(want, "pk"):
        return getattr(got, "pk", object()) == want.pk
    return got == want


def _match(row, key, want):
    parts = key.split("__")
    lookup = parts.pop() if len(parts) > 1 and parts[-1] in LOOKUPS else "exact"
    got = _value(row, parts)
    if lookup == "isnull":
        return (got is None) is want
    if lookup == "iendswith":
        return isinstance(got, str) and got.lower().endswith(want.lower())
    if lookup in {"gte", "lt"}:
        return got is not None and (got >= want if lookup == "gte" else got < want)
    return _same(got, want)


class Rows:
    """The slice of the queryset API the proof uses, over in-memory rows."""

    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, **lookups):
        return Rows(row for row in self.rows if all(_match(row, key, want) for key, want in lookups.items()))

    def exclude(self, **lookups):
        return Rows(row for row in self.rows if not all(_match(row, key, want) for key, want in lookups.items()))

    def values_list(self, field, flat=False):
        assert flat
        return Rows(_value(row, field.split("__")) for row in self.rows)

    def exists(self):
        return bool(self.rows)

    def __getitem__(self, index):
        return Rows(self.rows[index]) if isinstance(index, slice) else self.rows[index]

    def __iter__(self):
        return iter(self.rows)


class World:
    """Synthetic tenants, founders and the email codes that may prove a mailbox."""

    def __init__(self):
        self.ids = count(1)
        self.companies, self.challenges = [], []

    def org(self, domain):
        return NS(pk=next(self.ids), domain=domain)

    def founder(self, org, email, *, verified=True):
        # Joined a month ago and last saved (profile, address) a day ago.
        user = NS(pk=next(self.ids), is_active=True, email=email, email_verified_at=NOW if verified else None,
                  date_joined=NOW - timedelta(days=30), updated_at=NOW - timedelta(days=1))
        self.company(org, user)
        return user

    def company(self, org, user, domain=None):
        self.companies.append(NS(organization=org, profile=NS(user=user), domain=domain or (org.domain if org else "")))

    def code(self, user, email, *, consumed=True, requested=NOW):
        self.challenges.append(NS(user=user, email_digest=proof.email_digest(email), created_at=requested,
                                  consumed_at=requested + timedelta(minutes=1) if consumed else None))

    def proven(self, owner, org, domain):
        with patch.object(proof.CommunityChatEmailCodeChallenge, "objects", Rows(self.challenges)), \
                patch.object(proof.VibeRaisingCompany, "objects", Rows(self.companies)):
            return proof.mailbox_proven(owner, org, public_host(domain))


class DomainMatchingTests(SimpleTestCase):
    def test_every_spelling_of_one_site_normalizes_to_the_same_host(self):
        for value in ("pawshare.com.au", "PawShare.com.au.", "www.pawshare.com.au", "https://WWW.PawShare.com.au:443/blog/?x=1",
                      "http://pawshare.com.au:8080", "//pawshare.com.au/"):
            self.assertEqual(public_host(value), "pawshare.com.au", value)
        self.assertEqual(public_host("bücher.de"), "xn--bcher-kva.de")
        self.assertEqual(public_host("XN--BCHER-KVA.DE"), "xn--bcher-kva.de")
        self.assertEqual(public_host("ＥＸＡＭＰＬＥ．ｃｏｍ"), "example.com")
        self.assertEqual(public_host("www.co.uk"), "co.uk")

    def test_anything_that_is_not_a_public_dns_name_is_refused(self):
        for value in (None, "", " ", "localhost", "intranet", "a.localhost", "startup-1.invalid", "127.0.0.1", "[::1]", "::1",
                      "10.0.0.1:80", "1.2.3.4.5", "owner@pawshare.com.au", "https://a:b@pawshare.com.au", "ftp://pawshare.com.au",
                      "javascript:alert(1)", "pawshare.com.au:99999", "pawshare.com.au:port", "a_b.com", "-a.com", "a..com",
                      ".a.com", "pawshare com.au", "pawshare\\.com.au", "a%2e.com", "😀.com", "x" * 64 + ".com",
                      ".".join(["a"] * 128) + ".com"):
            self.assertEqual(public_host(value), "", value)

    def test_the_registrable_domain_stops_at_public_suffixes_and_shared_hosts(self):
        for host, registrable in (("blog.pawshare.com.au", "pawshare.com.au"), ("pawshare.com.au", "pawshare.com.au"),
                                  ("shop.acme.co.uk", "acme.co.uk"), ("acme.au", "acme.au"), ("docs.example.com", "example.com"),
                                  ("x.alice.github.io", "alice.github.io"), ("acme.co.jp", "acme.co.jp"), ("acme.us", "acme.us"),
                                  ("www2.acme.qc.ca", "acme.qc.ca"), ("acme.gr.jp", "acme.gr.jp")):
            self.assertEqual(registrable_domain(host), registrable, host)
        for host in ("com.au", "co.uk", "nsw.au", "github.io", "pages.dev", "health.nsw.gov.au", "unimelb.edu.au", "mit.edu",
                     "ox.ac.uk", "qc.ca", "gr.jp"):
            self.assertEqual(registrable_domain(host), "", host)

    def test_startup_names_on_vanity_country_domains_are_registrable(self):
        # R2-BEB-4: the wide second-level list (vic, id, lg, act, info, go, conf, wa, nt, me) is for .au, .jp, .uk, ...
        for host in ("vic.ai", "id.me", "lg.ai", "act.io", "info.ai", "go.co", "conf.io", "wa.io", "nt.io", "me.co",
                     "acme.io", "acme.ai", "acme.co", "acme.me", "acme.sh", "acme.gg", "acme.vc", "acme.so", "acme.tv"):
            self.assertEqual(registrable_domain(host), host, host)
            self.assertEqual(registrable_domain(f"blog.{host}"), host, host)
        for suffix in ("com.ai", "off.ai", "com.io", "org.io", "com.co", "info.co", "nom.co", "co.me", "its.me", "com.sh",
                       "co.gg", "me.so", "co.im", "per.la", "gov.io", "edu.co", "go.pw"):
            self.assertEqual(registrable_domain(suffix), "", suffix)
        self.assertEqual(registrable_domain("shop.acme.com.ai"), "acme.com.ai")
        self.assertEqual(registrable_domain("x.acme.ltd.co.im"), "acme.ltd.co.im")
        self.assertEqual(registrable_domain("ltd.co.im"), "")
        self.assertEqual(registrable_domain("x.agency.gov.io"), "")
        # The wide list still holds everywhere else.
        for host, registrable in (("x.acme.vic.au", "acme.vic.au"), ("acme.id.au", "acme.id.au"), ("acme.lg.jp", ""),
                                  ("acme.me.uk", "acme.me.uk"), ("acme.co.nz", "acme.co.nz"), ("acme.on.ca", "acme.on.ca")):
            self.assertEqual(registrable_domain(host), registrable, host)
        for suffix in ("vic.au", "id.au", "me.uk", "info.pl", "conf.au"):
            self.assertEqual(registrable_domain(suffix), "", suffix)

    def test_one_tenant_of_a_nested_shared_root_never_covers_the_others(self):
        for root, tenant in (("up.railway.app", "x.up.railway.app"), ("my.canva.site", "x.my.canva.site"),
                             ("blogspot.com.au", "x.blogspot.com.au"), ("blogspot.de", "x.blogspot.de"),
                             ("uk.com", "acme.uk.com"), ("medium.com", "x.medium.com"), ("eu.org", "acme.eu.org"),
                             ("qc.ca", "acme.qc.ca")):
            self.assertEqual(registrable_domain(root), "", root)
            self.assertEqual(registrable_domain(tenant), tenant, tenant)
            self.assertFalse(covers(root, tenant), root)

    def test_deep_cloud_roots_tunnels_and_wildcard_dns_are_never_claimable(self):
        for host in ("bob.s3.amazonaws.com", "s3.amazonaws.com", "bob.s3-website-us-east-1.amazonaws.com",
                     "x.execute-api.us-east-1.amazonaws.com", "app.us-east-1.elasticbeanstalk.com", "svc-abc.a.run.app",
                     "proj.cloudfunctions.net", "acct.blob.core.windows.net", "x.r.appspot.com", "x.2.azurestaticapps.net",
                     "abc.ngrok-free.app", "abc.ngrok.io", "x.trycloudflare.com", "127.0.0.1.nip.io", "x.sslip.io",
                     "victim-com.translate.goog", "victim-com.cdn.ampproject.org", "x.replit.dev"):
            self.assertEqual(registrable_domain(public_host(host)), "", host)

    def test_government_and_education_namespaces_are_never_claimable(self):
        for host in ("x.nhs.uk", "nhs.uk", "x.police.uk", "x.gc.ca", "x.canada.ca", "x.gouv.qc.ca", "x.europa.eu", "x.bund.de",
                     "x.k12.ca.us", "k12.ca.us", "ca.us", "ci.sf.ca.us", "x.lg.jp", "x.tokyo.jp", "x.school.nz", "x.health.nz"):
            self.assertEqual(registrable_domain(host), "", host)
        self.assertFalse(covers("k12.ca.us", "x.k12.ca.us"))

    def test_a_record_covers_its_own_domain_and_subdomains_only(self):
        self.assertTrue(covers("pawshare.com.au", "pawshare.com.au"))
        self.assertTrue(covers("https://www.pawshare.com.au/", "blog.pawshare.com.au"))
        self.assertTrue(covers("bücher.de", "xn--bcher-kva.de"))
        self.assertTrue(covers("alice.github.io", "alice.github.io"))
        self.assertFalse(covers("blog.pawshare.com.au", "pawshare.com.au"))
        self.assertFalse(covers("shop.pawshare.com.au", "blog.pawshare.com.au"))
        self.assertFalse(covers("notpawshare.com.au", "pawshare.com.au"))
        self.assertFalse(covers("com.au", "pawshare.com.au"))
        self.assertFalse(covers("github.io", "alice.github.io"))
        self.assertFalse(covers("alice.github.io", "bob.github.io"))
        self.assertFalse(covers("", "pawshare.com.au"))
        self.assertFalse(covers(None, "pawshare.com.au"))

    def test_mail_providers_are_recognised_across_countries_isps_relays_and_disposable_inboxes(self):
        for domain in ("gmail.com", "outlook.com.au", "bigpond.net.au", "mail.yahoo.com", "web.de", "gmx.de", "gmx.at",
                       "t-online.de", "orange.fr", "free.fr", "laposte.net", "libero.it", "naver.com", "daum.net",
                       "hanmail.net", "yandex.ru", "ya.ru", "inbox.ru", "list.ru", "bk.ru", "rediffmail.com", "seznam.cz",
                       "wp.pl", "o2.pl", "onet.pl", "protonmail.ch", "proton.ch", "tutanota.de", "tuta.com", "duck.com",
                       "mailbox.org", "posteo.de", "aim.com", "comcast.net", "verizon.net", "att.net", "sbcglobal.net",
                       "btinternet.com", "sky.com", "virginmedia.com", "shaw.ca", "rogers.com", "xtra.co.nz",
                       "skymail.com.au", "aussiebb.com.au", "sina.com", "sohu.com", "foxmail.com", "yeah.net", "email.com",
                       "usa.com", "fastmail.net", "fastmail.org", "fastmail.com.au", "yahoo.fr", "yahoo.co.jp",
                       "yahoo.co.in", "hotmail.fr", "hotmail.de", "live.co.uk", "mailinator.com", "yopmail.com",
                       "guerrillamail.com", "sharklasers.com", "10minutemail.com", "temp-mail.org", "simplelogin.com",
                       "addy.io", "mozmail.com", "relay.firefox.com"):
            self.assertTrue(free_mail(public_host(domain)), domain)
        for domain in ("pawshare.com.au", "notgmail.com", "liveshop.com", "mail.pawshare.com.au", "google.com"):
            self.assertFalse(free_mail(public_host(domain)), domain)


class MailboxProofTests(SimpleTestCase):
    def setUp(self):
        self.world = World()
        self.org = self.world.org("pawshare.example.com")
        self.owner = self.world.founder(self.org, "founder@founders.example.org")

    def proven(self, domain):
        return self.world.proven(self.owner, self.org, domain)

    def prove_mailbox(self, email):
        self.owner.email = email
        self.world.code(self.owner, email)

    def test_a_verified_stamp_without_proof_for_the_current_address_proves_nothing(self):
        # BEB-2: email_verified_at survives a profile email change.
        self.world.code(self.owner, self.owner.email)
        self.owner.email = "ceo@victim-brand.com"
        self.assertFalse(self.proven("victim-brand.com"))

    def test_a_consumed_code_for_the_current_work_address_is_proof(self):
        self.prove_mailbox("founder@brand.example.com")
        self.assertTrue(self.proven("brand.example.com"))
        self.assertTrue(self.proven("www.brand.example.com"))
        self.assertTrue(self.proven("blog.brand.example.com"))
        self.assertFalse(self.proven("other-brand.example.com"))
        self.owner.email_verified_at = None
        self.assertFalse(self.proven("brand.example.com"))

    def test_an_address_that_is_not_one_address_proves_nothing(self):
        for email in ("", "founder", "a@b@brand.example.com"):
            self.prove_mailbox(email)
            self.assertFalse(self.proven("brand.example.com"), email)

    def test_a_code_mailed_to_the_address_held_at_delivery_never_proves_the_typed_one(self):
        # R2-BEB-1: a challenge records the typed address, but the outbox mails user.email at delivery.
        world = World()
        org = world.org("victim-brand.com")  # first claim of a typed website
        attacker = world.founder(org, "attacker@gmail.com")
        requested = NOW - timedelta(minutes=10)
        attacker.email, attacker.updated_at = "ceo@victim-brand.com", requested - timedelta(seconds=5)  # PATCH /profile
        world.code(attacker, "ceo@victim-brand.com", requested=requested)  # a code for the typed address
        # PATCH back to attacker@gmail.com before delivery: the code reaches that address. The attacker consumes it
        # and PATCHes the address back.
        attacker.updated_at = requested + timedelta(minutes=2)
        self.assertFalse(world.proven(attacker, org, "victim-brand.com"))
        # Swapping back before consuming the code changes nothing either.
        attacker.updated_at = requested + timedelta(seconds=30)
        self.assertFalse(world.proven(attacker, org, "victim-brand.com"))
        # Without the swaps, the same code is proof.
        attacker.updated_at = requested - timedelta(seconds=5)
        self.assertTrue(world.proven(attacker, org, "victim-brand.com"))

    def test_a_code_counts_only_while_the_account_is_unsaved_since_it_was_requested(self):
        self.prove_mailbox("founder@brand.example.com")
        self.assertTrue(self.proven("brand.example.com"))
        self.owner.updated_at = NOW + timedelta(hours=1)  # any later profile or admin save
        self.assertFalse(self.proven("brand.example.com"))
        self.world.code(self.owner, self.owner.email, requested=NOW + timedelta(hours=2))
        self.assertTrue(self.proven("brand.example.com"))
        # An account never saved since updated_at existed has only sign-up codes to go on.
        self.owner.updated_at = None
        self.assertFalse(self.proven("brand.example.com"))

    def test_a_sign_up_code_counts_whatever_was_saved_since(self):
        # A sign-up code is requested before the account exists and mailed to the typed address itself.
        self.owner.email = "founder@brand.example.com"
        self.world.code(self.owner, self.owner.email, requested=self.owner.date_joined - timedelta(minutes=5))
        self.owner.updated_at = NOW
        self.assertTrue(self.proven("brand.example.com"))
        self.owner.updated_at = None
        self.assertTrue(self.proven("brand.example.com"))
        self.owner.email = "founder@other-brand.example.com"
        self.assertFalse(self.proven("other-brand.example.com"))

    def test_an_unconsumed_code_or_another_users_code_proves_nothing(self):
        self.owner.email = "founder@brand.example.com"
        self.world.code(self.owner, self.owner.email, consumed=False)
        self.world.code(NS(pk=999), self.owner.email)
        self.assertFalse(self.proven("brand.example.com"))

    def test_a_domain_with_verified_members_in_other_organisations_is_a_mail_provider(self):
        self.prove_mailbox("founder@brand.example.com")
        other = self.world.org("elsewhere.example.org")
        # The owner's own second startup and an unverified stranger say nothing about the domain.
        self.world.company(other, self.owner)
        self.world.founder(other, "stranger@brand.example.com", verified=False)
        self.assertTrue(self.proven("brand.example.com"))
        self.world.founder(other, "member@BRAND.example.com")
        self.assertFalse(self.proven("brand.example.com"))

    def test_another_organisations_website_counts_whatever_spelling_it_was_stored_under(self):
        # BEB-7: Organization.domain keeps ports and trailing dots.
        for stored in ("elsewhere.com", "elsewhere.com.", "elsewhere.com:443", "https://elsewhere.com/", "ELSEWHERE.COM",
                       "elsewhere.com:abc"):
            world = World()
            org = world.org("brand.example.com")
            owner = world.founder(org, "founder@brand.example.com")
            world.code(owner, owner.email)
            self.assertTrue(world.proven(owner, org, "brand.example.com"), stored)
            world.founder(world.org(stored), "member@brand.example.com")
            self.assertFalse(world.proven(owner, org, "brand.example.com"), stored)

    def test_a_co_founder_whose_other_company_has_no_website_says_nothing_about_the_domain(self):
        # R2-BEB-3: orgs are single-owner, so a co-founder's own company row lives in another organisation.
        self.prove_mailbox("sam@acme-robotics.com.au")
        cofounder = self.world.founder(self.world.org("startup-12.invalid"), "jo@acme-robotics.com.au")
        self.world.company(self.world.org(""), cofounder)
        self.assertTrue(self.proven("acme-robotics.com.au"))
        # A founder with a website of their own elsewhere does mark a shared mail domain.
        self.world.company(self.world.org("jo-side-project.example.net"), cofounder)
        self.assertFalse(self.proven("acme-robotics.com.au"))

    def test_many_members_on_one_mail_domain_mark_a_provider_whatever_their_organisations(self):
        self.prove_mailbox("founder@brand.example.com")
        for index in range(proof.MEMBERS_READ - 1):
            self.world.founder(self.world.org(f"startup-{index}.invalid"), f"member{index}@brand.example.com")
        self.assertTrue(self.proven("brand.example.com"))
        self.world.founder(self.world.org("startup-last.invalid"), "last@brand.example.com")
        self.assertFalse(self.proven("brand.example.com"))

    def test_free_mail_addresses_prove_nothing(self):
        # BEB-3: a genuine mailbox at a provider never claims the provider's own site.
        for provider in ("web.de", "orange.fr", "naver.com", "comcast.net", "yahoo.co.jp", "hotmail.fr", "yandex.ru",
                         "protonmail.ch", "mailinator.com", "gmail.com", "inbox.ai", "zoho.com"):
            world = World()
            org = world.org(provider)
            owner = world.founder(org, f"someone@{provider}")
            world.code(owner, owner.email)
            self.assertFalse(world.proven(owner, org, provider), provider)
            self.assertFalse(world.proven(owner, org, f"mail.{provider}"), provider)
