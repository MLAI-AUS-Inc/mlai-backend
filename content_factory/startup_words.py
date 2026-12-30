"""A startup's own description, put into words that fit into a sentence.

Founders describe their startup as they like: "Runs guided kayak tours of the
harbour. Tours leave at nine", "Helping tradies get paid faster", "Acme | The
easiest way to book a physio". A title such as "A beginner's guide to …" needs
the thing itself ("guided kayak tours of the harbour"), and "How to …" needs
what somebody does ("book a physio"). "Helps tradies get paid" is about what
tradies do, so its title is "How tradies can get paid".

:func:`phrase` finds one of the first two, :func:`helped` finds who does what in
the second, :func:`searches` finds what people type who look for either,
:func:`audience` finds whom the startup is for, :func:`readers` finds that
in a list of them with notes, and :func:`who` makes a name of it. They read only the words that are there. When a
description fits neither, they say so, and the caller falls back to words that
are always right: a title that is wrong English costs a founder's trust, a
plain one doesn't.
"""
from __future__ import annotations

import re

# Longer than this, a description is cut where a new thought begins.
PHRASE_MAX = 70
AUDIENCE_MIN = 3
NEED, WANT = "People who need ", "People who want to "

# What a business does with the thing it offers: that thing is what readers look for.
_OFFERS = frozenset(
    "bakes brews builds buys crafts creates curates delivers designs develops hosts imports installs makes manufactures "
    "offers operates organises organizes prints produces provides publishes rents roasts runs sells stocks "
    "supplies".split())
# What a business does for somebody. Words that are also common plural nouns ("books",
# "plans", "tools") are left out, so those read as a thing.
_DOES = frozenset(
    "allows assists automates boosts brings captures cleans collects combines compares connects converts detects digitises digitizes "
    "empowers enables equips finds fixes generates gets gives grows handles helps hires improves increases keeps lets "
    "maintains manages monitors predicts prevents protects puts recommends recruits reduces removes replaces saves sends shares "
    "simplifies solves streamlines summarises summarizes supports takes teaches transforms translates turns unlocks "
    "verifies writes".split())
# "Helps tradies get paid": what the helped do, after a word for several people.
_THEY_DO = frozenset(
    "access answer attract avoid be become book buy choose close compare cut do earn fill focus get hit learn launch "
    "live look measure meet move order pay plan prepare quit raise reach report respond run sell spend start stay stop "
    "track train travel understand use win work".split())
# These too, where nothing but a verb can stand: after "you", and after the people themselves.
_THEY_DO_TOO = _THEY_DO | frozenset(
    "achieve add adopt apply ask assess balance cancel care change check claim communicate complete comply cook create "
    "deal decide discover eat enjoy enter exercise expand explore export feel finance find follow gain go grow have heal "
    "identify implement improve increase invest invoice join know lead list lose lower make market migrate motivate "
    "navigate negotiate onboard overcome perform pitch practise price prove publish read rebuild recover recycle register "
    "relax remember remind renew renovate rent repair retain return review schedule secure see set settle shop sign sleep "
    "speak spot stand store strengthen study succeed survive swim talk tell test thrive trade treat trust try update "
    "upgrade upload value visit".split())
# And these are never a thing, wherever they stand: "people with home care find support".
_SURELY_DO = frozenset(
    "achieve avoid become build buy choose create discover earn find get grow keep learn make manage raise reach recover "
    "save sell stay understand win".split())
# Who gets others to do something: "helps tradies get paid", "teaches adults to swim".
_ENABLES = frozenset("allow assist empower enable help let support teach".split())
# Those don't read an article about it, the people who look after them do.
_LOOKED_AFTER = frozenset("animals babies cats children dogs horses infants kids newborns pets puppies teenagers teens toddlers".split())
_THEM = frozenset("he i it she that they we which who you".split())
# Nobody starts a description with one of these unless it says what to do: "Find work nearby".
_ORDERS = frozenset(
    "attract automate avoid become bring build buy choose collect connect convert create discover find generate get grow "
    "hire improve keep learn make manage organise organize prevent protect reduce remove replace save sell send simplify "
    "solve streamline take transform translate turn understand unlock write".split())
# These say something about the business: "Caters for weddings", "Works with schools".
_TELLS = frozenset(
    "acts aims believes brings cares caters comes connects creates exists focuses goes integrates invests lives looks makes "
    "operates partners plugs provides sells serves sits stands strives thinks wants works".split())
_SEVERAL = frozenset("people men women children staff everyone anyone folk".split())
_SUCH = frozenset(
    "busy early first growing independent large local medium new older regional remote rural small young".split())
_LINKS = frozenset(
    "about across after against along among and around as at before behind beyond but by during for from in inside into "
    "like near of on onto or outside over per since than through to toward towards under until using via when while with "
    "within without".split())
_WHOSE = frozenset("a an any anything every everything her his its more my our the their this your".split())
# One of these alone needs an article: "a marketplace for tools", but "software for cafes".
_ONE = frozenset(
    "academy accelerator accountant agency agent app architect assistant bakery bar bot brand brewery builder business "
    "butcher cafe calculator card caterer centre charity clinic club collective community companion company conference "
    "consultancy consultant cooperative course database deli dentist designer developer device directory electrician event "
    "exchange farm festival firm florist foundation fund gallery game generator grocer gym helper hotel hub incubator "
    "installer institute kit lab label library magazine maker manufacturer market marketplace network newsletter pharmacy "
    "photographer planner platform plugin plumber podcast practice product program programme provider pub restaurant "
    "retailer roaster salon scheduler school service shop site solution space startup store studio supplier system team "
    "therapist tool toolkit trainer tracker tutor venue website winery workspace".split())
_LONG_NAMED = "AEFHILMNORSX"                          # "an SEO tool": how the first letter is said.
# "Hospitality, retail and healthcare sectors": the last word belongs to every point of such a list.
_SHARED = _ONE | frozenset(
    "businesses classes companies courses equipment industries lessons organisations organizations owners products "
    "professionals sectors services software teams workers".split())
_BROAD = frozenset(
    "advice care coaching consulting content data events experiences goods hardware help information marketing "
    "materials meals resources retail sales solutions support supplies things training treatment".split())
# First words that keep their capital: "A beginner's guide to Sydney kayak tours", "… to Uber for dogs".
_NAMES = frozenset(
    "aboriginal adelaide africa african airbnb amazon america american asian astro australia australian ballarat bendigo "
    "brisbane british cairns canberra canva chinese darwin english europe european facebook french gatsby geelong german "
    "google greek hobart hugo indian indigenous instagram irish italian japanese jekyll korean linkedin melbourne mexican "
    "netflix newcastle nuxt perth queensland scottish shopify singapore slack spanish spotify squarespace swedish sydney "
    "tasmania tasmanian thai tiktok tinder uber victorian vietnamese webflow wix wollongong wordpress xero youtube".split())
_NAMES_OF_TWO = re.compile(
    r"(?:alice springs|blue mountains|byron bay|central coast|gold coast|google ads|great (?:barrier|ocean)|hong kong|hunter valley|"
    r"margaret river|mornington peninsula|new (?:south|york|zealand)|northern (?:beaches|territory)|port (?:douglas|macquarie)|"
    r"south (?:african?|america|australian?|korean?)|sri lankan?|sunshine coast|united (?:kingdom|states)|western australian?|"
    r"yarra valley)\b", re.IGNORECASE)
_EASIER = frozenset(
    "accessible affordable better cheap cheaper easier easy effortless fast faster fun painless possible quick quicker "
    "safe safer simple simpler".split())
# Plural words that stand before another noun: "analytics software", "sports coaching".
_PLURAL_FIRST = frozenset(
    "accounts antiques arts beauty business communications contacts events fitness games graphics human kids logistics "
    "mens news operations parts payments sales savings series services sports systems telecommunications textiles "
    "wellness womens".split())
# A description that starts like this is a sentence of its own.
_SPEAKS = frozenset(
    "are because can click coming could did do does hello hi how if imagine is it let's looking need need: please "
    "she he there these they was we welcome what when where who why will would you".split())
_SENTENCE = frozenset("are can has have is was were will".split())
_SHORT = frozenset("approx co corp dr e.g etc i.e inc ltd mr mrs ms no prof pty st vs".split())
_NOT_PEOPLE = re.compile(
    r"^(?:\d|(?:a|an|one|two|three|four|five|six|ten|over|up)\s+(?:\d|day|week|month|year|hour|minute|few|to\b)|"
    r"(?:free|hire|rent|sale|good|life|less|more|example|instance|now|today|you|your|us|"
    r"the\s+(?:day|week|first|best|future|internet|web|world|planet|environment))\b)", re.IGNORECASE)
_CLAUSES = "that which who so while where because when".split()
_JOINT = re.compile(rf"(?:[,;]|\s+(?:{'|'.join(_CLAUSES)}|with|without|by|using|across|and|plus|including))\s+", re.IGNORECASE)
_ANOTHER_THOUGHT = re.compile(r"(?:[,;]\s+(?:and|but|or)?|\s+(?:and|but))\s*(?=(?:[\w'’-]+\s+){1,3}(?:is|are|was|were|can|will|has|have)\b)", re.IGNORECASE)
_WAY_TO = re.compile(r"^(?:the|a|an)\s+(?:[\w#'-]+\s+){0,2}way\s+(?:for\s+(?P<who>.+?)\s+)?to\s+(?P<rest>.+)$", re.IGNORECASE)
_BEFORE_WE = re.compile(r"^[^,]{2,60},\s+(?=(?:we|i)\s)", re.IGNORECASE)      # "Based in Melbourne, we help tradies get paid"
_LOOKS_AFTER = re.compile(r"^(?:(?:we|i)\s+)?(?:(?P<look>look(?:s|ing)?\s+after)|car(?:e|es|ing)\s+for)\s+(?P<rest>.+)$", re.IGNORECASE)
# "Australia's leading provider of commercial cleaning": readers look for the cleaning.
_PROVIDER_OF = re.compile(
    r"^(?:(?:[\w'’-]+,?\s+){0,4}(?:distributor|installer|maker|manufacturer|provider|retailer|seller|supplier)|makers|suppliers)"
    r"\s+of\s+(?P<rest>.+)$", re.IGNORECASE)
# "Melbourne-based, principal-led corporate tax": what a business says about itself before it names the thing.
_PRAISE = (r"(?:(?:multi-)?award-winning|trusted|(?:australian|aussie|director|family|independently|locally|owner|principal|"
           r"privately|proudly|veteran)[- ](?:founded|led|managed|operated|owned|run)"
           rf"(?:\s+(?:and|&)\s+(?:managed|operated|run))?|(?:{'|'.join(sorted(_NAMES))})-based)")
_PRAISES = re.compile(rf"^(?:(?P<article>an?|the)\s+)?{_PRAISE}(?:(?:,|,?\s+(?:and|&))?\s+{_PRAISE})*,?\s+(?P<rest>.+)$", re.IGNORECASE)
_WITH_WHAT = re.compile(
    rf"^(?:{'|'.join(sorted(_ENABLES))})\s+(?:\S+\s+){{1,4}}?with\s+(?P<what>(?:\S+\s+){{0,2}}\S+)$", re.IGNORECASE)      # "help teams with tax returns"
_FOR_THEM = re.compile(rf"^(?:{'|'.join(sorted(_ENABLES))}|look after)\s+", re.IGNORECASE)
_MADE = frozenset("backed based born built created designed developed founded inspired led loved made owned powered trusted used".split())
_AND = re.compile(r"(,?\s+(?:and|or|&)\s+|[,;]\s+)", re.IGNORECASE)
# The words of the form that overviews of startups are written on, and a name in a list there: "- **Locum doctors:** …".
_FORM = re.compile(r"^.{0,40}?\buse this company as the \W?home base\W? in articles for readers such as\s*:?\s*", re.IGNORECASE)
_LISTED = re.compile(r"(?:^|\s)(?:[-*•·–]|\d+[.)])\s+\*\*([^*]+)\*\*")


# The marks of a layout, and where a point of a list begins. A list is often saved as one long line.
_MARKS = re.compile(r"\*\*|__|`|^\s*#{1,6}\s+", re.MULTILINE)
_POINT = r"(?:^|(?<=\s))({})\s+(?=\S)"
_BULLET, _NUMBER = r"[-*•·–]", r"\d{1,2}[.)]"
_ANNOUNCES = re.compile(
    r"\b(?:such as|like|including|includes?|are|for|readers|customers|clients|users|audiences?|people|personas?|segments?|"
    r"groups?|markets?)\s*(?::\s*|\n\s*)$", re.IGNORECASE)
_NAME_ENDS = re.compile(r"[:.;(]|\s[–—-]\s|,?\s(?:who|that|which|where|because)\s", re.IGNORECASE)
_NAMES_MAX, _NAME_WORDS_MAX, _SEARCH_WORDS_MAX = 4, 8, 6
# "Writing for …" has room for this much.
WHO_MAX = 60
# From here on a sentence about people no longer says who they are, and none of the others ends a name.
_SAYS_MORE = frozenset("who whom whose that which where when while because if so but looking wanting trying needing seeking wishing hoping".split())
_LEADS_ON = frozenset("a an the to of in at on by for from with without and or their our your its".split())
_ANYBODY = frozenset("anybody anyone everybody everyone individuals people somebody someone those".split())


def _base(word) -> str:
    """'helps' -> 'help', 'supplies' -> 'supply', 'teaches' -> 'teach'."""
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes", "zzes")):
        return word[:-2]
    return word[:-1]


def _doing(base) -> set[str]:
    forms = {base + "ing"}
    if base.endswith("e") and not base.endswith("ee"):
        forms.add(base[:-1] + "ing")
    if len(base) >= 3 and base[-1] in "tpgnm" and base[-2] in "aeiou" and base[-3] not in "aeiou":
        forms.add(base + base[-1] + "ing")
    return forms


_OFFER, _DO = frozenset(map(_base, _OFFERS)), frozenset(map(_base, _DOES))
_LED_BY = {**{word: _base(word) for word in _OFFERS | _DOES},
           **{form: base for base in _OFFER | _DO for form in _doing(base)}}


def _bare(word) -> str:
    return word.lower().strip(".,;:!?()\"'“”‘’")


def lower_first(text) -> str:
    """The first letter small, unless the word is an acronym such as 'AI' or somebody's name."""
    first = text.split(" ", 1)[0]
    name = _bare(first).split("-")[0] in _NAMES or first.endswith(("'s", "’s")) or _NAMES_OF_TWO.match(text)
    ordinary = text[:1].isupper() and (text[1:2].islower() or first == "A") and not name
    return text[:1].lower() + text[1:] if ordinary else text


def sentences(text) -> list[str]:
    """The sentences of a description, without their full stops."""
    text, found, start = " ".join(str(text or "").split()), [], 0
    for end in re.finditer(r"[.!?]+\s+(?=[\"'“‘(]?[A-Z0-9])", text):
        before = text[start:end.start()].rsplit(" ", 1)[-1].lower().strip("(\"'")
        if before not in _SHORT and len(before) > 1:
            found.append(text[start:end.start()])
            start = end.end()
    return [each for each in (part.strip(" .!?;:,") for part in [*found, text[start:]]) if each]


def _without_name(text, name) -> str:
    """'Acme | Payroll for cafes' and 'Acme is payroll for cafes' -> 'Payroll for cafes'."""
    parts = [part.strip() for part in re.split(r"\s+[|•·–—-]+\s+|:\s+", text) if part.strip()]
    others = [part for part in parts if _after_name(part, name) != ""]
    text = next((part for part in others if " " in part), (others or [""])[0])
    after = _after_name(text, name)
    return text if after is None else re.sub(r"^(?:is|are)\s+", "", after, flags=re.IGNORECASE)


def _after_name(text, name):
    """What follows the startup's name at the start of a text, or None: "Stat Doctors is …" begins with StatDoctor too."""
    letters = [letter for letter in str(name or "") if letter.isalnum()]
    if not letters:
        return None
    several = "s?" if len(letters) >= 8 else ""
    begins = re.match(r"[\W_]*".join(map(re.escape, letters)) + several + r"(?![^\W_])", text, re.IGNORECASE)
    return text[begins.end():].strip(" :,|–—-") if begins else None


def _short(text):
    """The first thought of a text, or None when that is still too long for a title."""
    another = _ANOTHER_THOUGHT.search(text)
    text = text[:another.start()] if another else text
    for joint in _JOINT.finditer(text) if len(text) > PHRASE_MAX else ():
        if re.search(r"[^\s,;]\s", text[:joint.start()]):   # Not inside "simple, friendly, affordable bookkeeping".
            text = _listed(text, joint.start()) or text[:joint.start()]
            break
    return text if len(text) <= PHRASE_MAX else None


def _listed(text, end) -> str:
    """The text with the list that goes on at ``end``, as much of it as fits. Empty when there is none.

    "GP care for Back, Neck and Joint Pain, sports injuries and …": the first point alone is half a thought.
    """
    points, parts = [text[:end]], _AND.split(text[end:])
    if parts[0]:
        return ""                                      # "… that reminds patients of their appointments and fills empty slots"
    for joint, part in zip(parts[1::2], parts[2::2]):
        words, last = part.split(), joint.strip(" ,;")
        plain = [_bare(word) for word in words]
        size = next((index for index, word in enumerate(plain) if word in _LINKS or word in _CLAUSES), len(words))
        whole = size == len(words)
        size -= size > 1 and not whole and plain[size - 1].endswith("ed")      # "iced tea brewed in Fremantle"
        if not 0 < size < 4 or not whole and not last or plain[0] in _WHOSE | _MADE or plain[0].endswith("ing") and size > 1 \
                and not points[0].endswith("ing"):
            return ""                                  # "…, made in Melbourne, for physios and …", "…, helping them grow"
        points.append(" ".join(words[:size]))
        if last:
            break
    else:
        return ""
    shared = len(points[-1].split()) > 1 and _bare(points[-1].split()[-1]) in _SHARED
    while len(points) > 1:
        text = f"{', '.join(points[:-1])} {last} {points[-1]}"
        if len(text) <= PHRASE_MAX:
            return text
        if shared:
            break
        points.pop()
    links = [each.start() for each in re.finditer(rf"\s(?:{'|'.join(_LINKS)})\s", points[0])]
    return points[0][:links[-1]] if shared and links else ""   # "rostering for the hospitality, retail and healthcare sectors"


def _an(word) -> str:
    """'an' or 'a', as the word is said."""
    if word[:2].isupper():
        return "an" if word[0] in _LONG_NAMED else "a"
    return "an" if word[:1].lower() in tuple("aeiou") and not re.match(r"(?:uni|use|usa|eu|one)", word, re.IGNORECASE) else "a"


def _with_article(text) -> str:
    """'share trading app' -> 'a share trading app', and 'booking software' as it is."""
    first, points = text.split()[0], [[]]
    for word in text.split():
        if _bare(word) in _CLAUSES or _bare(word) in _LINKS - {"and"}:
            break
        if _bare(word) != "and":
            points[-1].append(_bare(word))
        if word[-1:] in ",;" or _bare(word) == "and":
            points.append([])
    points = [point for point in points if point]
    one = points and (points[0][-1] in _ONE or len(points) > 1 and len(points[-1]) > 1 and points[-1][-1] in _ONE
                      and points[-1][0] not in _WHOSE)  # "a tax, accounting and advisory firm"
    if not one or _bare(first) in _WHOSE or first[:1].isdigit() or first.endswith(("'s", "’s", "s'", "s’")):
        return text
    return f"{_an(first)} {text}"


def _without_praise(text) -> str:
    """'Melbourne-based, principal-led corporate tax' -> 'corporate tax', and 'An award-winning gym' -> 'a gym'."""
    praises = _PRAISES.match(text)
    if not praises or _bare(praises["rest"].split()[0]) in _LINKS:
        return text
    article, rest = praises["article"], praises["rest"]
    if not article:
        return rest
    return f"{article if article.lower() == 'the' else _an(rest)} {rest}"


def _thing(words):
    """A thing readers look for, or None when these words are not one."""
    if not words or _bare(words[0]) in _LINKS or _bare(words[0]) in _SPEAKS:
        return None
    if len(words) == 1 and re.search(r"[./@\d]", words[0]):
        return None                                    # An address, not a description.
    if len(words) > 2 and _bare(words[0]) in _MADE and _bare(words[1]) in _LINKS and _bare(words[2]) not in ("measure", "order"):
        return None                                    # "Trusted by 500 clinics", but not "made to measure suits".
    text = _short(lower_first(_without_praise(" ".join(words))))
    return ("noun", _with_article(text)) if text else None


def _act(base, words):
    text = _short(" ".join([base, *words]))
    return ("action", text) if words and text else None


def _offered(base, words):
    """What a business offers: 'sells coffee to cafes' -> 'coffee for cafes'."""
    plain = [_bare(word) for word in words]
    if base == "make" and any(word in _EASIER or word.endswith("er") for word in plain[1:]):
        return _act(base, words)                       # "Makes invoicing easy for tradies"
    if base in ("provide", "supply") and "with" in plain:
        return None                                    # Whom with what, or what with what: the words don't tell.
    for index in range(1, min(4, len(words))):
        if plain[index] in ("a", "an", "the") and plain[index - 1] not in _LINKS and words[index - 1][-1:] != ",":
            return _thing(words[index:])               # "Offers cafes a better way to order"
    if "to" in plain[1:-1]:
        index = plain.index("to", 1)
        if plain[index + 1] not in _THEY_DO | _DO | _OFFER and base in ("sell", "supply", "deliver", "rent"):
            words = [*words[:index], *(("delivered", "to") if base == "deliver" else ("for",)), *words[index + 1:]]
    return _thing(words)


def _led(word, words):
    """What a verb and the words after it say."""
    base = _LED_BY.get(word, word)
    if base in ("help", "let", "enable", "allow", "get") and words and _bare(words[0]) == "you":
        rest = words[2:] if _bare(words[1] if len(words) > 1 else "") == "to" else words[1:]
        if rest and _bare(rest[0]) in _THEY_DO_TOO | _DO | _OFFER:
            return _act(_bare(rest[0]), rest[1:])      # "Lets you book a physio"
        return None
    if base == "allow" and not helped(" ".join([base, *words])):
        return None
    return _offered(base, words) if base in _OFFER else _act(base, words)


def helped(text):
    """Who does what in "help tradies get paid": ``("tradies", "get paid")``. None when the words don't tell for sure."""
    base, *words = str(text or "").split() or [""]
    plain, verbs = [_bare(word) for word in words], _THEY_DO_TOO | _DO | _OFFER
    if base not in _ENABLES or not words or plain[0] in {*_THEM, "them", "your"}:
        return None
    for index, word in enumerate(plain[1:], start=1):
        last = index - 2 if index > 1 and plain[index - 1].endswith("ly") else index - 1     # "founders quickly launch"
        who, after = plain[last], (plain[index + 1:] or [""])[0]
        if who in ("because", "by", "so", "when", "while", "whose", "without"):
            return None                                # Another thought begins.
        if words[last][-1:] in tuple(",;'’") or who in _LINKS | _WHOSE | _THEM:
            continue
        several = who not in _PLURAL_FIRST and (who in _SEVERAL or who.endswith("s") and not who.endswith(("ss", "us", "is", "'s", "’s")))
        to = several and word == "to" and after not in _LINKS | _WHOSE | {""} and (
            after in verbs or base not in ("assist", "help", "support") and words[index + 1].islower())
        if to or base != "teach" and word in (verbs if several else _SURELY_DO):
            does = [*(("learn", "to") if base == "teach" else ()), *words[index + 1 if to else last + 1:]]
            return None if who in _LOOKED_AFTER else (" ".join(words[:last + 1]), " ".join(does))
    return None


def phrase(text, name=""):
    """What a description says: ``("action", "book a physio")``, ``("noun", "kayak tours")`` or None."""
    first = _BEFORE_WE.sub("", _without_name(next(iter(sentences(text)), ""), name))
    way, looks_after, provider = _WAY_TO.match(first), _LOOKS_AFTER.match(first), _PROVIDER_OF.match(first)
    if way:                                            # "The better way for doctors to find shifts"
        words, who = way["rest"].split(), (way["who"] or "you").split()
        return _act(words[0], words[1:]) if _bare(who[0]) == "you" else _act("help", [*who, *words])
    if looks_after:
        return _act("look after" if looks_after["look"] else "care for", looks_after["rest"].split())
    if provider:
        return _thing(provider["rest"].split())
    words = first.split()
    if not words:
        return None
    lead, rest = _bare(words[0]), words[1:]
    if lead in ("we're", "i'm", "we’re", "i’m"):
        words = ["we", "are", *rest]
    if lead in ("we", "i", "we're", "i'm", "we’re", "i’m"):
        lead, rest = _bare(words[1]) if len(words) > 1 else "", words[2:]
        if lead in ("are", "am"):
            return _thing(rest) if rest and _bare(rest[0]) in ("a", "an", "the") else None      # "We're a community for founders"
        return _led(lead, rest) if lead in _OFFER | _DO else None
    while len(rest) > 1 and lead in _LED_BY:           # "Designs, builds and installs kitchens"
        ahead = 1 if _bare(rest[0]) in ("and", "&", "") else 0 if words[0][-1:] == "," else None
        if ahead is None or not _bare(rest[ahead]).endswith(("s", "ing")) or len(rest) < ahead + 2:
            break
        words = rest[ahead:]
        lead, rest = _bare(words[0]), words[1:]
        if lead not in _LED_BY:
            return _act(_base(lead), rest) if lead.endswith("s") else None
    after = _bare(rest[0]) if rest else ""
    if lead in _LED_BY and after not in _LINKS:
        return _led(lead, rest)
    if lead in ("specialises", "specializes", "specialising", "specializing", "deals", "dealing") and after == "in":
        return _thing(rest[1:])
    if lead in _TELLS and after in _LINKS:
        return None
    if rest and (lead in _ORDERS or lead in _OFFER | _DO | _THEY_DO_TOO and after in _WHOSE):
        return _act(lead, rest)                        # "Book a physio in 30 seconds"
    for index, word in enumerate(map(_bare, words[1:]), start=1):
        if word in _CLAUSES:
            break
        if _bare(words[index - 1]) in _LINKS or words[index - 1][-1:] in ",&":
            continue
        if word in _OFFERS | _DOES and index + 1 < len(words) and _bare(words[index + 1]) not in _LINKS:
            return _led(word, words[index + 1:])       # "This app helps tradies get paid"
        if word in ("is", "are") and index <= 4 and index + 1 < len(words) and _bare(words[index + 1]) in ("a", "an", "the"):
            return _thing(words[index + 1:])           # "Banksia Studio is a garden design studio"
        if word in _SENTENCE:
            return None
        if _bare(words[index - 1]).endswith("s") and index + 1 < len(words):
            if word in _DO | _OFFER and _bare(words[index + 1]) not in _LINKS:
                return _led(word, words[index + 1:])   # "Our physios help runners recover"
            if word in ("leave", "start", "include", "go", "come", "take", "need", "want"):
                return None                            # "Kayak tours leave at nine"
    if lead in ("our", "my", "this", "these"):
        return None
    if lead.endswith("s") and not lead.endswith(("ss", "us", "is", "ics", "'s", "’s")) and lead not in _PLURAL_FIRST \
            and words[0][-1:] != "," and after and after not in _LINKS and after not in _CLAUSES:
        return None                                    # Perhaps a verb we don't know: "Grooms dogs at your home".
    return _thing(words)


def searches(text, name="") -> list[str]:
    """What people type who look for this: ``["corporate tax", "accounting", "advisory"]``, ``["get paid faster"]``.

    A research begins with these words, so they are the thing itself or what the readers do. What it is good for, whom
    it is for and what the startup says about itself bring back other people's topics ("small Australian").
    """
    kind, says = phrase(text, name) or ("", "")
    if kind == "action":
        does, with_what = helped(says), _WITH_WHAT.match(says)
        says = does[1] if does else with_what["what"] if with_what else _FOR_THEM.sub("", says)
    words, points = says.split(), [[]]
    for index, word in enumerate(words):
        plain, after = _bare(word), _bare(words[index + 1]) if index + 1 < len(words) else ""
        joins = kind == "noun" and plain in ("and", "or", "&", "")
        goes_on = joins or kind == "action" and (points[-1] == ["care"] or plain == "to" and after in _THEY_DO_TOO | _DO)
        if plain in _CLAUSES or plain in _LINKS | {"how", "if", "what", "whether"} and not goes_on:
            break
        if plain and not joins and plain not in _WHOSE:
            points[-1].append(plain)
        if joins or word[-1:] in ",;":
            if kind == "action":
                break
            points.append([])
    points = [point for point in points if point]
    if len(points) > 1 and len(points[0]) == 1 < len(points[-1]):
        points = [point for point in points if len(point) > 1]                 # "simple, friendly and affordable bookkeeping"
    found = [" ".join(point) for point in points if len(point) > 1 or kind == "noun" and not _broad(point[0])]
    if kind == "noun":
        found += [" ".join(point[-2:]) for point in points if len(point) > 2]  # "comprehensive GP care": the thing is at the end
        whole = re.sub(r"^(?:an?|the)\s+", "", says, flags=re.IGNORECASE).lower()
        if len(points) == 1 and "," not in whole and not set(whole.split()) & set(_CLAUSES):
            found.append(whole)                                                # "accounting for tradies"
    return [each for each in dict.fromkeys(found) if len(each.split()) <= _SEARCH_WORDS_MAX]


def _broad(word) -> bool:
    """A word that everybody uses for something else: "tools", "software", "support"."""
    return word in _SHARED | _MADE | _BROAD or _base(word) in _ONE


def _served(text) -> str:
    """'Helps tradies get paid faster' -> 'tradies', and 'Sells surfboards to beginners' -> 'beginners'."""
    words = text.split()
    plain = [_bare(word) for word in words]
    lead = next((index for index, word in enumerate(plain) if word in _LED_BY or index == 1 and plain[0] in ("we", "i")), None)
    if lead is None:
        return ""
    base, plain, words = _LED_BY.get(plain[lead], plain[lead]), plain[lead + 1:], words[lead + 1:]
    several = [index > 0 and (plain[index - 1].endswith("s") or plain[index - 1] in _SEVERAL) for index in range(len(plain))]
    if base in ("sell", "supply", "deliver", "rent", "teach", "offer", "provide") and "to" in plain[1:-1]:
        index = plain.index("to", 1)
        buyers = [word.endswith("s") or word in _SEVERAL for word in plain[index + 1:index + 3]]
        if buyers[0] or plain[index + 1] in _SUCH and any(buyers):
            served = words[index + 1:]                 # "Teaches guitar to adults"
        else:
            served = words[:index] if several[index] and base == "teach" else []   # "Teaches adults to swim"
    elif base in _ENABLES or base == "connect":
        stops = _THEY_DO | _DO | _OFFER | {"to", "with", "through", "by", "during", "after", "before", "without", "and"}
        end = next((index for index in range(len(plain)) if several[index] and plain[index] in stops), None)
        whole = {"empower": 6, "support": 6, "help": 2}.get(base, 0)
        who = helped(" ".join([base, *words]))
        served = who[0].split() if who else words[:end] if end is not None or len(words) <= whole else []
    else:
        served = []
    return "" if not served or _bare(served[0]) in ("you", "your", "it", "them") else " ".join(served).strip(" .,;:")


def _of_them(text) -> str:
    """'manage your cafe while you sleep' -> 'manage their cafe while they sleep'."""
    text = re.sub(r"\byour\b", "their", text)
    text = re.sub(r"\b(for|to|with|by|of|from|about|around|near) you\b|\byou$", lambda each: f"{each.group(1) or ''} them".strip(), text)
    return re.sub(r"\byou\b", "they", text)


def people(text) -> str:
    """Whom a startup is for, as its profile says it, in plain words.

    Profiles are often filled in from an overview that is Markdown on a form. A founder then read "Use this company
    as the "home base" in articles for readers such as: - **Locum doctors:**" as the name of their customer. The
    names in such a list are the people. What a founder wrote stays as it is.
    """
    words = " ".join(str(text or "").split())
    plain = _FORM.sub("", words)
    if plain == words and "**" not in words:
        return str(text or "").strip()
    names = [name.strip(" .,;:") for name in _LISTED.findall(plain)]
    if not names or not _LISTED.match(plain):
        plain = re.sub(r"^(?:[-*•·–]|\d+[.)])\s+", "", plain.replace("**", "")).strip(" :")
        return "" if plain.startswith("[") else plain
    names = list(dict.fromkeys([names[0], *map(lower_first, names[1:])]))
    return "" if names[0].startswith("[") else _together(names)


def _together(names) -> str:
    """'Doctors' and 'hospitals and clinics' -> 'Doctors, hospitals and clinics'."""
    *others, last = names
    return ", ".join(names) if not others or " and " in last else f"{', '.join(others)} and {last}"


def audience(text, name="") -> str:
    """Whom a startup is for, as its description says it, or what such people need. Empty without a description."""
    found = [_BEFORE_WE.sub("", _without_name(each, name)) for each in sentences(text)]
    if not found:
        return ""
    for each in found:
        tail = f" {each}".rpartition(" for ")[2].strip(" .,;:!?") if " for " in f" {each}" else ""
        if len(tail) >= AUDIENCE_MIN and not _NOT_PEOPLE.match(tail):
            return tail
    served = _served(found[0])
    if len(served) >= AUDIENCE_MIN:
        return served
    says = phrase(text, name)
    if says and says[1].startswith(("assist ", "help ", "support ", "enable ", "empower ", "let ")):
        says = None                                    # That is what the startup does, not what its readers want.
    if says:
        return (NEED if says[0] == "noun" else WANT) + _of_them(says[1])
    return f"{NEED}what {' '.join(str(name or '').split()) or 'this startup'} offers"


def readers(text) -> str:
    """Whom a founder writes for. A list of them with notes becomes their names, as words for a sentence.

    "Write for readers such as: - **Locum doctors:** they look for shifts … - **Clinics:** …" gives "Locum doctors and
    clinics". Any other text stays as the founder wrote it, without the marks of its layout.
    """
    text, points = _MARKS.sub("", str(text or "")), []
    first = re.search(_POINT.format(f"{_BULLET}|{_NUMBER}"), text)
    if first and (not text[:first.start()].strip() or _ANNOUNCES.search(text[:first.start()])):
        each = _NUMBER if first[1][0].isdigit() else re.escape(first[1])     # "* Founders - early ones * Investors"
        points = re.split(_POINT.format(f"?:{each}"), text[first.start():])
    names = [" ".join(_NAME_ENDS.split(point.strip(), maxsplit=1)[0].split()).strip(" ,\"'“”") for point in points]
    names = [name for name in names if name and len(name.split()) <= _NAME_WORDS_MAX][:_NAMES_MAX]
    if not names:
        return " ".join(text.split())
    return _together([names[0], *map(lower_first, names[1:])])


def who(text) -> str:
    """The people themselves, short enough for "Writing for …": "Owners of small businesses who want a website" gives
    "Owners of small businesses". What is said about them is left out, unless they are nobody without it."""
    words = readers(text).split()
    plain = [word.strip(",;:").casefold() for word in words]
    more = next((at for at, word in enumerate(plain) if at and word in _SAYS_MORE), len(words))
    nobody = more == 1 and plain[0] in _ANYBODY        # "People who want to get paid faster"
    if nobody or more == 1 and len(" ".join(words)) <= WHO_MAX:
        more = len(words)
    words, plain = words[:more], plain[:more]
    if len(" ".join(words)) > WHO_MAX:
        fits = max((at for at in range(1, len(words)) if len(" ".join(words[:at])) <= WHO_MAX), default=1)
        # A new part begins here, and never inside a list: "Adults in Singapore | with back, neck and …".
        parts = [at for at in range(2, fits + 1) if not nobody and plain[at] in _LEADS_ON | _LINKS and "," not in "".join(words[:at])]
        words = words[:max(parts, default=fits)]
        while len(words) > 1 and plain[len(words) - 1] in _LEADS_ON:
            words.pop()
        listed = "" if parts else " ".join(words).rpartition(",")[0]
        if ", " in listed:                             # "Plumbers, electricians, carpenters, …" ends with a whole one of them.
            words = " and ".join(listed.rsplit(", ", 1)).split()
    return " ".join(words)[:WHO_MAX].strip(" ,;:.")
