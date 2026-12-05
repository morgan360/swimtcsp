from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

import core.urls  # noqa: F401  — registers the panels' models
from lessons.models import Category, Product, Program
from lessons_bookings.models import LessonEnrollment, Term
from users.models import Swimling

User = get_user_model()


class LessonEnrollmentsReportTests(TestCase):
    """The finance panel's enrollments-per-term and fill-per-lesson page."""

    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])

        today = timezone.now().date()
        cls.last = Term.objects.create(start_date=today - timedelta(days=100), end_date=today - timedelta(days=30))
        cls.this = Term.objects.create(start_date=today - timedelta(days=10), end_date=today + timedelta(days=50))
        # A term older than "last" must not appear.
        Term.objects.create(start_date=today - timedelta(days=300), end_date=today - timedelta(days=200))

        category = Category.objects.create(name="Beginners 1", program=Program.objects.create(name="P"))
        cls.active = Product.objects.create(category=category, day_of_week=0, num_places=4, active=True)
        cls.retired = Product.objects.create(category=category, day_of_week=2, num_places=10, active=False)
        Product.objects.create(category=category, day_of_week=4, num_places=8, active=False)  # never used

        guardian = User.objects.create_user(email="parent@example.com", password="pw", first_name="P")
        kids = [Swimling.objects.create(guardian=guardian, first_name=f"Kid{i}", last_name="T") for i in range(5)]
        for kid in kids[:3]:
            LessonEnrollment.objects.create(lesson=cls.active, swimling=kid, term=cls.this)
        LessonEnrollment.objects.create(lesson=cls.active, swimling=kids[0], term=cls.last)
        LessonEnrollment.objects.create(lesson=cls.retired, swimling=kids[4], term=cls.last)

    def get(self):
        self.client.force_login(self.manager)
        return self.client.get(reverse("finance:lesson_enrollments"))

    def test_index_links_to_the_report(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:index"))
        self.assertContains(response, reverse("finance:lesson_enrollments"))

    def test_shows_only_the_terms_that_exist(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        summaries = response.context["term_summaries"]
        # No next term has been created, so only last and this.
        self.assertEqual([s["label"] for s in summaries], ["Last term", "This term"])
        self.assertEqual([s["term"] for s in summaries], [self.last, self.this])

    def test_term_totals(self):
        last, this = self.get().context["term_summaries"]
        # Last term: the active lesson (1/4) and the retired one that had a swimmer (1/10).
        self.assertEqual((last["enrolled"], last["places"]), (2, 14))
        # This term: only the active lesson is running.
        self.assertEqual((this["enrolled"], this["places"], this["pct"]), (3, 4, 75))

    def test_lesson_fill(self):
        rows = {row["lesson"]: row for row in self.get().context["rows"]}
        # The retired lesson with no swimmers in any shown term is left out.
        self.assertEqual(set(rows), {self.active, self.retired})
        self.assertEqual([c["pct"] for c in rows[self.active]["cells"]], [25, 75])
        last_cell, this_cell = rows[self.retired]["cells"]
        self.assertEqual(last_cell["pct"], 10)
        self.assertFalse(this_cell["running"])


class ActivityReportTests(TestCase):
    """The finance panel's today / yesterday / this-week activity page."""

    @classmethod
    def setUpTestData(cls):
        from swims_orders.models import Order as SwimOrder
        from users.models import LoginEvent

        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        cls.customer = User.objects.create_user(email="parent@example.com", password="pw", first_name="P")

        now = timezone.localtime()
        cls.yesterday_noon = now.replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
        cls.yesterday_in_week = now.weekday() > 0

        SwimOrder.objects.create(user=cls.customer, paid=True, amount="6.50")
        SwimOrder.objects.create(user=cls.customer, paid=True, amount="5.00", payment_status="refunded")
        SwimOrder.objects.create(user=cls.customer, paid=False, amount="9.00")
        old = SwimOrder.objects.create(user=cls.customer, paid=True, amount="4.00")
        SwimOrder.objects.filter(pk=old.pk).update(created=cls.yesterday_noon)

        LoginEvent.objects.create(user=cls.customer)
        LoginEvent.objects.create(user=cls.customer)
        LoginEvent.objects.create(user=cls.manager)

        from users.models import ActiveDay
        ActiveDay.objects.create(user=cls.customer, date=now.date())
        ActiveDay.objects.create(user=cls.customer, date=cls.yesterday_noon.date())

    def rows(self):
        self.client.force_login(self.manager)  # itself logs a staff login
        response = self.client.get(reverse("finance:activity_report"))
        self.assertEqual(response.status_code, 200)
        return {(heading, row["label"]): row["values"] for heading, rows in response.context["sections"] for row in rows}

    def test_index_links_to_the_report(self):
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("finance:index")), reverse("finance:activity_report"))

    def test_paid_swim_orders_by_period(self):
        rows = self.rows()
        week = 2 if self.yesterday_in_week else 1
        # Unpaid and refunded orders are left out.
        self.assertEqual(rows[("🏊 Public swims", "Paid orders")], [1, 1, week])
        today, yesterday, _ = rows[("🏊 Public swims", "Revenue")]
        self.assertEqual((today, yesterday), (Decimal("6.50"), Decimal("4.00")))
        self.assertEqual(rows[("💶 All orders", "Paid orders")], [1, 1, week])

    def test_logins_split_staff_and_customers(self):
        rows = self.rows()
        self.assertEqual(rows[("👪 Customers", "Logins")][0], 2)
        self.assertEqual(rows[("👪 Customers", "Customers who logged in")][0], 1)
        # The one created above, plus force_login in rows().
        self.assertEqual(rows[("🧑‍💼 Staff", "Logins")][0], 2)
        self.assertEqual(rows[("🧑‍💼 Staff", "Staff who logged in")][0], 1)

    def test_active_users(self):
        rows = self.rows()
        week = 1  # the same customer on two days is one person this week
        self.assertEqual(rows[("👪 Customers", "Active customers")], [1, 1, week])
        # rows() itself was a staff page view today.
        self.assertEqual(rows[("🧑‍💼 Staff", "Active staff")][0], 1)

    def test_panel_context_is_present(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:activity_report"))
        self.assertIn("tcsp_panels", response.context)


class DashboardTests(TestCase):
    """The finance panel's live dashboard: dials, tiles and charts."""

    @classmethod
    def setUpTestData(cls):
        from anseo.models import AttendanceEntry, AttendanceRoll
        from swims.models import PriceVariant, PublicSwimCategory, PublicSwimProduct
        from swims_orders.models import Order as SwimOrder, OrderItem as SwimOrderItem

        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        cls.staff = User.objects.create_user(email="staff@tcsp.ie", password="pw", first_name="S")
        cls.staff.is_staff = True
        cls.staff.save(update_fields=["is_staff"])
        customer = User.objects.create_user(email="parent@example.com", password="pw", first_name="P")

        now = timezone.localtime()
        today = now.date()
        cls.term = Term.objects.create(start_date=today - timedelta(days=10), end_date=today + timedelta(days=50))
        category = Category.objects.create(name="Beginners 1", program=Program.objects.create(name="P"))
        cls.lesson = Product.objects.create(category=category, day_of_week=0, num_places=5, active=True)
        kids = [Swimling.objects.create(guardian=customer, first_name=f"Kid{i}", last_name="T") for i in range(5)]
        enrolments = [LessonEnrollment.objects.create(lesson=cls.lesson, swimling=kid, term=cls.term)
                      for kid in kids]

        # Today's swims: 20 places in today's session, plus another day's that must not count.
        swims = PublicSwimCategory.objects.create(name="Lane Swim", slug="lane-swim")
        session = PublicSwimProduct.objects.create(category=swims, day_of_week=today.weekday(),
                                                   start_time=now.time().replace(hour=7, minute=0),
                                                   end_time=now.time().replace(hour=8, minute=0),
                                                   num_places=20, available=True)
        PublicSwimProduct.objects.create(category=swims, day_of_week=(today.weekday() + 1) % 7,
                                         start_time=session.start_time, end_time=session.end_time,
                                         num_places=50, available=True)
        variant = PriceVariant.objects.create(product=session, variant="Adult", price=8)

        def swim_order(booking, quantity, **kwargs):
            order = SwimOrder.objects.create(user=customer, product=session, booking=booking, amount="8.00", **kwargs)
            SwimOrderItem.objects.create(order=order, variant=variant, quantity=quantity)

        swim_order(today, 3, paid=True)
        swim_order(today, 2, paid=True, payment_status="refunded")
        swim_order(today, 4, paid=False)
        swim_order(today + timedelta(days=7), 6, paid=True)

        # Today's register: 2 present, 1 late, 1 absent and 1 not marked.
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        roll = AttendanceRoll.objects.create(product=cls.lesson, term=cls.term,
                                             window_start=day_start + timedelta(hours=8),
                                             window_end=day_start + timedelta(hours=16))
        statuses = [AttendanceEntry.PRESENT, AttendanceEntry.PRESENT, AttendanceEntry.LATE, AttendanceEntry.ABSENT,
                    AttendanceEntry.UNKNOWN]
        for enrolment, status in zip(enrolments, statuses):
            AttendanceEntry.objects.create(roll=roll, enrollment=enrolment, swimling_id=enrolment.swimling_id,
                                           status=status)

    def get(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:dashboard"))
        self.assertEqual(response.status_code, 200)
        return response

    def test_year_strip_has_twelve_months_and_forks_multi_day_closures(self):
        from timetable.models import CalendarEvent

        start = timezone.localdate().replace(day=1) + timedelta(days=40)
        CalendarEvent.objects.create(title="Maintenance", category="closure", affects=CalendarEvent.AFFECTS_ALL,
                                     start_date=start, end_date=start + timedelta(days=2))
        response = self.get()
        slots = response.context["year_strip"]["slots"]
        self.assertEqual(len(slots), 12)
        closures = [f for slot in slots for f in slot["flags"] if f["kind"] == "closed"]
        self.assertEqual(len(closures), 1)
        self.assertTrue(closures[0]["multi"])
        self.assertEqual(closures[0]["text"], "Closed")
        self.assertContains(response, "The year ahead")
        self.assertContains(response, "Pool closed: Maintenance")  # hover text
        self.assertContains(response, "yf-flag yf-multi yc-closed")

    def dials(self):
        return {dial["title"]: dial for dial in self.get().context["dials"]}

    def test_confirmed_email_dial_counts_guardians_as_the_reminder_does(self):
        from allauth.account.models import EmailAddress
        from allauth.socialaccount.models import SocialAccount

        parent = User.objects.get(email="parent@example.com")
        dial = self.dials()["Guardians with confirmed email"]
        self.assertEqual((dial["value"], dial["max"]), (0, 1))

        # Google's word counts, for the same address only.
        google = SocialAccount.objects.create(user=parent, provider="google", uid="g1",
                                              extra_data={"email": "other@gmail.com", "email_verified": True})
        self.assertEqual(self.dials()["Guardians with confirmed email"]["value"], 0)
        google.extra_data = {"email": "Parent@example.com", "email_verified": True}
        google.save()
        self.assertEqual(self.dials()["Guardians with confirmed email"]["value"], 1)

        google.delete()
        EmailAddress.objects.create(user=parent, email="PARENT@example.com", verified=True, primary=True)
        self.assertEqual(self.dials()["Guardians with confirmed email"]["value"], 1)

    def test_guardian_dials_leave_out_archived_families_but_say_so(self):
        parent = User.objects.get(email="parent@example.com")
        lapsed = User.objects.create_user(email="lapsed@example.com", password="x", first_name="L")
        Swimling.objects.create(guardian=lapsed, first_name="Old", last_name="T")
        User.objects.filter(pk=lapsed.pk).update(archived_at=timezone.now())

        for title in ("Guardians with confirmed email", "Guardians with 2FA"):
            dial = self.dials()[title]
            self.assertEqual(dial["max"], 1, title)
        self.assertContains(self.get(), "1 archived not counted")
        self.assertIsNone(parent.archived_at)

    def test_timetable_use_tiles(self):
        from timetable.models import PageVisit

        today = timezone.localdate()
        PageVisit.objects.create(date=today, page=PageVisit.TIMETABLE, count=7)
        PageVisit.objects.create(date=today, page=PageVisit.TAB_CALENDAR, count=2)
        PageVisit.objects.create(date=today, page=PageVisit.BOOK_TIMETABLE, count=3)
        PageVisit.objects.create(date=today, page=PageVisit.BOOK_HOME, count=1)
        tiles = {t["label"]: t for t in self.get().context["tiles"]}
        self.assertEqual(tiles["Timetable views"]["today"], 7)
        self.assertIn("2 calendar", tiles["Timetable views"]["hint"])
        self.assertEqual(tiles["Book clicks"]["today"], 4)
        self.assertIn("3 from the timetable, 1 from the homepage", tiles["Book clicks"]["hint"])
        self.assertEqual(tiles["Calendar views"]["today"], 2)

    def test_faq_views_tile(self):
        from timetable.models import PageVisit

        today = timezone.localdate()
        PageVisit.objects.create(date=today, page=PageVisit.FAQ_SWIMS, count=5)
        PageVisit.objects.create(date=today, page=PageVisit.FAQ_LESSONS, count=2)
        tile = {t["label"]: t for t in self.get().context["tiles"]}["FAQ views"]
        self.assertEqual(tile["today"], 7)
        self.assertIn("5 public swims, 2 lessons", tile["hint"])

    def test_every_dial_and_tile_is_in_a_section(self):
        context = self.get().context
        sections = context["sections"]
        self.assertEqual(list(sections), ["enrolments", "security", "operations", "admin", "finance"])
        placed_dials = [d["title"] for s in sections.values() for d in s["dials"]]
        placed_tiles = [t["label"] for s in sections.values() for t in s["tiles"]]
        self.assertCountEqual(placed_dials, [d["title"] for d in context["dials"]])
        self.assertCountEqual(placed_tiles, [t["label"] for t in context["tiles"]])

    def test_coupon_values(self):
        from django.contrib.contenttypes.models import ContentType
        from coupons.models import Coupon, CouponRedemption

        current = timezone.now()
        day = timedelta(days=1)

        def coupon(code, value, balance, **kwargs):
            fields = {"discount_type": "fixed", "valid_from": current - day, "valid_to": current + day, **kwargs}
            return Coupon.objects.create(code=code, discount_value=value, balance_remaining=balance, **fields)

        usable = coupon("USABLE", 50, 30)
        coupon("SPENT", 20, Decimal("0.01"), valid_to=current - day)  # expired, a cent left
        coupon("OFF", 40, 40, active=False)  # switched off: in neither figure
        coupon("MULTI", 10, 10, multi_use=True)
        coupon("PERCENT", 25, 25, discount_type="percent")

        target = {"content_type": ContentType.objects.get_for_model(Coupon), "object_id": usable.id}
        CouponRedemption.objects.create(coupon=usable, redeemed_amount=20, confirmed=True, **target)
        CouponRedemption.objects.create(coupon=usable, redeemed_amount=99, confirmed=False, **target)
        old = CouponRedemption.objects.create(coupon=usable, redeemed_amount=5, confirmed=True, **target)
        CouponRedemption.objects.filter(id=old.id).update(redeemed_at=current - timedelta(days=30))

        response = self.get()
        totals = response.context["coupons"]
        self.assertEqual((totals["unused"]["value"], totals["unused"]["count"]), (Decimal("30"), 1))
        self.assertEqual((totals["expired"]["value"], totals["expired"]["count"]), (Decimal("0.01"), 1))
        self.assertEqual(totals["used_week"]["value"], Decimal("20"))
        self.assertEqual((totals["used_all"]["value"], totals["used_all"]["count"]), (Decimal("25"), 2))
        self.assertEqual(totals["multi_use"], 1)
        self.assertNotContains(response, "USABLE")

    def test_security_incidents_are_shown(self):
        from security.models import SecurityIncident

        SecurityIncident.objects.create(kind="probe_blocked", ip="203.0.113.9", path="/wp-login.php")
        response = self.get()
        self.assertContains(response, "203.0.113.9")
        tiles = {t["label"]: t for t in response.context["tiles"]}
        self.assertEqual(tiles["Attackers blocked"]["today"], 1)

    def section_links(self):
        sections = self.get().context["sections"]
        return {key: [l["url"] for l in s.get("links", [])] for key, s in sections.items()}

    def test_sections_link_to_their_full_figures(self):
        from django.contrib.auth.models import Permission

        self.manager.user_permissions.add(
            Permission.objects.get(codename="view_coupon"), Permission.objects.get(codename="view_securityincident"))
        urls = self.section_links()
        self.assertEqual(urls["finance"], [reverse("finance:revenue_report"), reverse("finance:reconciliation"),
                                           reverse("finance:coupons_coupon_changelist"),
                                           reverse("finance:activity_report")])
        self.assertEqual(urls["enrolments"], [reverse("finance:lesson_enrollments")])
        self.assertEqual(urls["security"], [reverse("settings:security_securityincident_changelist")])
        for url in urls["finance"] + urls["enrolments"] + urls["security"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_links_someone_cannot_open_are_left_out(self):
        urls = self.section_links()
        self.assertNotIn(reverse("finance:coupons_coupon_changelist"), urls["finance"])
        self.assertEqual(urls["security"], [])
        self.assertEqual(len(urls["finance"]), 3)

    def test_unrecorded_registers_lists_classes_with_nothing_marked(self):
        from datetime import datetime, time

        from anseo.models import AttendanceEntry, AttendanceRoll
        from timetable.models import CalendarEvent
        from finances.views import _unrecorded_registers

        monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
        category = Category.objects.create(name="Reg", program=Program.objects.create(name="R"))
        parent = User.objects.create_user(email="reg@example.com", password="pw", first_name="R")
        kid = Swimling.objects.create(guardian=parent, first_name="K", last_name="T")

        def lesson(name, day, hour=9):
            product = Product.objects.create(category=category, name=name, day_of_week=day, num_places=5,
                                             active=True, start_time=time(hour), end_time=time(hour, 30))
            enrolment = LessonEnrollment.objects.create(lesson=product, swimling=kid, term=self.term)
            return product, enrolment

        missed, _ = lesson("Missed", 2)
        marked, enrolment = lesson("Marked", 2)
        closed, _ = lesson("Closed", 3)
        evening, _ = lesson("Not started", 2, hour=18)
        window = timezone.make_aware(datetime.combine(monday + timedelta(days=2), time(8)))
        roll = AttendanceRoll.objects.create(product=marked, term=self.term, window_start=window,
                                             window_end=window + timedelta(hours=8))
        AttendanceEntry.objects.create(roll=roll, enrollment=enrolment, swimling_id=kid.id,
                                       status=AttendanceEntry.PRESENT)
        CalendarEvent.objects.create(title="Shut", category="closure", affects="lessons",
                                     start_date=monday + timedelta(days=3))

        # As if it were Thursday at noon.
        ids = [row["lesson_id"] for row in _unrecorded_registers(monday + timedelta(days=3), time(12))["rows"]]
        self.assertIn(missed.id, ids)
        self.assertIn(evening.id, ids)  # Wednesday's has happened by Thursday
        self.assertNotIn(marked.id, ids)
        self.assertNotIn(closed.id, ids)

        # Wednesday at noon: the 18:00 class hasn't started.
        ids = [row["lesson_id"] for row in _unrecorded_registers(monday + timedelta(days=2), time(12))["rows"]]
        self.assertIn(missed.id, ids)
        self.assertNotIn(evening.id, ids)

    def test_unrecorded_registers_page_opens_from_operations(self):
        url = reverse("finance:unrecorded_registers")
        self.assertIn(url, self.section_links()["operations"])
        self.assertContains(self.client.get(url), "Classes with unrecorded registers")
        self.assertContains(self.client.get(url + "?week=last"), "Last week")

    def test_index_links_to_the_dashboard(self):
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("finance:index")), reverse("finance:dashboard"))

    def test_plain_staff_cannot_open_it(self):
        self.client.force_login(self.staff)
        self.assertIn(self.client.get(reverse("finance:dashboard")).status_code, (302, 403))

    def test_every_dial_explains_what_it_counts(self):
        response = self.get()
        for dial in response.context["dials"]:
            self.assertTrue(dial.get("info"), dial["title"])
        self.assertContains(response, "Counts places, not children")

    def test_swims_dial_counts_todays_paid_swimmers(self):
        dial = self.dials()["Today’s public swims"]
        # Refunded, unpaid and next week's bookings are left out; so is the other day's session.
        self.assertEqual((dial["value"], dial["max"], dial["pct"]), (3, 20, 15))

    def test_attendance_counts_unmarked_entries(self):
        dial = self.dials()["Swimmers’ attendance today"]
        self.assertEqual((dial["value"], dial["max"], dial["pct"]), (3, 5, 60))
        self.assertEqual(dial["caption"], "present or late · 1 not marked")
        self.assertEqual(dial["level"], "mid")

    def test_term_dial_has_no_target_without_a_previous_term(self):
        dial = self.dials()["This term’s lessons"]
        self.assertIsNone(dial["target_angle"])
        self.assertNotContains(self.get(), 'class="target"')

    def test_term_dial_marks_last_terms_fill(self):
        today = timezone.localdate()
        last = Term.objects.create(start_date=today - timedelta(days=80), end_date=today - timedelta(days=20))
        for kid in Swimling.objects.all()[:2]:
            LessonEnrollment.objects.create(lesson=self.lesson, swimling=kid, term=last)
        dial = self.dials()["This term’s lessons"]
        # 2 of 5 places last term: 40%, so the marker sits at -90 + 1.8 * 40 degrees.
        self.assertEqual((dial["target"], dial["target_angle"]), (40, -18.0))
        self.assertContains(self.get(), "Last term: 40%")

    def test_term_dial_matches_lesson_enrollments(self):
        self.client.force_login(self.manager)
        report = self.client.get(reverse("finance:lesson_enrollments")).context["term_summaries"]
        this = next(s for s in report if s["term"] == self.term)
        dial = self.dials()["This term’s lessons"]
        self.assertEqual((dial["value"], dial["max"]), (this["enrolled"], this["places"]))
        # 5 of 5: the needle is at full and the class counts as full.
        self.assertEqual((dial["pct"], dial["angle"], dial["level"]), (100, 90.0, "high"))
        self.assertEqual(self.get().context["term_fill"]["full"], 1)

    def this_weeks_registers(self):
        return self.get().context["sections"]["operations"]["register_grid"][0]

    def test_registers_taken_this_week(self):
        week = self.this_weeks_registers()
        # The one Monday lesson is always due by today, and today's register for it is marked.
        self.assertEqual((week["taken"], week["due"]), (1, 1))
        self.assertNotIn("Classes’ attendance recorded this week", self.dials())

    def test_register_grid_ignores_registers_nobody_marked(self):
        from anseo.models import AttendanceEntry
        AttendanceEntry.objects.update(status=AttendanceEntry.UNKNOWN)
        week = self.this_weeks_registers()
        self.assertEqual(week["taken"], 0)

    def test_live_dashboard_shows_two_weeks_and_summaries_show_this_week(self):
        def titles(grid):
            return [week["title"] for week in grid]

        self.assertEqual(titles(self.get().context["sections"]["operations"]["register_grid"]),
                         ["This week", "Last week"])
        for url in (reverse("operations:index"), reverse("dashboard:dashboard_home")):
            with self.subTest(url=url):
                self.assertEqual(titles(self.client.get(url).context["register_grid"]), ["This week"])

    def test_register_grid_states_closures_and_catch_ups(self):
        from datetime import datetime, time

        from anseo.models import AttendanceEntry, AttendanceRoll
        from timetable.models import CalendarEvent
        from finances.views import _register_grid, _unrecorded_registers

        this_monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
        last_monday = this_monday - timedelta(days=7)
        self.term.start_date = last_monday - timedelta(days=7)
        self.term.end_date = this_monday + timedelta(days=30)
        self.term.save()
        category = Category.objects.create(name="Grid", program=Program.objects.create(name="G"))
        parent = User.objects.create_user(email="grid@example.com", password="pw", first_name="G")
        kid = Swimling.objects.create(guardian=parent, first_name="K", last_name="T")

        def lesson(name, day, hour=9):
            product = Product.objects.create(category=category, name=name, day_of_week=day, num_places=5,
                                             active=True, start_time=time(hour), end_time=time(hour, 30))
            return product, LessonEnrollment.objects.create(lesson=product, swimling=kid, term=self.term)

        def mark(product, enrolment, day):
            window = timezone.make_aware(datetime.combine(day, time(8)))
            roll = AttendanceRoll.objects.create(product=product, term=self.term, window_start=window,
                                                 window_end=window + timedelta(hours=8))
            AttendanceEntry.objects.create(roll=roll, enrollment=enrolment, swimling_id=kid.id,
                                           status=AttendanceEntry.ABSENT)

        caught_up, enrolment = lesson("Caught up", 2)
        evening, _ = lesson("Evening", 2, hour=18)
        friday_class, _ = lesson("Friday", 4)
        lesson("Closed", 3)
        # Marked on Monday of this week, for Wednesday of last week.
        mark(caught_up, enrolment, this_monday)
        CalendarEvent.objects.create(title="Shut", category="closure", affects="lessons",
                                     start_date=this_monday + timedelta(days=3))

        # As if it were this Wednesday at noon.
        wednesday = this_monday + timedelta(days=2)
        this_week, last_week = _register_grid(wednesday, time(12))
        days = {day["date"].weekday(): day for day in this_week["days"]}
        states = {box["lesson_id"]: box["state"] for box in days[2]["boxes"]}
        self.assertEqual((states[caught_up.id], states[evening.id]), ("missed", "later"))
        self.assertEqual(days[3]["closed"], "No lessons")
        friday = next(box for box in days[4]["boxes"] if box["lesson_id"] == friday_class.id)
        self.assertEqual((friday["state"], friday["url"]), ("later", None))

        last_days = {day["date"].weekday(): day for day in last_week["days"]}
        box = next(box for box in last_days[2]["boxes"] if box["lesson_id"] == caught_up.id)
        self.assertEqual(box["state"], "taken")
        self.assertEqual(box["url"], reverse("anseo:phone_roll", args=[caught_up.id, (last_monday + timedelta(days=2)).isoformat()]))

        # The list of unrecorded classes agrees.
        rows = _unrecorded_registers(wednesday, time(12), weeks_back=1)["rows"]
        self.assertNotIn(caught_up.id, [row["lesson_id"] for row in rows])

    def test_term_attendance_leaves_out_not_marked(self):
        from anseo.models import AttendanceEntry, AttendanceRoll
        from finances.views import _term_attendance

        AttendanceEntry.objects.all().delete()
        self.assertEqual(_term_attendance(self.term), {"registers": 0})
        roll = AttendanceRoll.objects.filter(term=self.term).first()
        enrolment = LessonEnrollment.objects.filter(term=self.term).first()
        for number, status in enumerate(("present", "late", "absent", "unknown")):
            kid = Swimling.objects.create(guardian=enrolment.swimling.guardian, first_name=f"A{number}", last_name="T")
            other = LessonEnrollment.objects.create(lesson=enrolment.lesson, swimling=kid, term=self.term)
            AttendanceEntry.objects.create(roll=roll, enrollment=other, swimling_id=kid.id, status=status)
        self.assertEqual(_term_attendance(self.term), {"registers": 1, "pct": 67, "per_class": 2.0})

    def test_old_finances_dashboard_url_is_not_the_live_dashboard(self):
        # The live dashboard once shared the name ``dashboard`` with the older view
        # behind /finances/dashboard/, replacing it there without the Finance panel's
        # Manager/Full-Timer check.
        from django.urls import resolve
        from finances import views
        self.assertIs(resolve("/finances/dashboard/").func, views.dashboard)
        self.assertIsNot(views.dashboard, views.live_dashboard)

    def test_operations_home_shows_the_strip_to_any_staff(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("operations:index"))
        self.assertEqual(response.status_code, 200)
        titles = [d["title"] for d in response.context["dial_strip"]]
        self.assertEqual(titles, ["Today’s public swims", "Swimmers’ attendance today", "This term’s lessons"])
        self.assertContains(response, "reg-week")
        self.assertContains(response, "The year ahead")
        self.assertEqual(len(response.context["year_strip"]["slots"]), 12)
        # Plain staff cannot open Finance, so no link to it and no money on the page.
        self.assertIsNone(response.context["live_dashboard_url"])
        self.assertNotContains(response, "Full dashboard")
        self.assertNotContains(response, "€")

    def test_operations_strip_links_finance_users_to_the_dashboard(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("operations:index"))
        self.assertContains(response, reverse("finance:dashboard"))

    def test_operations_section_pages_go_without_the_strip(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("operations:section", args=["lessons"]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("dial_strip", response.context)

    def test_two_factor_dials(self):
        from allauth.mfa.models import Authenticator
        Authenticator.objects.create(user=self.manager, type=Authenticator.Type.TOTP, data={})
        Authenticator.objects.create(user=self.manager, type=Authenticator.Type.RECOVERY_CODES, data={})
        # Recovery codes on their own are not an authenticator app.
        Authenticator.objects.create(user=self.staff, type=Authenticator.Type.RECOVERY_CODES, data={})
        guardian = Swimling.objects.first().guardian
        Authenticator.objects.create(user=guardian, type=Authenticator.Type.TOTP, data={})
        # A customer with no swimmer is not counted as a guardian.
        User.objects.create_user(email="swimmer@example.com", password="pw", first_name="S")

        dials = self.dials()
        self.assertEqual((dials["Staff with 2FA"]["value"], dials["Staff with 2FA"]["max"]), (1, 2))
        self.assertEqual((dials["Guardians with 2FA"]["value"], dials["Guardians with 2FA"]["max"]), (1, 1))

    def test_two_factor_dials_stay_off_the_operations_strip(self):
        self.client.force_login(self.staff)
        titles = [d["title"] for d in self.client.get(reverse("operations:index")).context["dial_strip"]]
        self.assertNotIn("Staff with 2FA", titles)

    def test_no_next_term_hides_its_dial(self):
        self.assertNotIn("Next term booked", self.dials())
        self.assertNotIn("Rebooked for next term", self.dials())

    def test_renders_with_no_terms_at_all(self):
        from anseo.models import AttendanceRoll
        AttendanceRoll.objects.all().delete()  # rolls protect their term
        Term.objects.all().delete()
        response = self.get()
        self.assertNotIn("This term’s lessons", [d["title"] for d in response.context["dials"]])
        self.assertIsNone(response.context["term_fill"])

    def test_money_needing_attention(self):
        from swims.models import PublicSwimProduct
        from swims_orders.models import Order as SwimOrder

        customer = User.objects.get(email="parent@example.com")
        session = PublicSwimProduct.objects.first()
        today = timezone.localdate()

        def order(days_ago, amount, **kwargs):
            placed = SwimOrder.objects.create(user=customer, product=session, booking=today, amount=amount, **kwargs)
            SwimOrder.objects.filter(id=placed.id).update(created=timezone.now() - timedelta(days=days_ago))

        order(3, "12.00", paid=False)   # abandoned
        order(20, "50.00", paid=False)  # too old to count
        order(3, "0.00", paid=False)    # nothing owed
        money = self.get().context["money"]
        # Today's unpaid order from setUpTestData is under a day old, so it is left out.
        self.assertEqual((money["unpaid"]["count"], money["unpaid"]["value"]), (1, Decimal("12.00")))
        # Refunded: the one from setUpTestData. Unmatched: every paid order here lacks a BOIPA txId.
        self.assertEqual((money["refunded"]["count"], money["refunded"]["value"]), (1, Decimal("8.00")))
        order(2, "0.00", paid=True)     # fully couponed: never went to BOIPA
        self.assertEqual(self.get().context["money"]["unmatched"]["count"], 3)

    def test_booking_phase_and_next_date(self):
        today = timezone.localdate()
        Term.objects.filter(id=self.term.id).update(rebooking_date=today - timedelta(days=2),
                                                    booking_date=today + timedelta(days=5))
        phase = self.get().context["phase"]
        self.assertEqual((phase["label"], phase["next"], phase["days"]), ("Rebooking", "booking opens to all", 5))
        self.assertContains(self.get(), "booking opens to all in 5 days")
        self.assertContains(self.get(), "Current Phase – Rebooking")

    def test_rebooked_counts_this_terms_swimmers_with_a_place_next_term(self):
        today = timezone.localdate()
        next_term = Term.objects.create(start_date=today + timedelta(days=60), end_date=today + timedelta(days=120))
        back, back_twice = Swimling.objects.all()[:2]
        newcomer = Swimling.objects.create(guardian=back.guardian, first_name="New", last_name="T")
        other = Product.objects.create(category=self.lesson.category, day_of_week=1, num_places=5, active=True)
        LessonEnrollment.objects.create(lesson=self.lesson, swimling=back, term=next_term)
        LessonEnrollment.objects.create(lesson=self.lesson, swimling=back_twice, term=next_term)
        LessonEnrollment.objects.create(lesson=other, swimling=back_twice, term=next_term)  # two classes, one swimmer
        LessonEnrollment.objects.create(lesson=self.lesson, swimling=newcomer, term=next_term)  # not a rebooking
        dial = self.dials()["Rebooked for next term"]
        self.assertEqual((dial["value"], dial["max"]), (2, 5))

    def test_waiting_list_is_shown_against_its_level(self):
        from waiting_list.models import WaitingList

        kids = Swimling.objects.all()[:3]
        WaitingList.objects.bulk_create([WaitingList(swimling=kids[0], product=self.lesson),
                                         WaitingList(swimling=kids[1], product=self.lesson),
                                         WaitingList(swimling=kids[2], product=self.lesson, completed=True)])
        categories = self.get().context["term_fill"]["categories"]
        self.assertEqual([(c["name"], c["waiting"]) for c in categories], [("Beginners 1", 2)])

    def test_level_boxes_compare_with_next_term_once_rebooking_opens(self):
        today = timezone.localdate()
        next_term = Term.objects.create(start_date=today + timedelta(days=60), end_date=today + timedelta(days=120))
        LessonEnrollment.objects.create(lesson=self.lesson, swimling=Swimling.objects.first(), term=next_term)

        # Before rebooking opens there is nothing to compare with.
        Term.objects.filter(id=self.term.id).update(rebooking_date=today + timedelta(days=3))
        fill = self.get().context["term_fill"]
        self.assertFalse(fill["compares_next"])
        self.assertNotIn("next", fill["categories"][0])

        Term.objects.filter(id=self.term.id).update(rebooking_date=today)
        response = self.get()
        level, = response.context["term_fill"]["categories"]
        self.assertEqual((level["enrolled"], level["places"], level["level"], level["bar"]), (5, 5, "high", 100))
        self.assertEqual((level["next"]["enrolled"], level["next"]["places"], level["next"]["level"]), (1, 5, "low"))
        self.assertContains(response, "Next term: 1 of 5 places booked")
        self.assertNotContains(response, "fillChart")
        self.assertContains(response, "The dashed box is next term")

    def test_chat_budget_reads_the_spend_counters(self):
        from django.core.cache import cache
        from chatbot.helpers import budget

        cache.set(budget.DAILY_KEY, 150, 60)
        cache.set(budget.HOURLY_KEY, 7, 60)
        self.addCleanup(cache.delete_many, [budget.DAILY_KEY, budget.HOURLY_KEY])
        with self.settings(CHATBOT_MAX_MODEL_CALLS_PER_DAY=600, CHATBOT_MAX_MODEL_CALLS_PER_HOUR=100):
            spend = self.get().context["chat_budget"]
        self.assertEqual((spend["today"], spend["day_cap"], spend["hour"], spend["hour_cap"], spend["bar"]),
                         (150, 600, 7, 100, 25))

    def test_swimmers_not_moving_up_counts_four_terms_at_one_level(self):
        today = timezone.localdate()
        stuck, mover = Swimling.objects.all()[:2]
        other = Product.objects.create(category=Category.objects.create(name="Beginners 2", program=Program.objects.first()),
                                       day_of_week=1, num_places=5, active=True)
        for n in range(1, 4):
            old = Term.objects.create(start_date=today - timedelta(days=100 * n + 60),
                                      end_date=today - timedelta(days=100 * n))
            LessonEnrollment.objects.create(lesson=self.lesson, swimling=stuck, term=old)
            # Moved up from another level three terms ago: at this level for three terms, not four.
            LessonEnrollment.objects.create(lesson=other if n >= 3 else self.lesson, swimling=mover, term=old)
        response = self.get()
        self.assertEqual([(row["terms"], row["count"]) for row in response.context["stuck"]["rows"]],
                         [("3 terms", 1), ("4 terms", 1), ("5 terms or more", 0)])
        self.assertEqual((response.context["stuck"]["longest"], response.context["stuck"]["longest_count"]), (4, 1))
        self.assertContains(response, "Longest: <strong>4 terms</strong> (1 swimmer)")
        from dashboard.views import stagnant_swimmers
        (category_id, enrolment, run), = stagnant_swimmers(self.term)
        self.assertEqual((enrolment.swimling_id, enrolment.term_id, len(run)), (stuck.id, self.term.id, 4))
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("dashboard:swimling_stagnation")), stuck.first_name)
        self.assertContains(response, reverse("dashboard:swimling_stagnation"))

    def test_charts_cover_fourteen_days(self):
        data = self.get().context["chart_data"]
        self.assertEqual(len(data["days"]), 14)
        self.assertEqual(len(data["customer_logins"]), 14)
        self.assertEqual(set(data["revenue"]), {"Lesson", "Swim", "School"})
        # Today's paid, non-refunded swim orders: the 3-swimmer order and next week's booking (both placed today).
        self.assertEqual(data["revenue"]["Swim"][-1], 16.0)


class DashboardChatTests(TestCase):
    """The AI chat figures on the live dashboard."""

    @classmethod
    def setUpTestData(cls):
        from chatbot.models import ChatbotQuery

        def staff_member(email, group):
            user = User.objects.create_user(email=email, password="pw", first_name="S")
            user.is_staff = True
            user.save(update_fields=["is_staff"])
            user.groups.add(Group.objects.get_or_create(name=group)[0])
            return user

        cls.manager = staff_member("manager@tcsp.ie", "Manager")
        cls.full_timer = staff_member("full@tcsp.ie", "Full-Timer")
        customer = User.objects.create_user(email="parent@example.com", password="pw", first_name="P")

        def chat(response_type, message="When is the next lane swim?", **kwargs):
            return ChatbotQuery.objects.create(source="public_swim", message=message,
                                               response_type=response_type, **kwargs)

        chat("FAQ")
        chat("FAQ_HEDGED")
        chat("GPT", user=customer)
        chat("GPT")
        chat("BLOCKED", message="something abusive")
        old = chat("GPT")
        ChatbotQuery.objects.filter(pk=old.pk).update(timestamp=timezone.now() - timedelta(days=30))

    def get(self, user=None):
        self.client.force_login(user or self.manager)
        response = self.client.get(reverse("finance:dashboard"))
        self.assertEqual(response.status_code, 200)
        return response

    def test_tile_counts_questions_by_period(self):
        tile = next(t for t in self.get().context["tiles"] if t["label"] == "AI chat questions")
        self.assertEqual(tile["today"], 5)
        self.assertEqual(tile["hint"], "This week: 2 by the AI model, 2 from the FAQ")

    def test_chart_splits_by_answer_type(self):
        chats = self.get().context["chart_data"]["chats"]
        self.assertEqual({label: values[-1] for label, values in chats.items()},
                         {"FAQ answer": 1, "FAQ, unsure": 1, "AI model": 2, "Blocked": 1})

    def test_recent_questions_hide_blocked_text(self):
        response = self.get()
        recent = response.context["recent_chats"]
        self.assertEqual(len(recent), 6)
        self.assertEqual([c["message"] for c in recent if c["type"] == "BLOCKED"], [""])
        self.assertNotContains(response, "something abusive")

    def test_chat_log_link_only_for_settings_users(self):
        self.assertIsNotNone(self.get().context["chat_log_url"])
        self.assertIsNone(self.get(self.full_timer).context["chat_log_url"])

    def test_recent_questions_show_formatted_answer(self):
        from chatbot.models import ChatbotQuery
        ChatbotQuery.objects.create(source="public_swim", message="Is the pool open?", response_type="GPT",
                                    response="**Yes**, open till 9.\n\n- Lane swim<script>alert(1)</script>")
        response = self.get()
        self.assertContains(response, "<strong>Yes</strong>, open till 9.")
        self.assertContains(response, "<li>Lane swim")
        self.assertNotContains(response, "<script>alert")

    def test_chat_log_admin_shows_formatted_answer(self):
        from chatbot.models import ChatbotQuery
        chat = ChatbotQuery.objects.create(source="public_swim", message="Price?", response_type="GPT",
                                           response="It costs **€8**.")
        self.client.force_login(User.objects.filter(is_superuser=True).first()
                                or User.objects.create_superuser(email="root@tcsp.ie", password="pw"))
        change = self.client.get(reverse("settings:chatbot_chatbotquery_change", args=[chat.pk]))
        self.assertContains(change, "<strong>€8</strong>")
        changelist = self.client.get(reverse("settings:chatbot_chatbotquery_changelist"))
        self.assertContains(changelist, "It costs €8.")
        self.assertNotContains(changelist, "**€8**")


class ChatTopicTests(TestCase):
    """Sorting AI chat questions into topics for the dashboard."""

    def test_topics_by_keyword(self):
        from finances.views import _chat_topic
        cases = {
            "How much is public swim": "Prices & discounts",
            "is there a student rate": "Prices & discounts",
            "When are master classes on": "Masters, aqua & other classes",
            "Do I need a swim hat": "Pool, facilities & what to bring",
            "How do I rebook?": "Booking & changes",
            "what's the difference between beginner 1 and beginner 2": "Lesson levels & ages",
            "When is the next lane swim?": "Swim times & opening",
            "Hello": None,
        }
        for message, topic in cases.items():
            with self.subTest(message=message):
                self.assertEqual(_chat_topic(message), topic)

    def test_keywords_match_word_starts_only(self):
        from finances.views import _chat_topic
        # "page" must not count as "age", nor "separate" as "rate".
        self.assertIsNone(_chat_topic("separate page"))

    def test_summary_top_three(self):
        from chatbot.models import ChatbotQuery
        from finances.views import _chat_summary
        messages = (["How much is it"] * 3 + ["How do I book"] * 2 + ["Are there lockers"] * 2
                    + ["What time today"] + ["Hi"] * 2)
        for message in messages:
            ChatbotQuery.objects.create(source="public_swim", message=message, response_type="FAQ")
        ChatbotQuery.objects.create(source="public_swim", message="how much abuse", response_type="BLOCKED")
        summary = _chat_summary(ChatbotQuery.objects.all())
        self.assertEqual(summary["total"], 11)
        self.assertEqual(summary["faq_pct"], 91)  # 10 of 11; the blocked one is not an FAQ answer
        # Blocked messages are not sorted into topics.
        self.assertEqual([(t["name"], t["count"]) for t in summary["top"]],
                         [("Prices & discounts", 3), ("Booking & changes", 2),
                          ("Pool, facilities & what to bring", 2)])
        self.assertEqual([t["bar"] for t in summary["top"]], [100, 67, 67])
        self.assertEqual(summary["unsorted_pct"], 20)

    def test_no_questions_no_summary(self):
        from chatbot.models import ChatbotQuery
        from finances.views import _chat_summary
        self.assertIsNone(_chat_summary(ChatbotQuery.objects.all()))


class CheckoutFunnelTests(TestCase):
    """The live dashboard's "Checkouts finished" dial: families who reached the
    payment page this week, whether they paid, and how many needed another try."""

    @classmethod
    def setUpTestData(cls):
        from lessons_orders.models import Order as LessonOrder
        from swims_orders.models import Order as SwimOrder

        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])

        def customer(name):
            return User.objects.create_user(email=f"{name}@example.com", password="pw", first_name=name)

        # Paid first time.
        SwimOrder.objects.create(user=customer("paid"), paid=True, amount="8.00")
        # Unpaid, then paid on a second try: one finished checkout, and a retry.
        retry = customer("retry")
        LessonOrder.objects.create(user=retry, amount="90.00")
        LessonOrder.objects.create(user=retry, paid=True, amount="90.00")
        # Two families who reached the payment page and never paid, one after two goes.
        SwimOrder.objects.create(user=customer("left"), amount="8.00")
        twice = customer("twice")
        SwimOrder.objects.create(user=twice, amount="8.00")
        SwimOrder.objects.create(user=twice, amount="8.00")
        # Not counted: a fully couponed order never reaches BOIPA, staff book for customers,
        # and last week's checkouts are outside this week.
        LessonOrder.objects.create(user=customer("free"), paid=True, amount="0.00")
        SwimOrder.objects.create(user=cls.manager, amount="8.00")
        old = SwimOrder.objects.create(user=customer("old"), amount="8.00")
        SwimOrder.objects.filter(pk=old.pk).update(created=timezone.now() - timedelta(days=8))

    def test_funnel_counts_families_not_orders(self):
        from finances.views import _activity_periods, _checkout_funnel
        _, _, (_, start, end) = _activity_periods()
        self.assertEqual(_checkout_funnel(start, end),
                         {"started": 4, "finished": 2, "retried": 1, "left": 2})

    def test_dial_is_on_the_live_dashboard_only(self):
        self.client.force_login(self.manager)
        dials = {d["title"]: d for d in self.client.get(reverse("finance:dashboard")).context["dials"]}
        dial = dials["Checkouts finished this week"]
        self.assertEqual((dial["value"], dial["max"], dial["pct"]), (2, 4, 50))
        self.assertEqual(dial["caption"], "families who reached payment · 1 needed more than one try · 2 left")
        strip = self.client.get(reverse("operations:index")).context["dial_strip"]
        self.assertNotIn("Checkouts finished this week", [d["title"] for d in strip])


class WhatsOnTodayTests(TestCase):
    """The brief "What's on today" on the staff home, Operations home and live dashboard."""

    @classmethod
    def setUpTestData(cls):
        from datetime import time

        from instructors.models import InstructorAssignment
        from schools.models import ScoCategory, ScoLessons, ScoProgram, ScoSchool
        from schools_bookings.models import ScoEnrollment, ScoTerm
        from swims.models import PriceVariant, PublicSwimCategory, PublicSwimProduct
        from swims_orders.models import Order as SwimOrder, OrderItem as SwimOrderItem

        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        guardian = User.objects.create_user(email="parent@example.com", password="pw", first_name="P")
        instructor = User.objects.create_user(email="teacher@tcsp.ie", password="pw", first_name="T")

        today = timezone.localdate()
        cls.weekday = today.weekday()
        other_day = (cls.weekday + 1) % 7
        kids = [Swimling.objects.create(guardian=guardian, first_name=f"Kid{i}", last_name="T") for i in range(4)]

        swims = PublicSwimCategory.objects.create(name="Lane Swim", slug="lane-swim")
        session = PublicSwimProduct.objects.create(category=swims, day_of_week=cls.weekday, num_places=20,
                                                   start_time=time(7), end_time=time(8), available=True)
        PublicSwimProduct.objects.create(category=swims, day_of_week=other_day, num_places=50,
                                         start_time=time(9), end_time=time(10), available=True)
        variant = PriceVariant.objects.create(product=session, variant="Adult", price=8)
        order = SwimOrder.objects.create(user=guardian, product=session, booking=today, amount="16.00", paid=True)
        SwimOrderItem.objects.create(order=order, variant=variant, quantity=2)

        term = Term.objects.create(start_date=today - timedelta(days=10), end_date=today + timedelta(days=50))
        category = Category.objects.create(name="Beginners 1", program=Program.objects.create(name="P"))
        early = Product.objects.create(category=category, day_of_week=cls.weekday, num_places=5, active=True,
                                       start_time=time(16), end_time=time(16, 30))
        late = Product.objects.create(category=category, day_of_week=cls.weekday, num_places=5, active=True,
                                      start_time=time(18), end_time=time(18, 45))
        tomorrow = Product.objects.create(category=category, day_of_week=other_day, num_places=5, active=True,
                                          start_time=time(16), end_time=time(16, 30))
        for kid in kids[:3]:
            LessonEnrollment.objects.create(lesson=early, swimling=kid, term=term)
        LessonEnrollment.objects.create(lesson=late, swimling=kids[3], term=term)
        LessonEnrollment.objects.create(lesson=tomorrow, swimling=kids[0], term=term)
        InstructorAssignment.objects.create(instructor=instructor, lesson=early, term=term)

        school = ScoSchool.objects.create(name="St Mary's", sco_role_num="12345A")
        sco_category = ScoCategory.objects.create(name="Year 3", program=ScoProgram.objects.create(name="S"))
        sco_term = ScoTerm.objects.create(start_date=today - timedelta(days=5), end_date=today + timedelta(days=30),
                                          booking_start_date=today - timedelta(days=20),
                                          booking_end_date=today - timedelta(days=6), school=school)
        sco_lesson = ScoLessons.objects.create(category=sco_category, school=school, day_of_week=cls.weekday,
                                               start_time=time(9, 30), end_time=time(10, 30), num_places=30, active=True)
        for kid in kids[:2]:
            ScoEnrollment.objects.create(lesson=sco_lesson, swimling=kid, term=sco_term)

    def whats_on(self):
        from finances.views import _whats_on
        return _whats_on(timezone.localdate())

    def test_todays_swims_lessons_and_schools(self):
        from datetime import time
        on = self.whats_on()
        self.assertEqual([(s["start"], s["booked"], s["places"]) for s in on["swims"]], [(time(7), 2, 20)])
        lessons = on["lessons"]
        # Tomorrow's class is left out; the 18:00 class has nobody teaching it.
        self.assertEqual((lessons["classes"], lessons["swimmers"]), (2, 4))
        self.assertEqual([(u["start"], u["name"], u["swimmers"]) for u in lessons["unstaffed"]],
                         [(time(18), "Beginners 1", 1)])
        self.assertEqual((lessons["start"], lessons["end"]), (time(16), time(18, 45)))
        self.assertTrue(lessons["url"].endswith(f"?day={self.weekday}"))
        self.assertEqual([(s["name"], s["swimmers"]) for s in on["schools"]], [("St Mary's", 2)])
        self.assertFalse(on["empty"])

    def test_unstaffed_classes_for_the_week_skip_closed_days(self):
        from datetime import time

        from finances.views import _unstaffed_week
        from timetable.models import CalendarEvent

        today = timezone.localdate()
        week = _unstaffed_week(today)
        # Today's 18:00 class and tomorrow's 16:00 class have nobody teaching them.
        self.assertEqual([(c["day"], c["start"], c["swimmers"]) for c in week],
                         [(today, time(18), 1), (today + timedelta(days=1), time(16), 1)])
        CalendarEvent.objects.create(title="Shut", category="closure", affects="lessons",
                                     start_date=today + timedelta(days=1))
        self.assertEqual([c["day"] for c in _unstaffed_week(today)], [today])

    def test_schools_dial_counts_places_in_running_school_terms(self):
        from finances.views import _live_dials

        dial = _live_dials(timezone.localdate())["schools"]
        self.assertEqual((dial["value"], dial["max"]), (2, 30))

    def test_no_school_term_hides_the_schools_dial(self):
        from finances.views import _live_dials
        from schools_bookings.models import ScoTerm

        ScoTerm.objects.all().delete()
        self.assertIsNone(_live_dials(timezone.localdate())["schools"])

    def test_no_term_running(self):
        Term.objects.all().delete()
        on = self.whats_on()
        self.assertIsNone(on["lessons"])
        self.assertTrue(on["no_term"])

    def test_shown_on_all_three_pages(self):
        self.client.force_login(self.manager)
        for url in (reverse("dashboard:dashboard_home"), reverse("operations:index"), reverse("finance:dashboard")):
            response = self.client.get(url)
            self.assertContains(response, "What’s on today")
            self.assertContains(response, "1 with no instructor")
            self.assertContains(response, "St Mary&#x27;s")



class PeopleTilesTests(TestCase):
    """The live dashboard's counts of managers and other staff active, and of new
    customers who have gone on to add a swimmer."""

    @classmethod
    def setUpTestData(cls):
        from users.models import ActiveDay

        def staff(email, manager=False):
            user = User.objects.create_user(email=email, password="pw", first_name="S")
            user.is_staff = True
            user.save(update_fields=["is_staff"])
            if manager:
                user.groups.add(Group.objects.get_or_create(name="Manager")[0])
            return user

        cls.manager = staff("manager@tcsp.ie", manager=True)
        today = timezone.localdate()
        ActiveDay.objects.create(user=staff("manager2@tcsp.ie", manager=True), date=today)
        ActiveDay.objects.create(user=staff("desk@tcsp.ie"), date=today)
        ActiveDay.objects.create(user=staff("old@tcsp.ie"), date=today - timedelta(days=8))

        guardian = User.objects.create_user(email="parent@example.com", password="pw", first_name="P")
        Swimling.objects.create(guardian=guardian, first_name="Kid1", last_name="T")
        Swimling.objects.create(guardian=guardian, first_name="Kid2", last_name="T")
        User.objects.create_user(email="browser@example.com", password="pw", first_name="B")

    def tiles(self):
        self.client.force_login(self.manager)  # itself marks the manager active today
        response = self.client.get(reverse("finance:dashboard"))
        return {t["label"]: (t["today"], t["week"]) for t in response.context["tiles"]}

    def test_managers_and_other_staff_counted_apart(self):
        tiles = self.tiles()
        self.assertEqual(tiles["Managers active"][0], 2)
        self.assertEqual(tiles["Other staff active"][0], 1)
        self.assertNotIn("Staff logged in", tiles)

    def test_new_guardians_are_new_customers_with_a_swimmer(self):
        tiles = self.tiles()
        self.assertEqual(tiles["New customers"][0], 2)
        # Two swimmers on one account is still one guardian.
        self.assertEqual(tiles["New guardians"][0], 1)


class ChatRatingsDashboardTests(TestCase):
    """The live dashboard's "Answer ratings" card."""

    @classmethod
    def setUpTestData(cls):
        from chatbot.models import ChatbotQuery

        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])

        def chat(kind, rating, message="Q", days_ago=0):
            ChatbotQuery.objects.create(source="public_swim", message=message, response="<p>An answer</p>",
                                        response_type=kind, rating=rating,
                                        rated_at=None if rating is None else timezone.now() - timedelta(days=days_ago))

        chat("FAQ", 1)
        chat("FAQ_HEDGED", -1, message="Is the pool 50 metres?")
        chat("GPT", 1)
        chat("GPT", 1)
        chat("GPT", None)  # not rated
        chat("GPT", -1, message="An old complaint", days_ago=40)  # outside the 30 days

    def test_ratings_split_by_where_the_answer_came_from(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:dashboard"))
        ratings = response.context["chat_ratings"]
        self.assertEqual(ratings["all"], {"helpful": 3, "unhelpful": 1, "pct": 75})
        # The running total includes the complaint from before the 30 days.
        self.assertEqual(ratings["lifetime"], {"helpful": 3, "unhelpful": 2, "pct": 60})
        self.assertContains(response, "All time:")
        self.assertEqual(ratings["faq"], {"helpful": 1, "unhelpful": 1, "pct": 50})
        self.assertEqual(ratings["ai"], {"helpful": 2, "unhelpful": 0, "pct": 100})
        self.assertEqual([c["message"] for c in ratings["unhelpful"]], ["Is the pool 50 metres?"])
        self.assertContains(response, "Latest marked not helpful")

    def test_lifetime_total_shows_in_a_quiet_month(self):
        from chatbot.models import ChatbotQuery
        ChatbotQuery.objects.filter(rating__isnull=False).update(rated_at=timezone.now() - timedelta(days=60))
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:dashboard"))
        ratings = response.context["chat_ratings"]
        self.assertEqual(ratings["lifetime"], {"helpful": 3, "unhelpful": 2, "pct": 60})
        self.assertEqual(ratings["all"], {"helpful": 0, "unhelpful": 0, "pct": None})

    def test_card_says_when_nothing_is_rated(self):
        from chatbot.models import ChatbotQuery
        ChatbotQuery.objects.update(rating=None, rated_at=None)
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:dashboard"))
        self.assertIsNone(response.context["chat_ratings"])
        self.assertContains(response, "No answers rated yet")


class GoogleReviewsTests(TestCase):
    """The Live Dashboard's Google reviews section (finances.google_reviews)."""

    PLACE = {
        "rating": 4.6,
        "userRatingCount": 120,
        "googleMapsUri": "https://maps.google.com/?cid=1",
    }

    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])

    def setUp(self):
        from unittest import mock
        patcher = mock.patch("finances.google_reviews.requests.get")
        self.get = patcher.start()
        self.addCleanup(patcher.stop)
        self.get.return_value.json.return_value = self.PLACE
        self.get.return_value.raise_for_status.return_value = None
        self.client.force_login(self.manager)

    def page(self):
        return self.client.get(reverse("finance:dashboard"))

    def snapshot(self, count, hours_ago):
        from finances.models import GoogleReviewSnapshot
        snap = GoogleReviewSnapshot.objects.create(review_count=count, rating=Decimal("4.5"))
        GoogleReviewSnapshot.objects.filter(pk=snap.pk).update(
            fetched_at=timezone.now() - timedelta(hours=hours_ago))
        return snap

    def test_hidden_until_set_up(self):
        with self.settings(GOOGLE_PLACES_API_KEY="", GOOGLE_PLACE_ID=""):
            response = self.page()
        self.assertNotContains(response, "Google reviews")
        self.get.assert_not_called()

    def test_fetches_and_shows_the_rating_and_a_link_to_the_reviews(self):
        with self.settings(GOOGLE_PLACES_API_KEY="k", GOOGLE_PLACE_ID="p"):
            response = self.page()
        self.assertContains(response, "Google reviews")
        self.assertContains(response, "4.6<span class=\"dash-stars\">★")
        self.assertContains(response, "https://maps.google.com/?cid=1")
        headers = self.get.call_args.kwargs["headers"]
        self.assertEqual(headers["X-Goog-Api-Key"], "k")
        # Review text is never asked for: Google only gives its five "most relevant",
        # often years old, and asking for them costs more.
        self.assertEqual(headers["X-Goog-FieldMask"], "rating,userRatingCount,googleMapsUri")
        self.assertContains(response, "Sort → Newest")

    def test_a_recent_snapshot_is_not_fetched_again(self):
        self.snapshot(100, hours_ago=1)
        with self.settings(GOOGLE_PLACES_API_KEY="k", GOOGLE_PLACE_ID="p"):
            response = self.page()
        self.get.assert_not_called()
        self.assertContains(response, "4.5<span class=\"dash-stars\">★")

    def test_google_down_falls_back_to_the_last_snapshot(self):
        import requests
        self.snapshot(100, hours_ago=10)
        self.get.side_effect = requests.Timeout("slow")
        with self.settings(GOOGLE_PLACES_API_KEY="k", GOOGLE_PLACE_ID="p"), \
                self.assertLogs("finances", "ERROR"):
            response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "4.5<span class=\"dash-stars\">★")

    def test_google_down_with_no_snapshot_hides_the_section(self):
        import requests
        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("403")
        with self.settings(GOOGLE_PLACES_API_KEY="k", GOOGLE_PLACE_ID="p"), \
                self.assertLogs("finances", "ERROR"):
            response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Google reviews")

    def test_new_reviews_count_the_rise_and_never_go_negative(self):
        from finances import google_reviews
        now = timezone.now()
        self.snapshot(100, hours_ago=24 * 9)
        self.snapshot(103, hours_ago=1)
        week = ("Week", now - timedelta(days=7), now + timedelta(hours=1))
        no_history = ("Old", now - timedelta(days=30), now)
        self.assertEqual(google_reviews.new_review_counts([week, no_history]), [3, 0])
        self.snapshot(98, hours_ago=0)
        self.assertEqual(google_reviews.new_review_counts([week]), [0])


class GoogleLatestReviewsTests(TestCase):
    """The latest reviews on the Google card, from the Business Profile API."""

    PLACE = {"rating": 4.5, "userRatingCount": 208, "googleMapsUri": "https://maps.google.com/?cid=1"}
    GBP = dict(GOOGLE_PLACES_API_KEY="k", GOOGLE_PLACE_ID="p", GBP_CLIENT_ID="cid",
               GBP_CLIENT_SECRET="sec", GBP_REFRESH_TOKEN="rt", GBP_ACCOUNT_ID="111",
               GBP_LOCATION_ID="222")
    REVIEWS = {"reviews": [
        {"reviewer": {"displayName": "Sarah O'Brien"}, "starRating": "FIVE",
         "createTime": "2026-11-09T10:00:00Z", "comment": "Lovely lessons",
         "reviewReply": {"comment": "Thanks!"}},
        {"reviewer": {"displayName": "A Google User", "isAnonymous": True}, "starRating": "THREE",
         "createTime": "2026-10-17T10:00:00Z",
         "comment": "(Translated by Google) Cold water\n\n(Original)\nUisce fuar"},
        {"reviewer": {"displayName": "Tom"}, "starRating": "FOUR", "createTime": "2026-09-01T10:00:00Z"},
    ]}

    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])

    def setUp(self):
        from unittest import mock
        get = mock.patch("finances.google_reviews.requests.get")
        post = mock.patch("finances.google_reviews.requests.post")
        self.get, self.post = get.start(), post.start()
        self.addCleanup(get.stop)
        self.addCleanup(post.stop)
        self.post.return_value.json.return_value = {"access_token": "at"}

        def fake_get(url, **kwargs):
            response = mock.Mock()
            response.json.return_value = self.REVIEWS if "mybusiness" in url else self.PLACE
            return response
        self.get.side_effect = fake_get
        self.client.force_login(self.manager)

    def page(self):
        with self.settings(**self.GBP):
            return self.client.get(reverse("finance:dashboard"))

    def test_shows_the_latest_three_with_first_names_only(self):
        response = self.page()
        self.assertContains(response, "Latest Google reviews")
        self.assertContains(response, "<strong>Sarah</strong>", html=False)
        self.assertNotContains(response, "O&#x27;Brien")
        self.assertContains(response, "<strong>A Google user</strong>", html=False)
        self.assertContains(response, "Cold water")
        self.assertNotContains(response, "Uisce fuar")
        self.assertContains(response, "9 Nov 2026")
        self.assertContains(response, "Stars only, no text.")
        self.assertContains(response, "Not replied to", count=2)
        self.assertNotContains(response, "Sort → Newest")

        reviews_call = [c for c in self.get.call_args_list if "mybusiness" in c.args[0]][0]
        self.assertIn("accounts/111/locations/222/reviews", reviews_call.args[0])
        self.assertEqual(reviews_call.kwargs["params"], {"pageSize": 3, "orderBy": "updateTime desc"})
        self.assertEqual(reviews_call.kwargs["headers"]["Authorization"], "Bearer at")
        self.assertEqual(self.post.call_args.kwargs["data"]["refresh_token"], "rt")

    def test_only_the_first_name_is_stored(self):
        from finances.models import GoogleReviewSnapshot
        self.page()
        stored = GoogleReviewSnapshot.objects.first().latest_reviews
        self.assertEqual([r["first_name"] for r in stored], ["Sarah", "", "Tom"])
        self.assertNotIn("O'Brien", str(stored))

    def test_business_profile_down_keeps_the_last_reviews(self):
        import requests
        from finances.models import GoogleReviewSnapshot
        old = GoogleReviewSnapshot.objects.create(review_count=200, latest_reviews=[
            {"first_name": "Ann", "stars": 4, "date": "2026-08-01", "text": "Good", "replied": True}])
        GoogleReviewSnapshot.objects.filter(pk=old.pk).update(fetched_at=timezone.now() - timedelta(hours=10))
        self.post.return_value.raise_for_status.side_effect = requests.HTTPError("400 invalid_grant")
        with self.assertLogs("finances", "ERROR"):
            response = self.page()
        self.assertContains(response, "208 reviews")  # the rating still refreshed
        self.assertContains(response, "<strong>Ann</strong>", html=False)

    def test_without_business_profile_settings_the_card_is_as_before(self):
        with self.settings(**{**self.GBP, "GBP_REFRESH_TOKEN": ""}):
            response = self.client.get(reverse("finance:dashboard"))
        self.post.assert_not_called()
        self.assertNotContains(response, "Latest reviews")
        self.assertContains(response, "Sort → Newest")


class GooglePerformanceTests(TestCase):
    """How people find the pool on Google (finances.google_performance)."""

    GBP = GoogleLatestReviewsTests.GBP

    @staticmethod
    def day(d, value):
        return {"date": {"year": d.year, "month": d.month, "day": d.day}, "value": str(value)}

    def daily(self, through):
        """56 days of figures up to `through`: 10 views a day, then 20 a day in the last 28."""
        points = {m: [] for m in ["BUSINESS_IMPRESSIONS_MOBILE_MAPS", "WEBSITE_CLICKS", "CALL_CLICKS"]}
        for i in range(56):
            d = through - timedelta(days=i)
            recent = i < 28
            points["BUSINESS_IMPRESSIONS_MOBILE_MAPS"].append(self.day(d, 20 if recent else 10))
            points["WEBSITE_CLICKS"].append(self.day(d, 1))
            points["CALL_CLICKS"].append(self.day(d, 0 if recent else 1))
        series = [{"dailyMetric": m, "timeSeries": {"datedValues": v + [{"date": {"year": 2026, "month": 11, "day": 17}}]}}
                  for m, v in points.items()]
        return {"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": series}]}

    KEYWORDS = {"searchKeywordsCounts": [
        {"searchKeyword": "pool", "insightsValue": {"value": "59"}},
        {"searchKeyword": "aqua aerobics dublin", "insightsValue": {"threshold": "15"}},
        {"searchKeyword": "templeogue college swimming pool, templeville road", "insightsValue": {"value": "220"}},
        {"searchKeyword": "templeogue college swimming pool templeville rd", "insightsValue": {"value": "22"}},
        {"searchKeyword": "templeogue college swimming pool dublin 6w", "insightsValue": {"threshold": "15"}},
        {"searchKeyword": "swimming pool", "insightsValue": {"value": "290"}},
    ]}

    def setUp(self):
        from unittest import mock
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        get = mock.patch("finances.google_performance.requests.get")
        post = mock.patch("finances.google_reviews.requests.post")
        self.get, self.post = get.start(), post.start()
        self.addCleanup(get.stop)
        self.addCleanup(post.stop)
        self.post.return_value.json.return_value = {"access_token": "at"}
        self.through = date(2026, 11, 14)

        def fake_get(url, **kwargs):
            response = mock.Mock()
            # requests.get is one function, so this also answers the reviews card's calls.
            if "places.googleapis" in url:
                response.json.return_value = GoogleReviewsTests.PLACE
            elif "mybusiness.googleapis" in url:
                response.json.return_value = {"reviews": []}
            else:
                response.json.return_value = self.KEYWORDS if "searchkeywords" in url else self.daily(self.through)
            return response
        self.get.side_effect = fake_get

    def summary(self):
        from finances import google_performance
        with self.settings(**self.GBP):
            return google_performance.summary()

    def test_compares_the_last_28_days_google_has_with_the_28_before(self):
        perf = self.summary()
        self.assertEqual(perf["through"], self.through)  # the empty 17 Nov point is ignored
        self.assertEqual(perf["from"], self.through - timedelta(days=27))
        figures = {f["label"]: f for f in perf["figures"]}
        views = figures["Views of the listing"]
        self.assertEqual((views["now"], views["before"], views["change"]), (560, 280, 100))
        self.assertIn("Search or Google Maps", views["info"])  # the "i" pop-up
        self.assertEqual(figures["Website clicks"]["change"], 0)
        self.assertEqual(figures["Calls"]["change"], -100)
        self.assertIsNone(figures["Directions"]["change"])  # nothing before: no percentage

    def test_searches_group_the_pool_by_name_and_put_exact_counts_first(self):
        searches = self.summary()["searches"]
        self.assertEqual([(s["term"], s["count"], s["under"]) for s in searches], [
            ("swimming pool", 290, False),
            ("The pool by name or address", 242, False),
            ("pool", 59, False),
            ("aqua aerobics dublin", 15, True),
        ])

    def test_cached_so_google_is_asked_at_most_twice_a_day(self):
        self.summary()
        calls = self.get.call_count
        self.summary()
        self.assertEqual(self.get.call_count, calls)

    def test_google_down_shows_the_last_good_figures(self):
        import requests
        from django.core.cache import cache
        from finances import google_performance
        first = self.summary()
        cache.delete(google_performance.CACHE_KEY)  # as if 12 hours had passed
        self.get.side_effect = requests.Timeout("slow")
        with self.assertLogs("finances", "ERROR"):
            self.assertEqual(self.summary(), first)

    def test_not_set_up_asks_google_nothing(self):
        from finances import google_performance
        self.assertIsNone(google_performance.summary())  # GBP_* are blank under test
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_shown_on_the_dashboard(self):
        manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        manager.is_staff = True
        manager.save(update_fields=["is_staff"])
        manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        self.client.force_login(manager)
        with self.settings(**self.GBP):
            response = self.client.get(reverse("finance:dashboard"))
        self.assertContains(response, "How people find us on Google")
        self.assertContains(response, "The pool by name or address")
        self.assertContains(response, "under 15")
        self.assertContains(response, "▲ 100%")


class DashboardOpensTests(TestCase):
    """The Live Dashboard counts how often, and by whom, it is opened."""

    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(email="esther@tcsp.ie", password="pw", first_name="Esther")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        cls.other = User.objects.create_user(email="brian@tcsp.ie", password="pw", first_name="")
        cls.other.is_staff = True
        cls.other.save(update_fields=["is_staff"])

    def open_dashboard(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:dashboard"))
        return {t["label"]: t for t in response.context["tiles"]}

    def test_each_open_counts_and_says_who(self):
        from finances.models import DashboardOpen
        today = timezone.localdate()
        DashboardOpen.objects.create(user=self.other, date=today - timedelta(days=today.weekday()), count=1)
        DashboardOpen.objects.create(user=self.other, date=today - timedelta(days=30), count=9)  # long ago
        self.open_dashboard()
        tile = self.open_dashboard()["Live Dashboard opens"]
        self.assertEqual(DashboardOpen.objects.get(user=self.manager, date=today).count, 2)
        self.assertEqual(tile["today"], 2 + (1 if today.weekday() == 0 else 0))
        self.assertEqual(tile["week"], 3)
        # Most opens first; no first name falls back to the start of the email.
        self.assertEqual(tile["hint"], "This week: Esther 2 · brian 1")
        first = today - timedelta(days=30)
        self.assertEqual(tile["info"], f"Counted from {first.day} {first:%B %Y}; earlier opens weren't recorded. "
                                       "Every load of this page counts, refreshes included.")

    def test_in_the_admin_section(self):
        from finances.views import DASHBOARD_SECTIONS
        admin = next(s for s in DASHBOARD_SECTIONS if s[0] == "admin")
        self.assertIn("Live Dashboard opens", admin[3])

    def test_a_post_or_a_hijacked_session_is_not_counted(self):
        from unittest import mock
        from finances.models import DashboardOpen
        from finances.views import _count_dashboard_open
        request = mock.Mock(method="POST", user=self.manager)
        _count_dashboard_open(request, timezone.localdate())
        request = mock.Mock(method="GET", user=self.manager)
        request.user.is_hijacked = True
        _count_dashboard_open(request, timezone.localdate())
        self.assertFalse(DashboardOpen.objects.exists())


@override_settings(MAILCHIMP_API_KEY="key-us1", MAILCHIMP_LIST_ID="list")
class NewsletterDashboardTests(TestCase):
    """The Live Dashboard's Newsletter section (finances.mailchimp_stats)."""

    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(email="manager@tcsp.ie", password="pw", first_name="M")
        cls.manager.is_staff = True
        cls.manager.save(update_fields=["is_staff"])
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])

    def setUp(self):
        from unittest import mock
        from django.core.cache import cache
        cache.clear()
        patcher = mock.patch("mailchimp.client.get_mailchimp_client")
        self.client_factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)
        api = self.client_factory.return_value
        api.lists.get_list.return_value = {"stats": {
            "member_count": 7236, "cleaned_count": 638, "open_rate": 56.9, "click_rate": 6.6,
            "campaign_last_sent": "2026-11-19T09:07:58+00:00"}}
        api.lists.get_list_members_info.side_effect = [{"total_items": 16}, {"total_items": 23}]
        api.campaigns.list.return_value = {"campaigns": [{
            "settings": {"subject_line": "Rebooking is now open"}, "send_time": "2026-11-16T07:00:00+00:00",
            "emails_sent": 818, "report_summary": {"open_rate": 0.803, "click_rate": 0.445},
            "long_archive_url": "https://mailchi.mp/x"}]}
        self.client.force_login(self.manager)

    def page(self):
        return self.client.get(reverse("finance:dashboard"))

    def test_shows_audience_and_recent_emails(self):
        User.objects.create_user(email="yes@example.com", password="x", first_name="Y", marketing_opt_in=True)
        response = self.page()
        self.assertContains(response, 'id="dash-newsletter"')
        self.assertContains(response, "7,236")
        self.assertContains(response, "Rebooking is now open")
        self.assertContains(response, "opened 80% · clicked 44%")
        self.assertContains(response, "1 customer ticked")

    def test_sits_just_above_finance_on_the_page_and_in_the_links(self):
        response = self.page()
        html = response.content.decode()
        self.assertLess(html.index('id="dash-newsletter"'), html.index('id="dash-finance"'))
        keys = list(response.context["sections"])
        self.assertEqual(keys.index("newsletter") + 1, keys.index("finance"))

    def test_asks_mailchimp_once_then_uses_the_cache(self):
        self.page()
        self.page()
        self.assertEqual(self.client_factory.return_value.lists.get_list.call_count, 1)

    def test_mailchimp_down_shows_last_good_figures_or_nothing(self):
        from django.core.cache import cache
        from finances import mailchimp_stats
        self.client_factory.return_value.lists.get_list.side_effect = Exception("down")
        response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="dash-newsletter"')

        cache.set(mailchimp_stats.LAST_GOOD_KEY, {"fetched_at": timezone.now(), "days": 30, "figures": [],
                                                  "last_sent": None, "campaigns": []}, None)
        self.assertContains(self.page(), 'id="dash-newsletter"')

    @override_settings(MAILCHIMP_API_KEY="")
    def test_hidden_when_not_set_up(self):
        self.assertNotContains(self.page(), 'id="dash-newsletter"')
        self.client_factory.assert_not_called()
