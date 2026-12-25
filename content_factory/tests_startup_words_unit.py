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
        }.items():
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", thing))

    def test_the_startups_name_is_left_out(self):
        for text in ("Acme | Payroll for cafes", "Payroll for cafes | Acme", "Acme: Payroll for cafes",
                     "Acme - payroll for cafes", "Acme is payroll for cafes", "Acme offers payroll for cafes"):
            with self.subTest(text=text):
                self.assertEqual(words.phrase(text, "Acme"), ("noun", "payroll for cafes"))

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

    def test_words_that_fit_no_sentence_say_so(self):
        for text in ("", "Acme.", "Our platform for physios", "We're building the future of care", "Trains dogs and their owners",
                     "Customers can book a kayak online", "Kayak tours leave at nine every morning", "Caters for weddings",
                     "Welcome to Harbour Kayaks, the home of paddling", "www.acme.com.au", "It works for cafes",
                     "Provides clinics with booking software"):
            with self.subTest(text=text):
                self.assertIsNone(words.phrase(text, "Acme"))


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
