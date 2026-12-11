"""Regrese 2026-12: klik na akci v dashboardu komunity vedl na „Moje
akce". Seznam akcí komunity obsahuje i akce jiných komunit (sdílené
přes ``shared_workspaces`` a akce nadřazené komunity). Frontend proto
musí odkazovat přes ``workspace_slug`` z payloadu (primární komunita
akce), ne přes slug dashboardované komunity — cockpit endpoint
``/rsvps/`` hledá akci jen v primární komunitě.

Tyto testy drží kontrakt, na kterém oprava frontendu stojí. Oprávnění
se nemění: bez role v primární komunitě akce zůstává 403.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from events.models import Event, EventCollaborator

from .models import Workspace, WorkspaceMember


def _user(email: str) -> User:
    return User.objects.create_user(
        email=email,
        password="pass-abcdef-1234",
        first_name="Test",
        last_name="User",
        email_verified=True,
    )


def _member(ws: Workspace, user: User, role: str) -> None:
    WorkspaceMember.objects.create(
        workspace=ws, user=user, role=role, status=WorkspaceMember.STATUS_ACTIVE
    )


def _event(ws: Workspace, slug: str, days: int = 10) -> Event:
    starts = timezone.now() + timedelta(days=days)
    return Event.objects.create(
        workspace=ws,
        slug=slug,
        title=slug,
        starts_at=starts,
        ends_at=starts + timedelta(hours=2),
        status=Event.STATUS_PUBLISHED,
    )


class CommunityEventLinkContractTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.owner_a = _user("owner-a@example.com")
        self.admin_ab = _user("admin-ab@example.com")  # admin A + owner B
        self.owner_p = _user("owner-p@example.com")
        self.collab = _user("collab@example.com")

        self.parent = Workspace.objects.create(slug="root", name="Root")
        _member(self.parent, self.owner_p, WorkspaceMember.ROLE_OWNER)
        self.a = Workspace.objects.create(
            slug="olaf-adventures",
            name="olaf adventures",
            parent_community=self.parent,
            parent_link_status=Workspace.PARENT_LINK_ACTIVE,
        )
        _member(self.a, self.owner_a, WorkspaceMember.ROLE_OWNER)
        _member(self.a, self.admin_ab, WorkspaceMember.ROLE_ADMIN)
        self.b = Workspace.objects.create(slug="partner", name="Partner")
        _member(self.b, self.admin_ab, WorkspaceMember.ROLE_OWNER)

        self.own = _event(self.a, "own-run")
        self.shared = _event(self.b, "vanocni-vecirek")
        self.shared.shared_workspaces.add(self.a)
        self.past_shared = _event(self.b, "past-shared", days=-30)
        self.past_shared.shared_workspaces.add(self.a)
        self.parent_event = _event(self.parent, "parent-camp")
        EventCollaborator.objects.create(event=self.shared, user=self.collab)

    def _list(self, user: User) -> dict[str, str]:
        self.client.force_authenticate(user)
        resp = self.client.get("/api/workspaces/olaf-adventures/events/")
        self.assertEqual(resp.status_code, 200)
        return {row["slug"]: row["workspace_slug"] for row in resp.json()}

    def test_list_exposes_primary_workspace_slug(self) -> None:
        self.assertEqual(
            self._list(self.owner_a),
            {
                "own-run": "olaf-adventures",
                "vanocni-vecirek": "partner",
                "past-shared": "partner",
                "parent-camp": "root",
            },
        )

    def _rsvps(self, user: User, ws_slug: str, event_slug: str) -> int:
        self.client.force_authenticate(user)
        return self.client.get(
            f"/api/events/{ws_slug}/{event_slug}/rsvps/"
        ).status_code

    def test_cockpit_reachable_via_primary_slug_for_authorized(self) -> None:
        rows = self._list(self.admin_ab)
        for slug, user in (
            ("own-run", self.owner_a),
            ("own-run", self.admin_ab),
            ("vanocni-vecirek", self.admin_ab),
            ("past-shared", self.admin_ab),
            ("vanocni-vecirek", self.collab),
            ("parent-camp", self.owner_p),
        ):
            with self.subTest(slug=slug, user=user.email):
                self.assertEqual(self._rsvps(user, rows[slug], slug), 200)

    def test_cockpit_under_community_slug_is_404_for_foreign_events(self) -> None:
        """Příčina chyby: starý odkaz (slug dashboardované komunity)
        u sdílené / nadřazené akce vrací 404 → cockpit přesměruje."""
        for slug in ("vanocni-vecirek", "parent-camp"):
            with self.subTest(slug=slug):
                self.assertEqual(
                    self._rsvps(self.admin_ab, "olaf-adventures", slug), 404
                )

    def test_unauthorized_user_still_forbidden(self) -> None:
        """Oprávnění se nemění — owner A bez role v B / v parentu."""
        rows = self._list(self.owner_a)
        for slug in ("vanocni-vecirek", "parent-camp"):
            with self.subTest(slug=slug):
                self.assertEqual(self._rsvps(self.owner_a, rows[slug], slug), 403)
