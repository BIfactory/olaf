"""E4a — automatické žádosti o členství (pending) v soukromých a neveřejných
komunitách a bezpečnost stavu členství.

Pending (žádost) ani removed nesmí mít práva aktivního člena: neveřejná
komunita a její akce, nástěnka, e-maily / zmínky z diskuzí, sdílení
akcí. Fiktivní uživatelé, izolovaná testovací DB.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from discussions.emails import _audience_for_topic
from discussions.mentions import _eligible_user_ids_for_topic
from discussions.models import Topic
from discussions.permissions import can_access_event_wall
from events.models import RSVP, Event
from notifications.models import Notification

from .auto_membership import ensure_rsvp_memberships
from .models import Workspace, WorkspaceMember

M = WorkspaceMember


def _user(tag: str, verified: bool = True) -> User:
    return User.objects.create_user(
        email=f"{tag}@example.test", password="pass-abcdef-1234",
        first_name=tag.capitalize(), last_name="Testová", email_verified=verified,
        phone="+420 000 000 000",
    )


def _ws(slug, owner, **extra) -> Workspace:
    ws = Workspace.objects.create(slug=slug, name=slug.title(), **extra)
    M.objects.create(workspace=ws, user=owner, role=M.ROLE_OWNER)
    return ws


def _event(ws, slug, status=Event.STATUS_PUBLISHED) -> Event:
    starts = timezone.now() + timedelta(days=15)
    return Event.objects.create(
        workspace=ws, slug=slug, title=slug, starts_at=starts,
        ends_at=starts + timedelta(hours=3), status=status, location_text="Testov",
    )


class Base(TestCase):
    def setUp(self):
        self.owner = _user("spravce")
        self.private = _ws("soukroma", self.owner, visibility=Workspace.VISIBILITY_PRIVATE)
        self.unlisted = _ws("neverejna", self.owner, visibility=Workspace.VISIBILITY_UNLISTED)
        self.active = _user("aktivni")
        for ws in (self.private, self.unlisted):
            M.objects.create(workspace=ws, user=self.active, role=M.ROLE_MEMBER)
        self.event = _event(self.private, "soukroma-akce")
        self.draft = _event(self.private, "koncept", status=Event.STATUS_DRAFT)
        self.unlisted_event = _event(self.unlisted, "neverejna-akce")
        self.unlisted_draft = _event(self.unlisted, "neverejny-koncept", status=Event.STATUS_DRAFT)
        self.topic = Topic.objects.create(
            parent_type=Topic.PARENT_WORKSPACE, parent_id=self.private.pk,
            title="Neveřejné téma", body="tajné", author=self.owner,
        )
        self.alena = _user("alena")
        self.client = APIClient()

    def _register(self, user, event):
        with self.captureOnCommitCallbacks(execute=True):
            return RSVP.create_for_event(event=event, user=user, questionnaire_answers={})

    def _status(self, ws, user):
        return M.objects.get(workspace=ws, user=user).status

    def _access(self, user):
        self.client.force_authenticate(user)
        ev_slugs = {
            e["slug"] for e in self.client.get(
                reverse("workspaces:events", kwargs={"slug": "neverejna"})).json()
        }
        return {
            "public": self.client.get(reverse("workspaces:public", kwargs={"slug": "soukroma"})).status_code,
            "detail": self.client.get(reverse("workspaces:detail", kwargs={"slug": "soukroma"})).status_code,
            "events": self.client.get(reverse("workspaces:events", kwargs={"slug": "soukroma"})).status_code,
            "wall_read": self.client.get(
                reverse("discussions:workspace-topics", kwargs={"slug": "soukroma"})).status_code,
            "wall_write": self.client.post(
                reverse("discussions:workspace-topics", kwargs={"slug": "soukroma"}),
                {"title": "Pokus", "body": "x"}, format="json").status_code,
            "unlisted_wall": self.client.get(
                reverse("discussions:workspace-topics", kwargs={"slug": "neverejna"})).status_code,
            "unlisted_draft_visible": "neverejny-koncept" in ev_slugs,
            "in_mentions": user.id in _eligible_user_ids_for_topic(self.topic),
            "in_topic_emails": user.id in {u.id for u in _audience_for_topic(self.topic)},
        }


DENIED = {
    "public": 404, "detail": 404, "events": 404, "wall_read": 403, "wall_write": 403,
    "unlisted_wall": 403, "unlisted_draft_visible": False, "in_mentions": False,
    "in_topic_emails": False,
}


class PendingRequestTests(Base):
    def test_registration_creates_pending_requests_and_one_admin_notification(self):
        self._register(self.alena, self.event)
        self._register(self.alena, self.unlisted_event)
        self.assertEqual(self._status(self.private, self.alena), M.STATUS_PENDING)
        self.assertEqual(self._status(self.unlisted, self.alena), M.STATUS_PENDING)
        rsvp = RSVP.objects.get(event=self.event, user=self.alena)
        with self.captureOnCommitCallbacks(execute=True):
            rsvp.save()  # opakované zpracování
            ensure_rsvp_memberships(rsvp)
        notes = Notification.objects.filter(
            recipient=self.owner, kind=Notification.KIND_WORKSPACE_JOIN_REQUEST
        )
        # Jedna notifikace na komunitu, žádná duplicita; žadatel ji nedostane.
        self.assertEqual(sorted(n.payload["workspace_slug"] for n in notes), ["neverejna", "soukroma"])
        self.assertFalse(Notification.objects.filter(
            recipient=self.alena, kind=Notification.KIND_WORKSPACE_JOIN_REQUEST).exists())
        # Pending žádost se objeví ve stávající frontě ke schválení.
        self.client.force_authenticate(self.owner)
        r = self.client.get(reverse("workspaces:pending-members", kwargs={"slug": "soukroma"}))
        self.assertEqual(r.status_code, 200)
        self.assertIn("alena@example.test", str(r.json()))

    def test_no_request_for_light_user_or_existing_rows(self):
        light = _user("lehky", verified=False)
        self._register(light, self.event)
        self.assertFalse(M.objects.filter(user=light).exists())
        removed = _user("odebrana")
        M.objects.create(workspace=self.private, user=removed, role=M.ROLE_MEMBER, status=M.STATUS_REMOVED)
        self._register(removed, self.event)
        self.assertEqual(self._status(self.private, removed), M.STATUS_REMOVED)  # neobnoveno
        self._register(self.active, self.event)
        self.assertEqual(self._status(self.private, self.active), M.STATUS_ACTIVE)
        self.assertFalse(Notification.objects.filter(kind=Notification.KIND_WORKSPACE_JOIN_REQUEST).exists())


class AccessTests(Base):
    def test_pending_has_no_member_access(self):
        self._register(self.alena, self.event)
        self._register(self.alena, self.unlisted_event)
        self.assertEqual(self._access(self.alena), DENIED)

    def test_removed_has_no_member_access(self):
        for ws in (self.private, self.unlisted):
            M.objects.create(workspace=ws, user=self.alena, role=M.ROLE_MEMBER, status=M.STATUS_REMOVED)
        self.assertEqual(self._access(self.alena), DENIED)

    def test_active_member_and_owner_keep_access(self):
        for user in (self.active, self.owner):
            a = self._access(user)
            self.assertEqual(
                (a["public"], a["detail"], a["events"], a["wall_read"], a["unlisted_wall"]),
                (200, 200, 200, 200, 200), user.email,
            )
            self.assertTrue(a["unlisted_draft_visible"])
            self.assertTrue(a["in_mentions"])

    def test_registered_participant_keeps_event_wall(self):
        # Přístup k nástěnce *akce* plyne z registrace, ne z členství.
        self._register(self.alena, self.event)
        self.assertTrue(can_access_event_wall(self.alena, self.event))

    def test_approve_grants_and_reject_denies(self):
        self._register(self.alena, self.event)
        other = _user("bara")
        self._register(other, self.event)
        self.client.force_authenticate(self.owner)
        for user, action in ((self.alena, "approve"), (other, "reject")):
            m = M.objects.get(workspace=self.private, user=user)
            r = self.client.post(reverse(f"workspaces:member-{action}",
                                         kwargs={"slug": "soukroma", "member_id": m.pk}))
            self.assertEqual(r.status_code, 200, r.content)
        a = self._access(self.alena)
        self.assertEqual((a["public"], a["detail"], a["events"], a["wall_read"]), (200, 200, 200, 200))
        self.assertTrue(a["in_mentions"])
        b = self._access(other)
        self.assertEqual((b["public"], b["wall_read"]), (404, 403))
        # Zamítnutý (removed) se další registrací znovu nepřidá.
        self._register(other, _event(self.private, "dalsi-akce"))
        self.assertEqual(self._status(self.private, other), M.STATUS_REMOVED)


class SharingTests(Base):
    def setUp(self):
        super().setUp()
        self.open_ws = _ws("sdilena-clenove", self.owner,
                           event_sharing_policy=Workspace.EVENT_SHARING_MEMBERS)
        self.home = _ws("alenina", self.alena)

    def _share(self):
        self.client.force_authenticate(self.alena)
        starts = timezone.now() + timedelta(days=30)
        r = self.client.post(
            reverse("events:create", kwargs={"workspace_slug": "alenina"}),
            {"slug": "sdileni", "title": "Sdílení", "starts_at": starts.isoformat(),
             "ends_at": (starts + timedelta(hours=2)).isoformat(), "tz": "Europe/Prague",
             "location_text": "Testov", "visibility": Event.VISIBILITY_PUBLIC,
             "shared_workspace_slugs": ["sdilena-clenove"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        mine = {w["slug"]: w for w in self.client.get(reverse("workspaces:mine")).json()}
        return (list(Event.objects.get(slug="sdileni").shared_workspaces.values_list("slug", flat=True)),
                mine["sdilena-clenove"]["can_share_events"])

    def test_pending_cannot_share(self):
        M.objects.create(workspace=self.open_ws, user=self.alena, role=M.ROLE_MEMBER, status=M.STATUS_PENDING)
        self.assertEqual(self._share(), ([], False))

    def test_removed_cannot_share(self):
        M.objects.create(workspace=self.open_ws, user=self.alena, role=M.ROLE_MEMBER, status=M.STATUS_REMOVED)
        self.assertEqual(self._share(), ([], False))

    def test_active_member_can_share(self):
        M.objects.create(workspace=self.open_ws, user=self.alena, role=M.ROLE_MEMBER)
        self.assertEqual(self._share(), (["sdilena-clenove"], True))
