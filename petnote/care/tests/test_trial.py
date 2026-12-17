"""Anonymous trials: synthetic rooms, limits, isolation, ending and expiry."""
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from care import services
from care.models import (
    Activity,
    ActivityRevision,
    Membership,
    Room,
    RoutineRun,
    TrialAccount,
)
from care.services.products import validate_inventory
from care.trial import clone, lifecycle, template
from deploy.source_files import application_files

from .test_functional import CareCase


class TrialCase(CareCase):
    def begin(self, client=None, token=None):
        client = client or Client()
        client.get(reverse("home"))
        response = client.post(reverse("trial_start"), {"token": token or str(uuid.uuid4())})
        self.assertRedirects(response, reverse("home") + "#spaces", fetch_redirect_response=False)
        user = get_user_model().objects.get(pk=client.session["_auth_user_id"])
        return client, user

    def rooms(self, user):
        return Room.objects.filter(owner=user).order_by("name")


class TrialDataTests(TrialCase):
    def test_trial_gets_three_independent_pets_with_a_month_of_consistent_care(self):
        _, user = self.begin()
        trial = user.trial
        self.assertRegex(trial.label, r"^Guest-\d{6}$")
        self.assertEqual(trial.expires_at - trial.created_at, timedelta(hours=24))
        self.assertFalse(user.has_usable_password())
        rooms = list(self.rooms(user))
        self.assertEqual({(r.name, r.species) for r in rooms}, {("강아지", "dog"), ("고양이", "cat"), ("앵무새", "bird")})
        now = timezone.now()
        today = services.local_date(rooms[0])
        for room in rooms:
            with self.subTest(room=room.name):
                owner = room.members.get(role="owner")
                self.assertEqual((owner.user, owner.display_name), (user, trial.label))
                guests = room.members.filter(user__isnull=True)
                self.assertEqual(guests.count(), 2)
                self.assertTrue(set(map(str, guests.values_list("pk", flat=True))) <= set(trial.virtual_members))
                done = Activity.objects.filter(room=room).exclude(status="planned")
                self.assertGreater(done.count(), 200)
                self.assertFalse(done.filter(occurred_at__gt=now).exists())
                self.assertFalse(done.filter(ended_at__gt=now).exists())
                days = {timezone.localtime(a).date() for a in done.values_list("occurred_at", flat=True)}
                last = today - timedelta(days=1) if today.isoformat() == '2026-12-18' else today
                self.assertEqual(min(days), last - timedelta(days=template.DAYS - 1))
                self.assertGreater(done.exclude(author=owner).count(), 20)
                self.assertEqual(ActivityRevision.objects.filter(activity__room=room).count(),
                                 Activity.objects.filter(room=room).count() if clone.COPY_CREATION_REVISIONS else 0)
                self.assertTrue(RoutineRun.objects.filter(item__routine__room=room, date__lt=today).exists())
                validate_inventory(room)

    def test_pages_render_for_the_copied_data(self):
        client, user = self.begin()
        for room in self.rooms(user):
            for name in ("today", "modules", "records", "overview", "routines", "supplies", "members", "room_settings", "preferences", "vet_report"):
                with self.subTest(room=room.name, page=name):
                    self.assertEqual(client.get(reverse(name, args=[room.pk])).status_code, 200)

    def test_trial_preparation_does_not_use_database_and_each_copy_is_isolated(self):
        now = datetime(2026, 12, 17, 21, 30, tzinfo=template.TZ)
        with self.assertNumQueries(0):
            first = clone.prepare_copy("Guest-000101", now=now)
            second = clone.prepare_copy("Guest-000102", now=now)
        user = get_user_model().objects.create_user(username="trial_prepared_one")
        other = get_user_model().objects.create_user(username="trial_prepared_two")
        left = clone.insert_copy(user, first)
        right = clone.insert_copy(other, second)
        self.assertEqual(len(left), 3)
        self.assertEqual(len(right), 3)
        self.assertFalse({room.pk for room in left} & {room.pk for room in right})
        self.assertEqual({room.owner_id for room in left}, {user.pk})
        self.assertEqual({room.owner_id for room in right}, {other.pk})
        self.assertEqual(set(Membership.objects.filter(room__in=left, role="owner")
                             .values_list("display_name", flat=True)), {"Guest-000101"})
        self.assertEqual(set(Membership.objects.filter(room__in=right, role="owner")
                             .values_list("display_name", flat=True)), {"Guest-000102"})

    def test_copy_moves_the_template_to_another_day(self):
        later = datetime(2027, 1, 26, 12, tzinfo=template.TZ)
        user = get_user_model().objects.create_user(username="trial_shift", first_name="Guest-000001")
        rooms = clone.copy_into(user, "Guest-000001", now=later)
        day = timezone.localtime(later).date()
        done = Activity.objects.filter(room__in=rooms).exclude(status="planned")
        latest = max(done.values_list("occurred_at", flat=True))
        self.assertLessEqual(latest, later)
        self.assertEqual(timezone.localtime(latest).date(), day)
        self.assertEqual(min(timezone.localtime(v).date() for v in done.values_list("occurred_at", flat=True)), day - timedelta(days=template.DAYS - 1))
        for room in rooms:
            validate_inventory(room)

    def test_presentation_starts_empty_with_history_through_previous_day(self):
        start = datetime(2026, 12, 18, tzinfo=template.TZ)
        for hour in (0, 12, 23):
            now = start.replace(hour=hour)
            with patch("django.utils.timezone.now", return_value=now):
                client, user = self.begin()
                rooms = self.rooms(user)
                self.assertEqual(rooms.count(), 3)
                for room in rooms:
                    rows = Activity.objects.filter(room=room)
                    self.assertFalse(rows.filter(occurred_at__gte=start).exists())
                    self.assertFalse(rows.filter(ended_at__gte=start).exists())
                    self.assertTrue(rows.filter(occurred_at__gte=start - timedelta(days=1)).exists())
                    self.assertFalse(RoutineRun.objects.filter(item__routine__room=room, date=start.date()).exists())
                    report = client.get(reverse("overview", args=[room.pk])).context["report"]
                    self.assertEqual(report["end"], start.date())
                    for row in report["daily_grid"]["rows"].values():
                        self.assertNotIn(start.date(), row["values"])
                    validate_inventory(room)

    def test_records_later_today_are_left_for_the_open_schedule(self):
        morning = datetime(2026, 12, 19, 7, tzinfo=template.TZ)
        user = get_user_model().objects.create_user(username="trial_morning", first_name="Guest-000002")
        rooms = clone.copy_into(user, "Guest-000002", now=morning)
        day = morning.date()
        today_runs = RoutineRun.objects.filter(item__routine__room__in=rooms, date=day, activity__isnull=False)
        self.assertFalse(today_runs.exists())
        evening = morning.replace(hour=21)
        user2 = get_user_model().objects.create_user(username="trial_evening", first_name="Guest-000003")
        rooms2 = clone.copy_into(user2, "Guest-000003", now=evening)
        self.assertTrue(RoutineRun.objects.filter(item__routine__room__in=rooms2, date=day, activity__isnull=False).exists())

    def test_copied_records_keep_their_history_without_an_extra_timestamp_write(self):
        now = datetime(2026, 12, 17, 21, 30, tzinfo=template.TZ)
        user = get_user_model().objects.create_user(username="trial_timestamps")
        rooms = clone.copy_into(user, "Guest-000004", now=now)
        rows = Activity.objects.filter(room__in=rooms)
        self.assertTrue(rows.filter(status="planned").exists())
        self.assertTrue(rows.exclude(status="planned").exists())
        for row in rows:
            entered = (now - timedelta(days=1, minutes=3) if row.status == "planned"
                       else (row.ended_at or row.occurred_at) + timedelta(minutes=2))
            self.assertEqual((row.created_at, row.updated_at), (entered, entered))

    def test_failed_history_copy_rolls_back_the_trial(self):
        before = (Room.objects.count(), Activity.objects.count(), TrialAccount.objects.count())
        with patch.object(clone, "_insert_activities", side_effect=RuntimeError("copy interrupted")):
            with self.assertRaises(RuntimeError):
                lifecycle.start(uuid.uuid4().hex)
        self.assertEqual((Room.objects.count(), Activity.objects.count(), TrialAccount.objects.count()), before)

    def test_committed_template_matches_what_the_code_builds_now(self):
        base, _, tables = clone.fixture()
        fresh = template.build(base_day=template.base_day({"base_day": base}))
        self.assertEqual(template.counts(fresh), {name: len(rows) for name, rows in tables.items()})
        built = {(row["module"], tuple(sorted(row["payload"]))) for row in
                 next(t for t in fresh["tables"] if t["model"] == "care.activity")["rows"]}
        stored = {(row["module"], tuple(sorted(row["payload"]))) for row in tables["care.activity"]}
        self.assertEqual(built, stored, "Rebuild the template with manage.py build_trial_template")
        self.assertFalse(get_user_model().objects.filter(username__startswith="template_").exists())

    def test_template_is_deployed_with_the_application(self):
        self.assertIn(Path("care/data/trial_template.json.gz"), set(application_files(settings.BASE_DIR)))


class TrialEntryTests(TrialCase):
    def test_cover_offers_trial_and_my_pets_shows_the_trial_account(self):
        page = Client().get(reverse("home"))
        self.assertContains(page, 'data-trial-start')
        self.assertContains(page, ">체험하기</button>")
        client, user = self.begin()
        home = client.get(reverse("home"))
        self.assertContains(home, f"<strong>{user.trial.label}</strong> · 체험용 계정입니다")
        self.assertContains(home, "체험 데이터는 24시간 후 자동 삭제됩니다.")
        self.assertContains(home, ">체험 종료</button>")
        self.assertNotContains(home, ">로그아웃</button>")
        self.assertNotContains(home, "초대로 참여")
        self.assertNotContains(home, "data-trial-start")

    def test_signed_in_cover_is_unchanged(self):
        home = self.client.get(reverse("home"))
        self.assertNotContains(home, "체험용 계정")
        self.assertContains(home, ">로그아웃</button>")

    def test_session_lasts_until_expiry_and_survives_reload(self):
        client, user = self.begin()
        self.assertAlmostEqual(client.session.get_expiry_age(), 24 * 3600, delta=120)
        self.assertEqual(client.get(reverse("today", args=[self.rooms(user)[0].pk])).status_code, 200)
        self.assertEqual(client.get(reverse("home")).status_code, 200)

    def test_a_second_click_sent_before_the_first_answer_reuses_the_trial(self):
        first_tab = Client()
        first_tab.get(reverse("home"))
        browser_secret = first_tab.cookies[settings.CSRF_COOKIE_NAME].value
        token = str(uuid.uuid4())
        first_tab.post(reverse("trial_start"), {"token": token})
        # The same browser's second request carries the same cookie and no session yet.
        second_tab = Client()
        second_tab.cookies[settings.CSRF_COOKIE_NAME] = browser_secret
        second_tab.post(reverse("trial_start"), {"token": token})
        first = first_tab.session["_auth_user_id"]
        second = second_tab.session["_auth_user_id"]
        self.assertEqual(first, second)
        first = get_user_model().objects.get(pk=first)
        self.assertEqual(TrialAccount.objects.count(), 1)
        self.assertEqual(self.rooms(first).count(), 3)

    def test_interrupted_copy_returns_to_the_same_form_without_partial_rooms(self):
        from care.views.trial import ATTEMPT_COOKIE

        visitor = Client()
        token = visitor.get(reverse("home")).cookies[ATTEMPT_COOKIE].value
        original = (get_user_model().objects.count(), Room.objects.count(), Activity.objects.count())
        with patch.object(clone, "_insert_activities", side_effect=OperationalError), self.assertLogs("care.views.trial"):
            failure = visitor.post(reverse("trial_start"), {"token": token}, follow=True)
        self.assertRedirects(failure, reverse("home"))
        self.assertContains(failure, "체험하기를 다시 눌러 주세요.", count=1)
        page = failure.content.decode()
        self.assertLess(page.index("체험하기를 다시 눌러 주세요."), page.index('class="cover-story"'))
        self.assertContains(failure, f'name="token" value="{token}"')
        self.assertEqual(original, (get_user_model().objects.count(), Room.objects.count(), Activity.objects.count()))
        self.assertNotIn("_auth_user_id", visitor.session)
        _, user = self.begin(visitor, token)
        self.assertEqual(self.rooms(user).count(), 3)

    def test_form_reuses_a_pending_start_when_the_redirect_never_arrives(self):
        from care.views.trial import ATTEMPT_COOKIE

        original = Client()
        home = original.get(reverse("home"))
        pending = home.cookies[ATTEMPT_COOKIE]
        self.assertEqual(int(pending["max-age"]), 600)
        self.assertTrue(pending["httponly"])
        self.assertEqual(pending["samesite"], "Lax")
        self.assertContains(home, f'name="token" value="{pending.value}"')
        retry = Client()
        for name in (ATTEMPT_COOKIE, settings.CSRF_COOKIE_NAME):
            retry.cookies[name] = original.cookies[name].value
        first = original.post(reverse("trial_start"), {"token": pending.value})
        self.assertEqual(int(first.cookies[ATTEMPT_COOKIE]["max-age"]), 0)
        second_form = retry.get(reverse("home"))
        self.assertNotIn(ATTEMPT_COOKIE, second_form.cookies)
        self.assertContains(second_form, f'name="token" value="{pending.value}"')
        retry.post(reverse("trial_start"), {"token": pending.value})
        self.assertEqual(original.session["_auth_user_id"], retry.session["_auth_user_id"])
        self.assertEqual(TrialAccount.objects.count(), 1)
        self.assertNotIn(ATTEMPT_COOKIE, retry.get(reverse("home")).cookies)

    def test_retry_when_the_intro_was_open_longer_than_the_start_hint(self):
        from care.views.trial import ATTEMPT_COOKIE

        visitor = Client()
        opened = visitor.get(reverse("home"))
        token = opened.cookies[ATTEMPT_COOKIE].value
        # Keep the same anonymous browser state, but let its short-lived hint
        # expire before the first POST. Its redirect never reaches the browser.
        del visitor.cookies[ATTEMPT_COOKIE]
        retry = Client()
        retry.cookies[settings.CSRF_COOKIE_NAME] = visitor.cookies[settings.CSRF_COOKIE_NAME].value
        visitor.post(reverse("trial_start"), {"token": token})
        original = visitor.session["_auth_user_id"]
        again = retry.get(reverse("home")).cookies[ATTEMPT_COOKIE].value
        retry.post(reverse("trial_start"), {"token": again})
        self.assertEqual(retry.session["_auth_user_id"], original)
        self.assertEqual(TrialAccount.objects.count(), 1)
        retry.post(reverse("trial_end"), {"confirm": "1"})
        self.assertFalse(TrialAccount.objects.exists())

    def test_a_late_retry_still_requires_a_new_trial(self):
        from care.views.trial import ATTEMPT_COOKIE

        visitor = Client()
        token = visitor.get(reverse("home")).cookies[ATTEMPT_COOKIE].value
        retry = Client()
        retry.cookies[settings.CSRF_COOKIE_NAME] = visitor.cookies[settings.CSRF_COOKIE_NAME].value
        visitor.post(reverse("trial_start"), {"token": token})
        trial = TrialAccount.objects.get(user_id=visitor.session["_auth_user_id"])
        late = trial.created_at + lifecycle.REJOIN_WINDOW + timedelta(seconds=1)
        with patch.object(lifecycle.timezone, "now", return_value=late):
            stale = retry.get(reverse("home")).cookies[ATTEMPT_COOKIE].value
            response = retry.post(reverse("trial_start"), {"token": stale}, follow=True)
            self.assertContains(response, "체험을 다시 시작해 주세요.")
            self.assertNotIn("_auth_user_id", retry.session)
            fresh = retry.cookies[ATTEMPT_COOKIE].value
            self.assertNotEqual(fresh, stale)
            retry.post(reverse("trial_start"), {"token": fresh})
            self.assertNotEqual(retry.session["_auth_user_id"], visitor.session["_auth_user_id"])
            self.assertEqual(TrialAccount.objects.count(), 2)

    def test_distinct_visitors_have_independent_trials_after_their_hints_expire(self):
        from care.views.trial import ATTEMPT_COOKIE

        visitors = [Client(), Client()]
        for visitor in visitors:
            visitor.get(reverse("home"))
            del visitor.cookies[ATTEMPT_COOKIE]
            form = visitor.get(reverse("home"))
            visitor.post(reverse("trial_start"), {"token": form.cookies[ATTEMPT_COOKIE].value})
        self.assertNotEqual(visitors[0].session["_auth_user_id"], visitors[1].session["_auth_user_id"])
        self.assertEqual(TrialAccount.objects.count(), 2)

    def test_disabled_trials_and_signed_in_accounts_do_not_get_a_pending_start(self):
        from care.views.trial import ATTEMPT_COOKIE

        with override_settings(TRIAL_ENABLED=False):
            self.assertNotIn(ATTEMPT_COOKIE, Client().get(reverse("home")).cookies)
        self.assertNotIn(ATTEMPT_COOKIE, self.client.get(reverse("home")).cookies)

    def test_the_same_token_from_another_browser_starts_its_own_trial(self):
        token = str(uuid.uuid4())
        _, first = self.begin(Client(), token)
        _, second = self.begin(Client(), token)
        self.assertNotEqual(first.pk, second.pk)

    def test_signed_in_and_invited_sessions_cannot_start_a_trial(self):
        self.client.post(reverse("trial_start"), {"token": str(uuid.uuid4())})
        guest = self.client_for(self.guest)
        guest.post(reverse("trial_start"), {"token": str(uuid.uuid4())})
        self.assertEqual(TrialAccount.objects.count(), 0)
        self.assertEqual(guest.session["guest_identity"], str(self.guest_key))

    def test_start_needs_csrf(self):
        response = Client(enforce_csrf_checks=True).post(reverse("trial_start"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(TrialAccount.objects.count(), 0)

    def test_capacity_limit_refuses_new_trials(self):
        with patch.object(lifecycle, "MAX_ACTIVE", 1):
            self.begin()
            client = Client()
            client.get(reverse("home"))
            client.post(reverse("trial_start"), {"token": str(uuid.uuid4())})
        self.assertNotIn("_auth_user_id", client.session)
        self.assertEqual(TrialAccount.objects.count(), 1)

    def test_a_trial_losing_the_last_seat_leaves_no_copied_data(self):
        def counts():
            return (TrialAccount.objects.count(), get_user_model().objects.count(),
                    Room.objects.count(), Membership.objects.count(), Activity.objects.count())

        before = counts()
        with patch.object(lifecycle, "MAX_ACTIVE", 1), patch.object(lifecycle, "active_count", side_effect=[0, 2]):
            with self.assertRaises(lifecycle.TrialUnavailable):
                lifecycle.start(uuid.uuid4().hex)
        self.assertEqual(counts(), before)

    def test_browser_can_retry_its_own_start_when_its_trial_fills_the_last_seat(self):
        key = uuid.uuid4().hex
        with patch.object(lifecycle, "MAX_ACTIVE", 1):
            first = lifecycle.start(key)
            self.assertEqual(lifecycle.start(key).pk, first.pk)
            with self.assertRaises(lifecycle.TrialUnavailable):
                lifecycle.start(uuid.uuid4().hex)
        self.assertEqual(TrialAccount.objects.count(), 1)
        self.assertEqual(self.rooms(first).count(), 3)

    @override_settings(TRIAL_ENABLED=False)
    def test_switch_off(self):
        self.assertNotContains(Client().get(reverse("home")), "data-trial-start")
        self.assertEqual(Client().post(reverse("trial_start")).status_code, 403)


class TrialLimitTests(TrialCase):
    def setUp(self):
        super().setUp()
        self.trial_client, self.user = self.begin()
        self.trial_room = self.rooms(self.user).first()

    def api(self, name, *args):
        return reverse("api_v1:" + name, args=[self.trial_room.pk, *args])

    def test_sharing_account_and_transfer_features_are_blocked(self):
        member = self.trial_room.members.filter(user__isnull=True).first()
        checks = [
            ("post", reverse("invitation_create", args=[self.trial_room.pk])),
            ("get", reverse("join")),
            ("post", reverse("join_confirm")),
            ("get", reverse("account_manage")),
            ("post", reverse("account_close")),
            ("post", reverse("google_start")),
            ("get", reverse("data_portability", args=[self.trial_room.pk])),
            ("get", reverse("data_backup", args=[self.trial_room.pk])),
            ("post", reverse("member_change", args=[self.trial_room.pk, member.pk])),
            ("post", reverse("member_panel", args=[self.trial_room.pk, member.pk])),
            ("get", reverse("account_transfer", args=[self.trial_room.pk, member.pk])),
        ]
        for method, url in checks:
            with self.subTest(url=url):
                self.assertEqual(getattr(self.trial_client, method)(url).status_code, 403)
        for name, args in (("invitations", ()), ("member-role", (member.pk,))):
            with self.subTest(api=name):
                response = self.trial_client.post(self.api(name, *args), data={}, content_type="application/json")
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"]["code"], "trial_restricted")
        response = self.trial_client.post(reverse("api_v1:join"), data={}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(member.active)

    def test_trial_member_list_reports_read_only_roles(self):
        listing = self.trial_client.get(self.api("members")).json()["data"]
        self.assertFalse(listing["can_manage_roles"])
        self.assertFalse(any(row["can_promote"] for row in listing["members"]))

        ordinary = reverse("api_v1:members", args=[self.room.pk])
        self.client.force_login(self.owner_user)
        self.assertTrue(self.client.get(ordinary).json()["data"]["can_manage_roles"])
        self.client.force_login(self.member_user)
        self.assertFalse(self.client.get(ordinary).json()["data"]["can_manage_roles"])

    def test_reading_members_and_everyday_features_stay_available(self):
        member = self.trial_room.members.filter(user__isnull=True).first()
        self.assertEqual(self.trial_client.get(reverse("members", args=[self.trial_room.pk])).status_code, 200)
        self.assertEqual(self.trial_client.get(reverse("member_panel", args=[self.trial_room.pk, member.pk])).status_code, 200)
        page = self.trial_client.get(reverse("members", args=[self.trial_room.pk]))
        self.assertNotContains(page, 'id="invite"')
        self.assertNotContains(page, "방장 이전")
        created = self.trial_client.post(self.api("records"), data={
            "request_token": str(uuid.uuid4()), "module": "meal",
            "fields": {"occurred_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"), "food_name": "사료", "quantity": "30", "unit": "g"}},
            content_type="application/json")
        self.assertEqual(created.status_code, 201, created.content[:300])

    def test_seeded_records_can_be_edited_cancelled_and_restored(self):
        row = (Activity.objects.filter(room=self.trial_room, module="meal", voided=False)
               .exclude(status="planned").order_by("-occurred_at").first())
        record_url = reverse("api_v1:record", args=[self.trial_room.pk, row.pk])
        edited = self.trial_client.post(record_url, data={"request_token": str(uuid.uuid4()), "version": row.version,
                                                           "fields": {"note": "체험 중 수정"}}, content_type="application/json")
        self.assertEqual(edited.status_code, 200, edited.content[:300])
        history = self.trial_client.get(reverse("api_v1:record-history", args=[self.trial_room.pk, row.pk])).json()["data"]
        self.assertEqual(len(history["revisions"]), 1)
        cancelled = self.trial_client.post(reverse("api_v1:record-cancel", args=[self.trial_room.pk, row.pk]), data={
            "request_token": str(uuid.uuid4()), "version": row.version + 1, "reason": "체험 중 삭제"}, content_type="application/json")
        self.assertEqual(cancelled.status_code, 200, cancelled.content[:300])
        restored = self.trial_client.post(reverse("record_recover", args=[self.trial_room.pk, row.pk]),
                                          {"confirm": "yes", "version": row.version + 2})
        self.assertRedirects(restored, reverse("record_detail", args=[self.trial_room.pk, row.pk]), fetch_redirect_response=False)
        row.refresh_from_db()
        self.assertFalse(row.voided)
        self.assertEqual(self.trial_client.get(reverse("record_detail", args=[self.trial_room.pk, row.pk])).status_code, 200)

    def test_blocked_page_explains_the_trial_limit(self):
        response = self.trial_client.get(reverse("join"))
        self.assertContains(response, "체험 계정에서는 사용할 수 없어요", status_code=403)
        self.assertNotContains(response, "초대 코드 입력", status_code=403)

    def test_plain_sign_out_does_not_strand_or_delete_the_trial(self):
        response = self.trial_client.post(reverse("logout"))
        self.assertRedirects(response, reverse("home") + "#spaces", fetch_redirect_response=False)
        self.assertIn("_auth_user_id", self.trial_client.session)
        self.assertEqual(self.trial_client.post(reverse("api_v1:logout")).status_code, 403)
        self.assertEqual(self.rooms(self.user).count(), 3)

    def test_deletion_only_mentions_archiving_when_it_is_available(self):
        for client, room, archive in ((self.trial_client, self.trial_room, False), (self.client, self.room, True)):
            with self.subTest(archive=archive):
                response = client.get(reverse("space_management", args=[room.pk]))
                self.assertContains(response, "되돌릴 수 없어요.")
                self.assertContains(response, 'id="archive-confirm"', count=int(archive))
                self.assertContains(response, "위에서 공간을 보관해 주세요.", count=int(archive))

    def test_up_to_five_pets(self):
        url = reverse("room_new")
        for index in range(2):
            response = self.trial_client.post(url, {"name": f"추가{index}", "species": "other", "timezone": "Asia/Seoul", "use_defaults": "on"})
            self.assertEqual(response.status_code, 302, response.content[:300])
        response = self.trial_client.post(url, {"name": "여섯째", "species": "other", "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "5마리까지", status_code=422)
        self.assertEqual(self.rooms(self.user).count(), 5)

    def test_deleting_every_pet_still_allows_registering_a_new_one(self):
        for room in list(self.rooms(self.user)):
            response = self.trial_client.post(reverse("room_delete", args=[room.pk]), {"confirmation": room.name + " 삭제"})
            self.assertIn(response.status_code, (302, 303), response.content[:300])
        self.assertEqual(self.rooms(self.user).count(), 0)
        response = self.trial_client.post(reverse("room_new"), {"name": "새 친구", "species": "cat", "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertEqual(response.status_code, 302)

    def test_trial_cannot_reach_other_rooms(self):
        self.assertEqual(self.trial_client.get(reverse("today", args=[self.room.pk])).status_code, 404)


class TrialEndAndExpiryTests(TrialCase):
    def test_end_needs_confirmation_then_removes_only_this_trial(self):
        client, user = self.begin()
        _, other = self.begin()
        real_records = Activity.objects.filter(room=self.room).count()
        page = client.post(reverse("trial_end"))
        self.assertContains(page, "체험을 종료하시겠어요?")
        self.assertEqual(self.rooms(user).count(), 3)
        response = client.post(reverse("trial_end"), {"confirm": "1"})
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", client.session)
        self.assertFalse(get_user_model().objects.filter(pk=user.pk).exists())
        self.assertFalse(Room.objects.filter(owner_id=user.pk).exists())
        self.assertEqual(self.rooms(other).count(), 3)
        self.assertEqual(Activity.objects.filter(room=self.room).count(), real_records)
        # The old room addresses are gone after going back.
        self.assertEqual(client.get(reverse("today", args=[self.rooms(other).first().pk])).status_code, 404)

    def test_cleanup_problem_closes_access_without_claiming_the_data_was_deleted(self):
        _, other = self.begin()
        for expired in (False, True):
            for problem in ({"return_value": False}, {"side_effect": RuntimeError("cleanup interrupted")}):
                with self.subTest(expired=expired, problem=next(iter(problem))):
                    client, user = self.begin()
                    trial = user.trial
                    if expired:
                        TrialAccount.objects.filter(user=user).update(expires_at=timezone.now() - timedelta(seconds=1))
                    with patch.object(lifecycle, "purge", **problem):
                        if expired:
                            response = client.get(reverse("today", args=[self.rooms(user).first().pk]), follow=True)
                        else:
                            response = client.post(reverse("trial_end"), {"confirm": "1"}, follow=True)
                    self.assertContains(response, "삭제를 확인하지 못했어요")
                    self.assertNotContains(response, "데이터를 삭제했어요")
                    self.assertNotIn("_auth_user_id", client.session)
                    self.assertEqual(self.rooms(user).count(), 3)
                    trial.refresh_from_db()
                    self.assertTrue(lifecycle.expired(trial))
                    with self.assertRaises(lifecycle.TrialUnavailable):
                        lifecycle.start(trial.request_key)
                    self.assertEqual(lifecycle.purge_expired(), 1)
                    self.assertFalse(self.rooms(user).exists())
                    self.assertEqual(self.rooms(other).count(), 3)
                    self.assertTrue(Room.objects.filter(pk=self.room.pk).exists())

    def test_expired_api_session_stays_unauthenticated_when_cleanup_is_deferred(self):
        client, user = self.begin()
        TrialAccount.objects.filter(user=user).update(expires_at=timezone.now() - timedelta(seconds=1))
        with patch.object(lifecycle, "purge", return_value=False):
            response = client.get(reverse("api_v1:session"))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "trial_expired")
        self.assertNotIn("_auth_user_id", client.session)
        self.assertTrue(self.rooms(user).exists())
        self.assertEqual(lifecycle.purge_expired(), 1)

    def test_expired_trial_form_save_is_not_a_successful_redirect(self):
        for route, headers in (
            ("record_entry", {"HTTP_X_TAILY_DIALOG": "1"}),
            ("record_new", {"HTTP_X_REQUESTED_WITH": "fetch", "HTTP_X_PETNOTE_RESPONSE": "redirect-json"}),
        ):
            with self.subTest(route=route):
                client, user = self.begin()
                room = self.rooms(user).get(species="dog")
                TrialAccount.objects.filter(user=user).update(expires_at=timezone.now())
                response = client.post(reverse(route, args=[room.pk, "weight"]), {}, **headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json()["error"]["code"], "trial_expired")
                self.assertIn("체험 데이터를 삭제했어요", response.json()["error"]["message"])
                self.assertNotIn("redirect_url", response.json())
                self.assertNotIn("_auth_user_id", client.session)
                self.assertFalse(Room.objects.filter(pk=room.pk).exists())

    def test_expired_trial_form_save_reports_deferred_cleanup(self):
        client, user = self.begin()
        room = self.rooms(user).get(species="dog")
        count = room.activities.count()
        TrialAccount.objects.filter(user=user).update(expires_at=timezone.now())
        with patch.object(lifecycle, "purge", return_value=False):
            response = client.post(reverse("record_entry", args=[room.pk, "weight"]), {}, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(response.status_code, 401)
        self.assertIn("삭제를 확인하지 못했어요", response.json()["error"]["message"])
        self.assertNotIn("_auth_user_id", client.session)
        self.assertEqual(room.activities.count(), count)
        self.assertEqual(lifecycle.purge_expired(), 1)

    def test_restart_creates_a_new_space(self):
        client, first = self.begin()
        rooms = set(self.rooms(first).values_list("pk", flat=True))
        client.post(reverse("trial_end"), {"confirm": "1"})
        _, second = self.begin(client)
        self.assertNotEqual(first.pk, second.pk)
        self.assertFalse(rooms & set(self.rooms(second).values_list("pk", flat=True)))

    def test_expired_trial_is_closed_on_its_next_request(self):
        client, user = self.begin()
        room = self.rooms(user).first()
        TrialAccount.objects.filter(user=user).update(expires_at=timezone.now() - timedelta(minutes=1))
        response = client.get(reverse("today", args=[room.pk]))
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", client.session)
        self.assertFalse(Room.objects.filter(pk=room.pk).exists())
        api = client.get(reverse("api_v1:session"))
        self.assertEqual(api.status_code, 200)

    def test_scheduled_cleanup_removes_expired_trials_only(self):
        _, old = self.begin()
        _, fresh = self.begin()
        TrialAccount.objects.filter(user=old).update(expires_at=timezone.now() - timedelta(seconds=1))
        secret = "trial-cleanup-test-" * 3
        with override_settings(AUTOMATIC_RECORD_CRON_SECRET=secret):
            response = Client().post(reverse("scheduled_automatic_records"), HTTP_AUTHORIZATION="Bearer " + secret)
        self.assertEqual(response.json()["trials_removed"], 1)
        self.assertFalse(get_user_model().objects.filter(pk=old.pk).exists())
        self.assertEqual(self.rooms(fresh).count(), 3)
        self.assertTrue(Room.objects.filter(pk=self.room.pk).exists())

    def test_cleanup_passes_a_refused_trial_without_exceeding_the_limit(self):
        older, first, second = [self.begin()[1] for _ in range(3)]
        now = timezone.now()
        TrialAccount.objects.filter(user=older).update(expires_at=now - timedelta(seconds=1))
        TrialAccount.objects.filter(user__in=[first, second]).update(expires_at=now)
        room = self.rooms(older).first()
        Membership.objects.create(room=room, user=self.member_user, display_name="다른 보호자", role="guest")

        with self.assertLogs(lifecycle.logger, level="WARNING"):
            self.assertEqual(lifecycle.purge_expired(limit=1, now=now), 1)
        self.assertEqual(TrialAccount.objects.filter(user__in=[first, second]).count(), 1)
        self.assertTrue(Membership.objects.filter(room=room, user=self.member_user).exists())
        self.assertEqual(self.rooms(older).count(), 3)

    def test_cleanup_limits_retries_and_visits_each_trial_once_per_sweep(self):
        users = [self.begin()[1] for _ in range(5)]
        now = timezone.now()
        TrialAccount.objects.filter(user__in=users).update(expires_at=now)
        with patch.object(lifecycle, "purge", side_effect=OperationalError) as attempted:
            with self.assertLogs(lifecycle.logger, level="ERROR"):
                self.assertEqual(lifecycle.purge_expired(limit=1, now=now), 0)
        visited = [call.args[0].pk for call in attempted.call_args_list]
        self.assertEqual(len(visited), 3)
        self.assertEqual(len(set(visited)), len(visited))
        self.assertEqual(TrialAccount.objects.filter(user__in=users).count(), 5)
        self.assertEqual(lifecycle.purge_expired(limit=0, now=now), 0)
        self.assertEqual(lifecycle.purge_expired(limit=5, now=now), 5)

    def test_cleanup_removes_what_the_person_added_and_changed(self):
        client, user = self.begin()
        room = self.rooms(user).first()
        client.post(reverse("room_new"), {"name": "추가", "species": "other", "timezone": "Asia/Seoul", "use_defaults": "on"})
        client.post(reverse("room_archive", args=[room.pk]), {"confirmation": room.name})
        self.assertTrue(lifecycle.purge(user.trial))
        self.assertFalse(Room.objects.filter(owner_id=user.pk).exists())
        self.assertFalse(Membership.objects.filter(user_id=user.pk).exists())

    def test_cleanup_never_touches_a_room_with_someone_it_did_not_create(self):
        _, user = self.begin()
        room = self.rooms(user).first()
        Membership.objects.create(room=room, user=self.member_user, display_name="실제 사용자", role="guest")
        self.assertFalse(lifecycle.purge(user.trial))
        self.assertTrue(Room.objects.filter(pk=room.pk).exists())
        self.assertTrue(get_user_model().objects.filter(pk=user.pk).exists())

    def test_real_accounts_are_never_purged(self):
        fake = TrialAccount(user=self.owner_user, label="Guest-123456", request_key="x" * 64,
                            created_at=timezone.now(), expires_at=timezone.now())
        self.assertFalse(lifecycle.purge(fake))
        self.assertTrue(Room.objects.filter(pk=self.room.pk).exists())
