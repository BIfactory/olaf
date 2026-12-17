"""Automatické členství z potvrzené registrace (Sync lidí - část A)
a doplnění notifikace „nová akce v komunitě" pro akci založenou rovnou
jako zveřejněnou.

Fiktivní uživatelé a komunity, izolovaná testovací DB.
"""
from __future__ import annotations

import threading
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from audit.models import AuditLog
from events.models import RSVP, Event
from events.notifications import notify_event_available_in_workspaces
from events.tests import _valid_answers
from notifications.models import Notification
from workspaces.auto_membership import (
    ensure_rsvp_memberships,
    membership_targets,
)
from workspaces.models import Workspace, WorkspaceMember

M = WorkspaceMember


def _user(tag: str, *, verified: bool = True, **extra) -> User:
    return User.objects.create_user(
        email=f"{tag}@example.test", password="pass-abcdef-1234",
        first_name=tag.capitalize(), last_name="Testová", email_verified=verified,
        phone="+420 000 000 000", **extra,
    )


def _ws(slug: str, owner: User, **extra) -> Workspace:
    ws = Workspace.objects.create(slug=slug, name=slug.title(), **extra)
    M.objects.create(workspace=ws, user=owner, role=M.ROLE_OWNER)
    return ws


def _event(ws: Workspace, slug: str = "kemp", **extra) -> Event:
    starts = timezone.now() + timedelta(days=20)
    defaults = {
        "title": "Fiktivní kemp", "starts_at": starts, "ends_at": starts + timedelta(hours=5),
        "status": Event.STATUS_PUBLISHED, "location_text": "Testov",
    }
    defaults.update(extra)
    return Event.objects.create(workspace=ws, slug=slug, **defaults)


def _membership(ws, user):
    return M.objects.filter(workspace=ws, user=user).first()


class Base(TestCase):
    def setUp(self):
        self.owner = _user("vlastnik")
        self.other_owner = _user("sprava")
        self.home = _ws("domovska", self.owner)                     # veřejná, vlastní komunita akce
        self.shared_admin = _ws("sdilena-admin", self.other_owner)  # veřejná, sdílet smí jen správci
        self.shared_members = _ws(                                   # veřejná, sdílet smí i členové
            "sdilena-clenove", self.other_owner,
            event_sharing_policy=Workspace.EVENT_SHARING_MEMBERS,
        )
        self.private = _ws("soukroma", self.other_owner, visibility=Workspace.VISIBILITY_PRIVATE)
        self.unlisted = _ws("neverejna", self.other_owner, visibility=Workspace.VISIBILITY_UNLISTED)
        self.personal = _ws("osobni", self.other_owner, is_personal=True)
        self.event = _event(self.home)
        self.event.shared_workspaces.set([
            self.shared_admin, self.shared_members, self.private, self.unlisted, self.personal,
        ])
        self.alena = _user("alena")


# --- Pravidla -------------------------------------------------------------------


class RulesTests(Base):
    def test_targets_public_active_nonpublic_pending(self):
        # E4a (Lubo 17. 12. 2026): soukromá / neveřejná → jen žádost (pending);
        # sdílená s politikou „members" ani osobní se nepřidává.
        self.assertEqual(
            sorted((w.slug, st) for w, st in membership_targets(self.event)),
            [("domovska", M.STATUS_ACTIVE), ("neverejna", M.STATUS_PENDING),
             ("sdilena-admin", M.STATUS_ACTIVE), ("soukroma", M.STATUS_PENDING)],
        )

    def test_confirmed_registration_creates_active_member(self):
        rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.assertEqual(rsvp.status, RSVP.STATUS_YES)
        for ws in (self.home, self.shared_admin):
            m = _membership(ws, self.alena)
            self.assertEqual((m.role, m.status), (M.ROLE_MEMBER, M.STATUS_ACTIVE), ws.slug)
        for ws in (self.private, self.unlisted):
            m = _membership(ws, self.alena)
            self.assertEqual((m.role, m.status), (M.ROLE_MEMBER, M.STATUS_PENDING), ws.slug)
        for ws in (self.shared_members, self.personal):
            self.assertIsNone(_membership(ws, self.alena), ws.slug)

    def test_private_own_community_gets_pending_request(self):
        priv_event = _event(self.private, slug="soukroma-akce")
        RSVP.create_for_event(event=priv_event, user=self.alena, questionnaire_answers={})
        m = _membership(self.private, self.alena)
        self.assertEqual((m.role, m.status), (M.ROLE_MEMBER, M.STATUS_PENDING))

    def test_personal_own_community_not_joined(self):
        ev = _event(self.personal, slug="osobni-akce")
        RSVP.create_for_event(event=ev, user=self.alena, questionnaire_answers={})
        self.assertIsNone(_membership(self.personal, self.alena))

    def test_idempotent_no_duplicates(self):
        RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        rsvp = RSVP.objects.get(event=self.event, user=self.alena)
        rsvp.save()
        self.assertEqual(ensure_rsvp_memberships(rsvp), [])
        self.assertEqual(M.objects.filter(user=self.alena).count(), 4)

    def test_existing_roles_and_states_untouched(self):
        admin = _user("admin")
        M.objects.create(workspace=self.home, user=admin, role=M.ROLE_ADMIN)
        pending = _user("ceka")
        M.objects.create(workspace=self.home, user=pending, role=M.ROLE_MEMBER, status=M.STATUS_PENDING)
        removed = _user("odebrany")
        M.objects.create(workspace=self.home, user=removed, role=M.ROLE_MEMBER, status=M.STATUS_REMOVED)
        for u in (admin, pending, removed, self.other_owner):
            RSVP.create_for_event(event=self.event, user=u, questionnaire_answers={})
        self.assertEqual(_membership(self.home, admin).role, M.ROLE_ADMIN)
        self.assertEqual(_membership(self.home, pending).status, M.STATUS_PENDING)
        self.assertEqual(_membership(self.home, removed).status, M.STATUS_REMOVED)
        self.assertEqual(_membership(self.shared_admin, self.other_owner).role, M.ROLE_OWNER)
        # Odebraný / čekající v jedné komunitě se v jiné komunitě přidá normálně.
        self.assertEqual(_membership(self.shared_admin, removed).status, M.STATUS_ACTIVE)

    def test_light_and_inactive_users_skipped(self):
        light = User.objects.create(email="light@example.test", first_name="L", last_name="G")
        light.set_unusable_password()
        light.save()
        inactive = _user("neaktivni", is_active=False)
        for u in (light, inactive):
            RSVP.create_for_event(event=self.event, user=u, questionnaire_answers={})
            self.assertFalse(M.objects.filter(user=u).exists(), u.email)

    def test_not_confirmed_states_do_not_join(self):
        ev = _event(self.home, slug="schvalovani", requires_approval=True)
        rsvp = RSVP.create_for_event(event=ev, user=self.alena, questionnaire_answers={})
        self.assertEqual(rsvp.status, RSVP.STATUS_PENDING_APPROVAL)
        full = _event(self.home, slug="plna", capacity=1, waitlist_enabled=True)
        RSVP.create_for_event(event=full, user=_user("prvni"), questionnaire_answers={})
        w = RSVP.create_for_event(event=full, user=self.alena, questionnaire_answers={})
        self.assertEqual(w.status, RSVP.STATUS_WAITLIST)
        for st in (RSVP.STATUS_MAYBE, RSVP.STATUS_NO):
            RSVP.objects.create(event=_event(self.home, slug=f"s-{st}"), user=self.alena, status=st)
        self.assertIsNone(_membership(self.home, self.alena))

    def test_cancel_does_not_remove_membership(self):
        rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        rsvp.cancel()
        self.assertEqual(_membership(self.home, self.alena).status, M.STATUS_ACTIVE)

    def test_other_field_updates_skip_processing(self):
        rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        M.objects.filter(user=self.alena).delete()
        rsvp.save(update_fields=["updated_at"])
        self.assertFalse(M.objects.filter(user=self.alena).exists())

    def test_audit_logged_once_per_new_membership(self):
        RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        rows = AuditLog.objects.filter(action=AuditLog.ACTION_MEMBER_ADD, payload__source="rsvp")
        self.assertEqual(
            sorted((r.workspace.slug, r.payload["status"]) for r in rows),
            [("domovska", "active"), ("neverejna", "pending"), ("sdilena-admin", "active"), ("soukroma", "pending")],
        )
        self.assertTrue(all(r.payload["added_user_ids"] == [self.alena.pk] for r in rows))
        self.assertTrue(all(r.actor is None for r in rows))


# --- Tři cesty do stavu „potvrzeno" přes API ------------------------------------


class FlowTests(Base):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.kw = {"workspace_slug": "domovska", "event_slug": "kemp"}

    def test_direct_registration_logged_in(self):
        self.client.force_authenticate(self.alena)
        r = self.client.post(reverse("events:rsvp", kwargs=self.kw), {"answers": _valid_answers()}, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.content)
        self.assertEqual(_membership(self.home, self.alena).status, M.STATUS_ACTIVE)

    def test_anonymous_registration_creates_no_membership(self):
        r = self.client.post(reverse("events:rsvp", kwargs=self.kw), {
            "answers": _valid_answers(),
            "account": {"email": "host@example.test", "first_name": "H", "last_name": "Ost",
                        "phone": "+420 000 000 001"},
        }, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.content)
        guest = User.objects.get(email="host@example.test")
        self.assertFalse(M.objects.filter(user=guest).exists())

    def test_approval_by_organizer(self):
        self.event.requires_approval = True
        self.event.save()
        rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.assertIsNone(_membership(self.home, self.alena))
        self.client.force_authenticate(self.owner)
        r = self.client.post(reverse("events:rsvp-approve", kwargs={**self.kw, "rsvp_id": rsvp.pk}))
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content)
        self.assertEqual(_membership(self.home, self.alena).status, M.STATUS_ACTIVE)
        self.assertEqual(_membership(self.shared_admin, self.alena).status, M.STATUS_ACTIVE)

    def test_rejection_creates_nothing(self):
        self.event.requires_approval = True
        self.event.save()
        rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.client.force_authenticate(self.owner)
        self.client.post(reverse("events:rsvp-reject", kwargs={**self.kw, "rsvp_id": rsvp.pk}))
        self.assertFalse(M.objects.filter(user=self.alena).exists())

    def test_waitlist_promotion(self):
        self.event.capacity = 1
        self.event.waitlist_enabled = True
        self.event.save()
        first = _user("prvni")
        RSVP.create_for_event(event=self.event, user=first, questionnaire_answers={})
        w = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.assertEqual(w.status, RSVP.STATUS_WAITLIST)
        self.assertIsNone(_membership(self.home, self.alena))
        self.client.force_authenticate(first)
        r = self.client.post(reverse("events:rsvp-cancel", kwargs=self.kw))
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        w.refresh_from_db()
        self.assertEqual(w.status, RSVP.STATUS_YES)
        self.assertEqual(_membership(self.home, self.alena).status, M.STATUS_ACTIVE)
        self.assertEqual(_membership(self.home, first).status, M.STATUS_ACTIVE)  # zrušení neodebírá

    def test_private_community_content_stays_closed(self):
        RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.client.force_authenticate(self.alena)
        r = self.client.get(f"/api/workspaces/{self.private.slug}/")
        self.assertIn(r.status_code, (403, 404))


# --- Transakce ------------------------------------------------------------------


class TransactionTests(Base):
    def test_db_error_is_all_or_nothing_and_registration_survives(self):
        real = M.objects.get_or_create
        calls = {"n": 0}

        def flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 2:
                raise DatabaseError("simulovaná chyba")
            return real(*a, **k)

        with mock.patch.object(M.objects, "get_or_create", side_effect=flaky), \
                self.assertLogs("workspaces.auto_membership", "ERROR"):
            rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.assertEqual(RSVP.objects.get(pk=rsvp.pk).status, RSVP.STATUS_YES)
        # Savepoint vrácen: ani první komunita nemá členství (žádný částečný stav).
        self.assertFalse(M.objects.filter(user=self.alena).exists())
        # Další potvrzující uložení členství doplní (opakované zpracování).
        rsvp.save()
        self.assertEqual(M.objects.filter(user=self.alena, status=M.STATUS_ACTIVE).count(), 2)

    def test_non_db_error_does_not_break_registration(self):
        with mock.patch("workspaces.auto_membership._create", side_effect=ValueError("chyba")), \
                self.assertLogs("workspaces.auto_membership", "ERROR") as logs:
            rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.assertEqual(RSVP.objects.get(pk=rsvp.pk).status, RSVP.STATUS_YES)
        self.assertIn(str(rsvp.pk), logs.output[0])  # ID registrace dohledatelné v logu

    def test_repair_command_fixes_failed_sync_without_registration_change(self):
        with mock.patch("workspaces.auto_membership._create", side_effect=DatabaseError("x")), \
                self.assertLogs("workspaces.auto_membership", "ERROR"):
            rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        self.assertFalse(M.objects.filter(user=self.alena).exists())
        # Bez --apply jen výpis, nic se nezapíše.
        out = StringIO()
        call_command("repair_rsvp_memberships", "--rsvp", str(rsvp.pk), stdout=out)
        self.assertIn(f"rsvp={rsvp.pk} chybí", out.getvalue())
        self.assertFalse(M.objects.filter(user=self.alena).exists())
        # S --apply se doplní přesně podle pravidel; opakování nic nezmění.
        call_command("repair_rsvp_memberships", "--event", str(self.event.pk), "--apply", stdout=StringIO())
        expected = {(ws.pk, st) for ws, st in membership_targets(self.event)}
        got = set(M.objects.filter(user=self.alena).values_list("workspace_id", "status"))
        self.assertEqual(got, expected)
        out = StringIO()
        call_command("repair_rsvp_memberships", "--rsvp", str(rsvp.pk), "--apply", stdout=out)
        self.assertIn("chybějících=0, doplněno=0", out.getvalue())

    def test_repair_command_respects_removed_and_requires_scope(self):
        M.objects.create(workspace=self.home, user=self.alena, role=M.ROLE_MEMBER, status=M.STATUS_REMOVED)
        with mock.patch("workspaces.auto_membership._create", side_effect=DatabaseError("x")), \
                self.assertLogs("workspaces.auto_membership", "ERROR"):
            rsvp = RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
        call_command("repair_rsvp_memberships", "--rsvp", str(rsvp.pk), "--apply", stdout=StringIO())
        self.assertEqual(M.objects.get(workspace=self.home, user=self.alena).status, M.STATUS_REMOVED)
        with self.assertRaises(CommandError):
            call_command("repair_rsvp_memberships", "--apply", stdout=StringIO())

    def test_rollback_of_registration_rolls_back_membership(self):
        from django.db import transaction

        with self.assertRaises(RuntimeError), transaction.atomic():
            RSVP.create_for_event(event=self.event, user=self.alena, questionnaire_answers={})
            raise RuntimeError("registrace selhala")
        self.assertFalse(M.objects.filter(user=self.alena).exists())
        self.assertFalse(RSVP.objects.filter(user=self.alena).exists())


class ConcurrencyTests(TransactionTestCase):
    def test_parallel_processing_single_membership(self):
        owner = _user("vlastnik")
        ws = _ws("domovska", owner)
        ev = _event(ws)
        alena = _user("alena")
        rsvp = RSVP.objects.create(event=ev, user=alena, status=RSVP.STATUS_NO)
        rsvp.status = RSVP.STATUS_YES
        barrier = threading.Barrier(6)
        errors = []

        def run():
            try:
                barrier.wait()
                ensure_rsvp_memberships(rsvp)
            except Exception as exc:  # pragma: no cover - diagnostika
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(M.objects.filter(workspace=ws, user=alena).count(), 1)

    def test_parallel_registrations_two_events_same_community(self):
        owner = _user("vlastnik")
        ws = _ws("domovska", owner)
        events = [_event(ws, slug=f"akce-{i}") for i in range(4)]
        alena = _user("alena")
        barrier = threading.Barrier(4)
        errors = []

        def run(ev):
            try:
                barrier.wait()
                RSVP.create_for_event(event=ev, user=alena, questionnaire_answers={})
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(e,)) for e in events]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(RSVP.objects.filter(user=alena, status=RSVP.STATUS_YES).count(), 4)
        self.assertEqual(M.objects.filter(workspace=ws, user=alena).count(), 1)


# --- Notifikace „nová akce v komunitě" --------------------------------------------


class EventAvailableNotificationTests(TestCase):
    def setUp(self):
        self.owner = _user("vlastnik")
        self.ws = _ws("domovska", self.owner)
        self.other = _ws("druha", self.owner)
        self.member = _user("clen")
        self.both = _user("obe")
        self.optout = _user("bez-upozorneni", notify_on_event_update=False)
        self.pending = _user("ceka")
        for u in (self.member, self.both, self.optout):
            M.objects.create(workspace=self.ws, user=u, role=M.ROLE_MEMBER)
        M.objects.create(workspace=self.other, user=self.both, role=M.ROLE_MEMBER)
        M.objects.create(workspace=self.ws, user=self.pending, role=M.ROLE_MEMBER, status=M.STATUS_PENDING)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def _payload(self, **extra):
        starts = timezone.now() + timedelta(days=30)
        return {
            "slug": "nova-akce", "title": "Nová akce", "starts_at": starts.isoformat(),
            "ends_at": (starts + timedelta(hours=3)).isoformat(), "tz": "Europe/Prague",
            "location_text": "Testov", "visibility": Event.VISIBILITY_PUBLIC, **extra,
        }

    def _recipients(self):
        return set(Notification.objects.filter(kind=Notification.KIND_EVENT_AVAILABLE)
                   .values_list("recipient__email", flat=True))

    def test_create_published_notifies_once(self):
        r = self.client.post(reverse("events:create", kwargs={"workspace_slug": "domovska"}),
                             self._payload(status=Event.STATUS_PUBLISHED,
                                           shared_workspace_slugs=["druha"]), format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.content)
        ev = Event.objects.get(slug="nova-akce")
        self.assertEqual(list(ev.shared_workspaces.values_list("slug", flat=True)), ["druha"])
        # Aktivní členové obou komunit, každý jednou; bez autora, bez odhlášených, bez pending.
        self.assertEqual(self._recipients(), {"clen@example.test", "obe@example.test"})
        self.assertEqual(Notification.objects.filter(kind=Notification.KIND_EVENT_AVAILABLE).count(), 2)
        self.assertEqual(len([m for m in mail.outbox if "Nová akce" in m.subject or "nova-akce" in m.body]), 2)

    def test_create_draft_does_not_notify_until_published(self):
        r = self.client.post(reverse("events:create", kwargs={"workspace_slug": "domovska"}),
                             self._payload(), format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.content)
        self.assertEqual(self._recipients(), set())
        r = self.client.patch(reverse("events:update", kwargs={"workspace_slug": "domovska",
                                                               "event_slug": "nova-akce"}),
                              {"status": Event.STATUS_PUBLISHED}, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content)
        self.assertEqual(self._recipients(), {"clen@example.test", "obe@example.test"})

    def test_republish_and_reshare_deduplicated(self):
        self.client.post(reverse("events:create", kwargs={"workspace_slug": "domovska"}),
                         self._payload(status=Event.STATUS_PUBLISHED), format="json")
        n = Notification.objects.count()
        ev = Event.objects.get(slug="nova-akce")
        # Opakované vyvolání (znovu zveřejnění, nové sdílení do druhé komunity).
        self.assertEqual(notify_event_available_in_workspaces(ev, [self.ws.pk, self.other.pk], actor=self.owner), 0)
        url = reverse("events:update", kwargs={"workspace_slug": "domovska", "event_slug": "nova-akce"})
        self.client.patch(url, {"shared_workspace_slugs": ["druha"]}, format="json")
        self.assertEqual(Notification.objects.count(), n)

    def test_auto_joined_member_gets_future_notifications(self):
        ev = _event(self.ws, slug="kemp")
        alena = _user("alena")
        RSVP.create_for_event(event=ev, user=alena, questionnaire_answers={})
        self.client.post(reverse("events:create", kwargs={"workspace_slug": "domovska"}),
                         self._payload(status=Event.STATUS_PUBLISHED), format="json")
        self.assertIn("alena@example.test", self._recipients())

    def test_later_share_notifies_new_members_only(self):
        only_other = _user("jen-druha")
        M.objects.create(workspace=self.other, user=only_other, role=M.ROLE_MEMBER)
        self.client.post(reverse("events:create", kwargs={"workspace_slug": "domovska"}),
                         self._payload(status=Event.STATUS_PUBLISHED), format="json")
        self.assertEqual(self._recipients(), {"clen@example.test", "obe@example.test"})
        url = reverse("events:update", kwargs={"workspace_slug": "domovska", "event_slug": "nova-akce"})
        r = self.client.patch(url, {"shared_workspace_slugs": ["druha"]}, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content)
        # Nový příjemce z nově sdílené komunity ano; „obe" (člen obou) podruhé ne.
        self.assertEqual(self._recipients(), {"clen@example.test", "obe@example.test", "jen-druha@example.test"})
        self.assertEqual(Notification.objects.filter(kind=Notification.KIND_EVENT_AVAILABLE).count(), 3)
