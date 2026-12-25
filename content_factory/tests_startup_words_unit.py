"""What a startup's description says, for the shapes founders really type. No database."""
from django.test import SimpleTestCase

from . import startup_words as words

KAYAKS = ("Runs guided kayak tours of the harbour. Tours leave at nine every morning from Pier 4, "
          "and beginners are welcome.")


class PhraseTests(SimpleTestCase):
    def test_what_a_business_offers_is_the_thing_readers_look_for(self):
        for text, thing in {
            KAYAKS: "guided kayak tours of the harbour",
            "We run guided kayak tours of the harbour, and beginners are welcome": "guided kayak tours of the harbour",
            "Harbour Kayaks Pty Ltd runs guided kayak tours in Sydney": "guided kayak tours in Sydney",
            "Sells surfboards to beginners": "surfboards for beginners",
            "Sells tools to manage payroll": "tools to manage payroll",
            "Delivers fresh meals to offices": "fresh meals delivered to offices",
            "Offers cafes a better way to order coffee": "a better way to order coffee",
            "Designs, builds and installs kitchens": "kitchens",
            "Specialises in heritage roofs": "heritage roofs",
            "Banksia Studio is a garden design studio in Ballarat": "a garden design studio in Ballarat",
            "Makes handmade candles for gifts": "handmade candles for gifts",
            "Acme is Australia's leading provider of commercial cleaning": "commercial cleaning",
            "A Brisbane-based supplier of safety gear for farms": "safety gear for farms",
            "Supplies equipment to care homes": "equipment for care homes",
            "We are a Melbourne-based accounting firm": "an accounting firm",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_what_somebody_does_reads_after_how_to(self):
        for text, does in {
            "Helps tradies get paid faster": "help tradies get paid faster",
            "Our app helps tradies get paid": "help tradies get paid",
            "Lets you book a physio online": "book a physio online",
            "Allows you to track your spending": "track your spending",
            "The easiest way to book a physio": "book a physio",
            "Book a physio in 30 seconds": "book a physio in 30 seconds",
            "Manage your cafe from your phone. Rosters and payroll in one app.": "manage your cafe from your phone",
            "Makes invoicing easy for tradies": "make invoicing easy for tradies",
            "Helps you upgrade your kitchen": "upgrade your kitchen",
            "A simple way for you to save on energy": "save on energy",
            "The better way for doctors to find shifts": "help doctors find shifts",
            "We look after Gatsby websites for cafes": "look after Gatsby websites for cafes",
            "Cares for older people at home": "care for older people at home",
            "Based in Melbourne, we help tradies get paid": "help tradies get paid",
            "Making homes warmer": "make homes warmer",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("action", does))

    def test_a_thing_stays_as_the_founder_wrote_it(self):
        for text, thing in {
            "Booking software for physiotherapy clinics": "booking software for physiotherapy clinics",
            "Book publishing for indie authors": "book publishing for indie authors",
            "Sports coaching for kids": "sports coaching for kids",
            "Kayaks for hire": "kayaks for hire",
            "AI rostering for aged care": "AI rostering for aged care",
            "Sydney kayak tours": "Sydney kayak tours",
            "Melbourne's first zero waste grocer": "Melbourne's first zero waste grocer",
            "Software that helps tradies get paid": "software that helps tradies get paid",
            "Payroll, benefits, and HR for small businesses": "payroll, benefits, and HR for small businesses",
            "Leading change in schools": "leading change in schools",
            "Made to measure suits": "made to measure suits",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_one_of_a_kind_gets_its_article(self):
        for text, thing in {
            "Share trading app": "a share trading app",
            "A marketplace for second hand tools": "a marketplace for second hand tools",
            "SEO tool for cafes": "an SEO tool for cafes",
            "Online marketplace for second hand tools": "an online marketplace for second hand tools",
            "University admissions service": "a university admissions service",
            "Coaching and training platform": "a coaching and training platform",
            "Guitar, piano and singing lessons": "guitar, piano and singing lessons",
            "Tools and a marketplace for makers": "tools and a marketplace for makers",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_the_startups_name_is_left_out(self):
        for text in ("Acme | Payroll for cafes", "Payroll for cafes | Acme", "Acme: Payroll for cafes",
                     "Acme - payroll for cafes", "Acme is payroll for cafes", "Acme offers payroll for cafes"):
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", "payroll for cafes"))
        # However it is written. "Stat Doctors" alone says nothing about what StatDoctor does.
        for text, says in {"Stat Doctors": None, "Stat-Doctor is a marketplace for locums": ("noun", "a marketplace for locums"),
                           "Stat doctors for hospitals": None, "Statistics for doctors": ("noun", "statistics for doctors")}.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "StatDoctor"), says)
        self.assertEqual(words.audience("Stat doctors for hospitals", "StatDoctor"), "hospitals")
        self.assertEqual(words.phrase("Gophers in the garden", "Go"), ("noun", "gophers in the garden"))

    def test_a_long_description_ends_where_a_new_thought_begins(self):
        for text, thing in {
            "Booking software for physiotherapy clinics that reminds patients of their appointments and fills empty slots":
                "booking software for physiotherapy clinics",
            "Online marketplace, built by founders, where neighbours lend each other tools and share the cost of repairs":
                "an online marketplace",
            "An AI assistant that reads your emails, drafts replies and books meetings so you never have to touch your inbox":
                "an AI assistant",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_a_list_that_is_too_long_keeps_as_many_points_as_fit(self):
        for text, thing in {
            "Comprehensive GP care for Back, Neck and Joint Pain, sports injuries and chronic conditions in the heart of Singapore":
                "comprehensive GP care for Back, Neck and Joint Pain",
            "Specialist treatment for eczema, acne, psoriasis, rosacea and hay fever in children and adults across Queensland":
                "specialist treatment for eczema, acne, psoriasis and rosacea",
            "Kombucha, soft drinks and iced tea brewed in Fremantle for cafes, bars and festivals that want something without alcohol":
                "kombucha, soft drinks and iced tea",
            "Simple, friendly, affordable bookkeeping for cafes, restaurants and small hotels in regional Victoria":
                "simple, friendly, affordable bookkeeping for cafes and restaurants",
            # "The hospitality" alone would be half a word: "sectors" belongs to each of them.
            "Payroll, HR and rostering for the hospitality, retail and healthcare sectors across Australia and New Zealand":
                "payroll, HR and rostering",
            # No list: what follows the comma says more about the software.
            "Booking software, made in Melbourne, for physios and chiropractors who want fewer missed appointments and less paperwork":
                "booking software",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_what_a_business_says_about_itself_is_left_out(self):
        for text, thing in {
            "Melbourne-based, principal-led corporate tax, accounting and advisory for owner-managed companies in Australia":
                "corporate tax, accounting and advisory",
            "Melbourne-based, principal-led corporate tax, accounting and advisory firm that works with owner-managed companies":
                "a corporate tax, accounting and advisory firm",
            "A Sydney-based, family-owned and operated electrician": "an electrician",
            "Award-winning physio for runners": "physio for runners",
            "Evidence-based physio for runners": "evidence-based physio for runners",
            "Pre-owned cars in Geelong": "pre-owned cars in Geelong",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_a_name_keeps_its_capital(self):
        for text in ("Nuxt websites for shops", "Australian-made furniture", "Gold Coast surf lessons"):
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", text))

    def test_words_that_fit_no_sentence_say_so(self):
        for text in ("", "Acme.", "Our platform for physios", "We're building the future of care", "Trains dogs and their owners",
                     "Customers can book a kayak online", "Kayak tours leave at nine every morning", "Caters for weddings",
                     "Welcome to Harbour Kayaks, the home of paddling", "www.acme.com.au", "It works for cafes",
                     "Trusted by 500 clinics", "We are passionate about coffee",
                     "Provides clinics with booking software"):
            with self.subTest(text=text):
                self.assertIsNone(words.phrase(text, "Acme"))


class HelpedTests(SimpleTestCase):
    def test_who_does_what(self):
        for text, who, does in (
            ("help tradies get paid faster", "tradies", "get paid faster"),
            ("help Australian students put their portfolio online", "Australian students", "put their portfolio online"),
            ("help startups upgrade their older websites", "startups", "upgrade their older websites"),
            ("help cafes, bars and restaurants manage bookings", "cafes, bars and restaurants", "manage bookings"),
            ("help founders quickly launch a website", "founders", "quickly launch a website"),
            ("help startups grow", "startups", "grow"),
            ("help women in tech find jobs", "women in tech", "find jobs"),
            ("help people who live alone stay safe", "people who live alone", "stay safe"),
            ("help people who want to learn a language find a tutor", "people who want to learn a language", "find a tutor"),
            ("empower founders to raise money", "founders", "raise money"),
            ("enable clinics to triage patients", "clinics", "triage patients"),
            ("teach adults to swim", "adults", "learn to swim"),
        ):
            with self.subTest(text=text):
                self.assertEqual(words.helped(text), (who, does))

    def test_it_says_so_when_the_words_do_not_tell(self):
        for text in ("", "help", "help tradies", "help plan weddings", "help your team stay organised", "help you find work", "book a physio",
                     "help students online", "help students ace exams while they work full time", "help teams with customer support",
                     "help carers with respite care plan breaks", "help companies with sales support close deals",
                     "support people to and from work", "teach kids coding", "teach guitar to adults",
                     # Parents read about these.
                     "help children learn to read", "help kids sleep through the night"):
            with self.subTest(text=text):
                self.assertIsNone(words.helped(text))


class SearchesTests(SimpleTestCase):
    def test_what_people_type_who_look_for_it(self):
        for text, found in {
            "Native garden design for Melbourne homes": ["native garden design", "garden design", "native garden design for melbourne homes"],
            "Melbourne-based, principal-led corporate tax, accounting and advisory for owner-managed companies":
                ["corporate tax", "accounting", "advisory"],
            "Comprehensive GP care for Back, Neck and Joint Pain, sports injuries and chronic conditions": ["comprehensive gp care", "gp care"],
            "An independent locum marketplace that connects doctors with hospitals": ["independent locum marketplace", "locum marketplace"],
            "Simple, friendly and affordable bookkeeping for cafes": ["affordable bookkeeping"],
            "Tax, bookkeeping and payroll": ["tax", "bookkeeping", "payroll"],
            "We look after Gatsby websites for small Australian businesses": ["gatsby websites"],
            "Helps tradies get paid faster": ["get paid faster"],
            "Helps Australian students put their portfolio online with Jekyll": ["put portfolio online"],
            "Helps students ace exams, get into medicine and stay calm": ["students ace exams"],
            "Teaches adults to swim": ["learn to swim"],
            "Helping small businesses with their tax returns": ["tax returns"],
            "We care for older people in their own homes": ["care for older people"],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.searches(text, "Acme"), found)

    def test_nothing_where_it_would_bring_back_other_peoples_topics(self):
        for text in ("", "Acme", "Helps startups grow", "We are passionate about coffee", "Tools and a marketplace for makers",
                     "Software that helps tradies get paid", "Trusted by 500 clinics"):
            with self.subTest(text=text):
                self.assertEqual(words.searches(text, "Acme"), [])


class AudienceTests(SimpleTestCase):
    def test_whom_the_description_names(self):
        for text, whom in {
            "Booking software for physiotherapy clinics. Save hours for free.": "physiotherapy clinics",
            "Runs kayak tours. Perfect for beginners and families.": "beginners and families",
            "Payroll software for cafes | Acme": "cafes",
            "Helps tradies get paid faster": "tradies",
            "Our app helps small business owners in regional towns send invoices": "small business owners in regional towns",
            "Helping small businesses with their tax returns": "small businesses",
            "Empowering the Australian AI community": "the Australian AI community",
            "Sells surfboards to beginners": "beginners",
            "Teaches adults to swim": "adults",
            "Connects farmers with chefs": "farmers",
            "Helps women in tech find jobs": "women in tech",
            "Helps cafes and restaurants manage bookings": "cafes and restaurants",
            "Assisting seniors to stay at home": "seniors",
            "Based in Melbourne, we help tradies get paid": "tradies",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.audience(text, "Acme"), whom)

    def test_else_what_they_need(self):
        for text, whom in {
            KAYAKS: "People who need guided kayak tours of the harbour",
            "Runs kayak tours. We leave at nine for two hours.": "People who need kayak tours",
            "Kayaks for hire": "People who need kayaks for hire",
            "Manage your cafe from your phone": "People who want to manage their cafe from their phone",
            "Music that plays while you sleep": "People who need music that plays while they sleep",
            "We're building the future of care": "People who need what Acme offers",
            "Helps your team stay organised": "People who need what Acme offers",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.audience(text, "Acme"), whom)
        self.assertEqual(words.audience("Trains dogs and their owners"), "People who need what this startup offers")
        self.assertEqual(words.audience(""), "")


class ReadersTests(SimpleTestCase):
    def test_a_list_of_readers_becomes_their_names(self):
        for text, whom in {
            'Use this company as the "home base" in articles for readers such as: - **Australian locum doctors:** they look for shifts that pay '
            "well. - **Hospital rostering managers** who fill gaps - **GP clinics:** need cover": "Australian locum doctors, hospital rostering managers and GP clinics",
            "Our readers are:\n\n- **Locum doctors:** want shifts\n- **Junior doctors** (first years)": "Locum doctors and junior doctors",
            "Target audience:\n1. Tradies\n2. Small builders": "Tradies and small builders",
            "- small cafes\n- bakeries": "small cafes and bakeries",
            "Our customers are: * Founders - early ones * Investors": "Founders and investors",
            "For: - Women over 40": "Women over 40",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.readers(text), whom)

    def test_any_other_text_stays_as_the_founder_wrote_it(self):
        for text in ("Small cafe owners in Melbourne who want more weekday customers", "Cafe owners in Melbourne - and their staff",
                     "Meals for busy parents: - healthy - quick", "Busy parents: - want healthy meals - have no time",
                     "We write for customers - they love us - daily", "People aged 18. They like boats", "Women 25-40 in Sydney", ""):
            with self.subTest(text=text):
                self.assertEqual(words.readers(text), text)
        self.assertEqual(words.readers("**Cafe owners**\nwho want `more`"), "Cafe owners who want more")
        self.assertEqual(words.readers(None), "")


class WhoTests(SimpleTestCase):
    def test_the_people_without_what_is_said_about_them(self):
        for text, people in {
            "Visitors to Sydney who have never been in a kayak before": "Visitors to Sydney",
            "Small cafe owners in Melbourne who want more weekday customers": "Small cafe owners in Melbourne",
            "First-time founders in Australia who are building their first web app": "First-time founders in Australia",
            "Owners of small Australian businesses who want a simple website for their trade or shop": "Owners of small Australian businesses",
            "Australians with a small shed who want to set up a safe home workshop": "Australians with a small shed",
            "Busy founders, looking for their first ten customers in Australia": "Busy founders",
            "Growers in the north of the state that sell at markets": "Growers in the north of the state",
            'Use this as the "home base" for readers such as: - **Australian locum doctors:** they look for shifts': "Australian locum doctors",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.who(text), people)

    def test_what_fits_stays_whole(self):
        for text in ("Adults in Singapore with back, neck and joint pain", "Managers of aged care homes and their nursing teams",
                     "People who run", "Cafe owners.", "People who want to get paid faster", "Startups that have raised a seed round"):
            with self.subTest(text=text):
                self.assertEqual(words.who(text), text.rstrip("."))

    def test_a_long_one_ends_with_a_whole_part(self):
        for text, people in {
            "Adults in Singapore with chronic back, neck, shoulder, knee, hip and ankle pain": "Adults in Singapore",
            "Parents of young children with allergies in the outer suburbs of Melbourne": "Parents of young children with allergies",
            "Plumbers, electricians, carpenters, builders, roofers, painters and tilers in Sydney":
                "Plumbers, electricians, carpenters, builders and roofers",
            "People who want to get the invoices of their small business paid without a single phone call": "People who want to get the invoices of their small business",
            "Founders who have raised their first round and are about to hire a first head of marketing": "Founders",
            "x" * 100 + " and many more words": "x" * 60,
            "": "",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.who(text), people)


class SentenceTests(SimpleTestCase):
    def test_a_full_stop_in_a_name_ends_nothing(self):
        self.assertEqual(words.sentences("Cafe in St. Kilda. Open all day, e.g. for lunch."),
                         ["Cafe in St. Kilda", "Open all day, e.g. for lunch"])


class PeopleTests(SimpleTestCase):
    FORM = 'Use this company as the "home base" in articles for readers such as:'

    def test_the_words_of_our_own_form_are_never_somebodys_customer(self):
        for text, people in {
            f"{self.FORM} - **Australian locum doctors:**": "Australian locum doctors",
            f"{self.FORM}\n\n- **Australian locum doctors:** Doctors who want flexible shifts.\n- **Practice managers:** They fill gaps.":
                "Australian locum doctors and practice managers",
            f"{self.FORM} - **Clinics:** a - **GPs** b - **Hospital teams:** c - **Pract": "Clinics, GPs and hospital teams",
            f"Primary audience {self.FORM} busy clinic owners": "busy clinic owners",
            self.FORM: "",
            f"{self.FORM} - **[Persona 1]:** [Brief description]": "",
            f"{self.FORM} **Locum doctors:**": "Locum doctors",
            "1. **Clinics** want **quick** help 2. **Trainers**": "Clinics and trainers",
            f"{self.FORM} – **Australian locum doctors:** They look for shifts – **Hospitals and clinics:** They fill rosters":
                "Australian locum doctors, hospitals and clinics",
            "**Parents** who plan a **party** at home": "Parents who plan a party at home",
            "Parents who plan a **party** at home": "Parents who plan a party at home",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.people(text), people)

    def test_what_a_founder_wrote_stays_as_it_is(self):
        for text in ("", "Parents - mostly mums", "- Cafes\n- Bars", "2 to 5 person teams * with a budget", "People who use this company as a home"):
            with self.subTest(text=text):
                self.assertEqual(words.people(text), text)
        self.assertEqual(words.people(None), "")
