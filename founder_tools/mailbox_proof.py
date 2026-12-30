"""Who really holds a mailbox at a company's own domain.

Somebody's email address says which company they belong to only when three
things are true:

- they received an email code at the address they hold now. A code is mailed to
  the address the account holds at delivery, not the one typed when it was
  requested, so it counts only when the account has not been saved since it was
  requested (see :func:`code_received_at`). The proof does not expire: someone
  who leaves a company keeps it until their address changes;
- the address is on that domain or a parent of it, and the domain is not a mail
  provider's;
- no other organisation with a website of its own has verified members on it.

There is no public suffix list in this repository, so domain matching is
deliberately narrow (see ``content_factory.preview_domain_lists``). A record
covers a domain only when it is that domain or a parent of it
(``pawshare.com.au`` covers ``blog.pawshare.com.au``; siblings and children
never cover their parent), and never when the record is itself a public suffix,
a shared hosting root or a government or education namespace.
"""

import ipaddress
import re
from urllib.parse import urlsplit

import idna

from community_chat.email_codes import email_digest
from community_chat.models import CommunityChatEmailCodeChallenge
from content_factory.preview_domain_lists import (CC_SECOND_LEVEL, FREE_MAIL_BRANDS, FREE_MAIL_DOMAINS,
                                                  REGIONAL_SECOND_LEVEL, RESERVED_TLDS, SHARED_HOST_BRANDS,
                                                  SHARED_HOST_SUFFIXES, UNCLAIMABLE_ROOTS, UNCLAIMABLE_SECOND_LEVEL,
                                                  UNCLAIMABLE_TLDS, VANITY_CC_SECOND_LEVEL)
from founder_tools.models import VibeRaisingCompany

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")
# The host part of a stored domain that a strict parse refuses (a stray port word, user info, ...).
STORED_HOST = re.compile(r"(?:[a-z][a-z0-9+.-]*://)?(?:[^@/?#]*@)?([^/:?#\s]+)")
# The most other-organisation members read per mail domain; reaching it marks a mail provider.
MEMBERS_READ = 200


def public_host(value) -> str:
    """The lower-case ASCII host of a bare domain or site URL, or "" when it is not a public DNS name.

    Scheme, port, path, a trailing dot and a leading ``www.`` are dropped and
    international names become their IDNA A-labels, so every spelling of one
    site compares equal. User info, IP addresses and single labels are refused.
    """
    text = str(value or "").strip()
    if not text or len(text) > 2048 or "\\" in text or any(ord(char) < 33 or ord(char) == 127 for char in text):
        return ""
    try:
        parts = urlsplit(text if "://" in text or text.startswith("//") else "//" + text)
        parts.port  # an out-of-range or non-numeric port raises ValueError
    except ValueError:
        return ""
    if parts.scheme not in {"", "http", "https"} or parts.username is not None or parts.password is not None:
        return ""
    host = (parts.hostname or "").rstrip(".")
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    try:
        host = idna.encode(host, uts46=True).decode("ascii") if host else ""
    except (idna.IDNAError, UnicodeError):
        return ""
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2 or not all(LABEL.fullmatch(label) for label in labels)
            or not TLD.fullmatch(labels[-1]) or labels[-1] in RESERVED_TLDS):
        return ""
    if labels[0] == "www" and len(labels) > 2:
        labels = labels[1:]
    return ".".join(labels)


def _under(host: str, roots) -> bool:
    labels = host.split(".")
    return any(".".join(labels[index:]) in roots for index in range(len(labels)))


def _public_suffix_depth(labels) -> int:
    """How many trailing labels form the public suffix the registrant's name sits under, or 0 for none."""
    tld = labels[-1]
    if len(tld) != 2 or len(labels) < 2:
        return 1
    second_levels = VANITY_CC_SECOND_LEVEL.get(tld, CC_SECOND_LEVEL)
    if labels[-2] in second_levels or labels[-2] in REGIONAL_SECOND_LEVEL.get(tld, ()):
        return 0 if labels[-2] in UNCLAIMABLE_SECOND_LEVEL else 2
    # Geographic .us names (ca.us, k12.ca.us) belong to governments and schools.
    if tld == "us" and len(labels[-2]) == 2:
        return 0
    return 1


def registrable_domain(host: str) -> str:
    """The name a registrant holds for ``host`` (``blog.pawshare.com.au`` -> ``pawshare.com.au``), or "" for none.

    ``host`` must come from :func:`public_host`. Public suffixes, shared hosting
    roots and government or education namespaces have no registrable domain.
    """
    if _under(host, UNCLAIMABLE_ROOTS):
        return ""
    labels = host.split(".")
    for index in range(len(labels)):
        if ".".join(labels[index:]) in SHARED_HOST_SUFFIXES:
            return ".".join(labels[index - 1:]) if index else ""
    if labels[-1] in UNCLAIMABLE_TLDS:
        return ""
    depth = _public_suffix_depth(labels)
    if not depth or len(labels) <= depth:
        return ""
    # A platform brand on a country domain (blogspot.com.au) is itself a shared root.
    if labels[-depth - 1] in SHARED_HOST_BRANDS:
        depth += 1
        if len(labels) <= depth:
            return ""
    return ".".join(labels[-depth - 1:])


def covers(evidence, host: str) -> bool:
    """True when an ownership record's domain is ``host`` or a registrable parent of it."""
    evidence = public_host(evidence)
    return bool(evidence and registrable_domain(evidence) and (host == evidence or host.endswith("." + evidence)))


def free_mail(domain: str) -> bool:
    """True when ``domain`` (from :func:`public_host`) belongs to a mail provider anyone can open a box at."""
    if _under(domain, FREE_MAIL_DOMAINS):
        return True
    registrable = registrable_domain(domain)
    return bool(registrable) and registrable.split(".", 1)[0] in FREE_MAIL_BRANDS


def _stored_host(value) -> str:
    """The public host of a stored domain, also when it kept a port, a trailing dot or other debris."""
    host = public_host(value)
    if host:
        return host
    match = STORED_HOST.match(str(value or "").strip().lower())
    return public_host(match.group(1)) if match else ""


def code_received_at(owner, email: str) -> bool:
    """The owner received a consumed email code at ``email``, their current address.

    A challenge records the address typed when the code was requested, but the
    outbox mails the code to whatever address the account holds at delivery, and
    email_verified_at is stamped once and survives an address change. So a code
    counts only when the account has not been saved since it was requested:
    every profile or admin change of address saves the account, which stamps
    ``updated_at``, so the address was the same at request, delivery and now. A
    sign-up code also counts: it was requested before the account existed and
    mailed to the typed address itself.
    """
    codes = CommunityChatEmailCodeChallenge.objects.filter(user=owner, email_digest=email_digest(email),
                                                           consumed_at__isnull=False)
    if owner.updated_at is not None and codes.filter(created_at__gte=owner.updated_at).exists():
        return True
    return owner.date_joined is not None and codes.filter(created_at__lt=owner.date_joined).exists()


def _shared_mail_domain(owner, organization, spellings) -> bool:
    """Verified founders of other organisations that have websites of their own hold addresses on this domain.

    That marks a mail provider, not one company. A founder whose other company
    has no website (a placeholder ``startup-<pk>.invalid`` organisation, as a
    co-founder's usually is) says nothing about the domain.
    """
    for spelling in spellings:
        domains = list(VibeRaisingCompany.objects.filter(
            profile__user__email__iendswith="@" + spelling, profile__user__email_verified_at__isnull=False,
            organization__isnull=False).exclude(organization=organization).exclude(profile__user=owner)
            .values_list("organization__domain", flat=True)[:MEMBERS_READ])
        # So many members on one domain is a provider whatever their organisations are.
        if len(domains) >= MEMBERS_READ or any(_stored_host(domain) for domain in domains):
            return True
    return False


def mailbox_proven(owner, organization, host: str) -> bool:
    """The owner received a code at their current address, on ``host`` or a parent, at a domain one organisation uses."""
    email = str(owner.email or "")
    if owner.email_verified_at is None or email.count("@") != 1:
        return False
    stored_domain = email.rsplit("@", 1)[1]
    domain = public_host(stored_domain)
    if not domain or free_mail(domain) or not covers(domain, host):
        return False
    return code_received_at(owner, email) and not _shared_mail_domain(owner, organization, sorted({stored_domain, domain}))
