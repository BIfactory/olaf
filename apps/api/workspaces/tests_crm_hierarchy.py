"""Souhrnný CRM nadřazené komunity (``?include_children=1``).

Fiktivní uživatelé a komunity, izolovaná testovací DB.

Hierarchie v testech::

    rodic ──(active)── dite ──(active)── vnouce
      ├────(pending)── cekajici
      └ (odpojená dřív) odpojena  (parent=None)
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from events.models import RSVP, Event, EventCollaborator

from .crm_hierarchy import MAX_DEPTH, active_descendant_ids
from .models import PersonProfile, PersonTag, Workspace, WorkspaceMember

M = WorkspaceMember
ACTIVE = Workspace.PARENT_LINK_ACTIVE


def _user(tag: str, *, verified: bool = True) -> User:
    # verified=False = light user: registrace mu nezaloží členství
    # (část A), takže zůstává „účastníkem“.
    return User.objects.create_user(
        email=f"{tag}@example.test", password="pass-abcdef-1234",
        first_name=tag.capitalize(), last_name="Testová",
        email_verified=verified, phone=f"+420 000 000 {len(tag):03d}",
    )


def _ws(slug: str, owner: User, parent: Workspace | None = None, link: str = ACTIVE) -> Workspace:
    ws = Workspace.objects.create(
        slug=slug, name=slug.title(), parent_community=parent,
        parent_link_status=link if parent else "",
    )
    M.objects.create(workspace=ws, user=owner, role=M.ROLE_OWNER)
    return ws


def _event(ws: Workspace, slug: str) -> Event:
    starts = timezone.now() + timedelta(days=20)
    return Event.objects.create(
        workspace=ws, slug=slug, title=slug, starts_at=starts,
        ends_at=starts + timedelta(hours=4), status=Event.STATUS_PUBLISHED,
        location_text="Testov",
    )


def _member(ws, user, **kw):
    return M.objects.create(workspace=ws, user=user, role=kw.pop("role", M.ROLE_MEMBER), **kw)


class Base(TestCase):
    def setUp(self):
        self.owner = _user("rodic-vlastnik")
        self.child_owner = _user("dite-vlastnik")
        self.parent = _ws("rodic", self.owner)
        self.child = _ws("dite", self.child_owner, parent=self.parent)
        self.grandchild = _ws("vnouce", self.child_owner, parent=self.child)
        self.pending_child = _ws("cekajici", self.child_owner, parent=self.parent, link=Workspace.PARENT_LINK_PENDING)
        self.detached = _ws("odpojena", self.child_owner)

        self.both = _user("obe")               # člen rodiče i dítěte → jednou
        _member(self.parent, self.both)
        _member(self.child, self.both)
        self.child_only = _user("jen-dite", verified=False)  # člen jen dítěte
        _member(self.child, self.child_only)
        self.deep = _user("vnuk", verified=False)  # člen vnoučete
        _member(self.grandchild, self.deep)
        self.in_pending = _user("v-cekajici")   # člen komunity s pending vazbou
        _member(self.pending_child, self.in_pending)
        self.in_detached = _user("v-odpojene")  # člen odpojené komunity
        _member(self.detached, self.in_detached)
        self.removed = _user("odebrany", verified=False)
        _member(self.child, self.removed, status=M.STATUS_REMOVED)
        self.pending_member = _user("zadatel", verified=False)
        _member(self.child, self.pending_member, status=M.STATUS_PENDING)

        self.child_event = _event(self.child, "akce-dite")
        self.deep_event = _event(self.grandchild, "akce-vnouce")
        # Účastník (light) akce dítěte i vnoučete → jednou, dva zdroje.
        self.guest = _user("host", verified=False)
        RSVP.objects.create(event=self.child_event, user=self.guest, status=RSVP.STATUS_YES)
        RSVP.objects.create(event=self.deep_event, user=self.guest, status=RSVP.STATUS_YES)
        # Člen vnoučete a zároveň účastník akce dítěte → jen „člen“.
        RSVP.objects.create(event=self.child_event, user=self.deep, status=RSVP.STATUS_YES)
        # Odebraný / pending v dítěti s registrací → mezi účastníky ne.
        RSVP.objects.create(event=self.child_event, user=self.removed, status=RSVP.STATUS_YES)
        RSVP.objects.create(event=self.child_event, user=self.pending_member, status=RSVP.STATUS_YES)
        # Zrušená registrace se nepočítá.
        self.cancelled = _user("zrusil", verified=False)
        RSVP.objects.create(event=self.child_event, user=self.cancelled, status=RSVP.STATUS_CANCELLED)
        # Účastník akce odpojené komunity → nikde v souhrnu.
        self.detached_guest = _user("host-odpojene", verified=False)
        RSVP.objects.create(event=_event(self.detached, "akce-odpojene"), user=self.detached_guest, status=RSVP.STATUS_YES)

        # Light členové (verified=False): jejich registrace na akci jiné
        # komunity členství nezaloží (část A), takže lze testovat
        # „člen jedné komunity, účastník akce jiné“.
        self.client = APIClient()

    def _get(self, name, slug, user, children=True):
        self.client.force_authenticate(user)
        url = reverse(f"workspaces:{name}", kwargs={"slug": slug})
        return self.client.get(url + ("?include_children=1" if children else ""))

    def _ids(self, resp):
        return [row["id"] for row in resp.json()]

    def _row(self, resp, user):
        return next(r for r in resp.json() if r["id"] == user.id)


class HierarchyTests(Base):
    def test_descendants_active_links_all_levels(self):
        self.assertEqual(
            set(active_descendant_ids(self.parent)), {self.child.pk, self.grandchild.pk}
        )
        self.assertEqual(active_descendant_ids(self.child), [self.grandchild.pk])
        self.assertEqual(active_descendant_ids(self.grandchild), [])

    def test_cycle_in_corrupt_data_terminates(self):
        # Poškozená data: rodic → dite → vnouce → rodic.
        Workspace.objects.filter(pk=self.parent.pk).update(
            parent_community=self.grandchild, parent_link_status=ACTIVE
        )
        self.assertEqual(
            set(active_descendant_ids(self.parent)), {self.child.pk, self.grandchild.pk}
        )
        r = self._get("members", "rodic", self.owner)
        self.assertEqual(r.status_code, 200)

    def test_depth_limit(self):
        prev = self.parent
        chain = []
        for i in range(MAX_DEPTH + 5):
            prev = _ws(f"uroven-{i}", self.child_owner, parent=prev)
            chain.append(prev.pk)
        ids = active_descendant_ids(self.parent)
        self.assertIn(chain[MAX_DEPTH - 1], ids)
        self.assertNotIn(chain[MAX_DEPTH], ids)


class MembersSummaryTests(Base):
    def test_dedup_sources_and_levels(self):
        r = self._get("members", "rodic", self.owner)
        self.assertEqual(r.status_code, 200)
        ids = self._ids(r)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(
            set(ids), {self.owner.id, self.child_owner.id, self.both.id, self.child_only.id, self.deep.id}
        )
        both = self._row(r, self.both)
        self.assertEqual([s["slug"] for s in both["source_workspaces"]], ["rodic", "dite"])
        self.assertTrue(both["is_direct_member"])
        self.assertEqual(both["role"], M.ROLE_MEMBER)
        deep = self._row(r, self.deep)
        self.assertEqual([s["slug"] for s in deep["source_workspaces"]], ["vnouce"])
        self.assertFalse(deep["is_direct_member"])
        self.assertIsNone(deep["role"])
        self.assertEqual(deep["total_rsvps"], 1)

    def test_excludes_pending_detached_removed_and_pending_members(self):
        ids = set(self._ids(self._get("members", "rodic", self.owner)))
        for u in (self.in_pending, self.in_detached, self.removed, self.pending_member, self.guest):
            self.assertNotIn(u.id, ids)

    def test_unlink_ends_access_immediately(self):
        self.child.parent_community = None
        self.child.parent_link_status = ""
        self.child.save(update_fields=["parent_community", "parent_link_status"])
        ids = set(self._ids(self._get("members", "rodic", self.owner)))
        self.assertNotIn(self.child_only.id, ids)
        self.assertNotIn(self.deep.id, ids)  # celá podvětev
        ids = set(self._ids(self._get("participants", "rodic", self.owner)))
        self.assertNotIn(self.guest.id, ids)

    def test_contacts_same_as_single_community_crm(self):
        r = self._get("members", "rodic", self.owner)
        row = self._row(r, self.child_only)
        self.assertEqual(row["email"], "jen-dite@example.test")
        self.assertEqual(row["phone"], self.child_only.phone)
        single = self._row(self._get("members", "dite", self.child_owner, children=False), self.child_only)
        self.assertEqual({k: single[k] for k in ("email", "phone")}, {k: row[k] for k in ("email", "phone")})

    def test_notes_and_tags_stay_per_community(self):
        child_tag = PersonTag.objects.create(workspace=self.child, name="Tajný štítek dítěte")
        prof = PersonProfile.objects.create(workspace=self.child, user=self.both, note="poznámka dítěte")
        prof.tags.add(child_tag)
        parent_prof = PersonProfile.objects.create(workspace=self.parent, user=self.both, note="poznámka rodiče")
        r = self._get("members", "rodic", self.owner)
        row = self._row(r, self.both)
        self.assertEqual(row["note"], "poznámka rodiče")
        self.assertEqual(row["tag_ids"], [])
        parent_prof.delete()
        row = self._row(self._get("members", "rodic", self.owner), self.both)
        self.assertEqual(row["note"], "")
        self.assertNotIn("Tajný", str(r.content))

    def test_default_view_unchanged(self):
        ids = set(self._ids(self._get("members", "rodic", self.owner, children=False)))
        self.assertEqual(ids, {self.owner.id, self.both.id})
        row = self._get("members", "rodic", self.owner, children=False).json()[0]
        self.assertNotIn("source_workspaces", row)

    def test_child_owner_sees_own_subtree_only(self):
        ids = set(self._ids(self._get("members", "dite", self.child_owner)))
        self.assertIn(self.deep.id, ids)
        self.assertNotIn(self.owner.id, ids)  # nadřazená komunita ne


class ParticipantsSummaryTests(Base):
    def test_participants_dedup_and_member_wins(self):
        r = self._get("participants", "rodic", self.owner)
        self.assertEqual(r.status_code, 200)
        ids = self._ids(r)
        self.assertEqual(ids, [self.guest.id])
        guest = self._row(r, self.guest)
        self.assertEqual([s["slug"] for s in guest["source_workspaces"]], ["dite", "vnouce"])
        self.assertEqual(guest["total_rsvps"], 2)
        self.assertEqual(guest["phone"], self.guest.phone)

    def test_member_of_one_participant_of_other_is_member_only(self):
        members = set(self._ids(self._get("members", "rodic", self.owner)))
        participants = set(self._ids(self._get("participants", "rodic", self.owner)))
        self.assertIn(self.deep.id, members)
        self.assertNotIn(self.deep.id, participants)
        self.assertFalse(members & participants)

    def test_participant_of_parent_member_of_child(self):
        parent_event = _event(self.parent, "akce-rodic")
        RSVP.objects.create(event=parent_event, user=self.child_only, status=RSVP.STATUS_YES)
        # Bez souhrnu: v rodiči je účastníkem (není jeho členem).
        single = set(self._ids(self._get("participants", "rodic", self.owner, children=False)))
        self.assertIn(self.child_only.id, single)
        # V souhrnu: člen podřízené komunity → jen mezi členy.
        self.assertNotIn(self.child_only.id, set(self._ids(self._get("participants", "rodic", self.owner))))
        self.assertIn(self.child_only.id, set(self._ids(self._get("members", "rodic", self.owner))))


class PermissionTests(Base):
    def _both(self, slug, user):
        return (self._get("members", slug, user).status_code,
                self._get("participants", slug, user).status_code)

    def test_parent_admin_allowed(self):
        admin = _user("rodic-admin")
        _member(self.parent, admin, role=M.ROLE_ADMIN)
        self.assertEqual(self._both("rodic", admin), (200, 200))

    def test_event_collaborator_denied_summary_but_keeps_single_view(self):
        collab = _user("spoluporadatel")
        EventCollaborator.objects.create(event=_event(self.parent, "akce-spolu"), user=collab)
        self.assertEqual(self._both("rodic", collab), (403, 403))
        self.assertEqual(self._get("members", "rodic", collab, children=False).status_code, 200)

    def test_child_owner_cannot_view_parent_summary(self):
        self.assertEqual(self._both("rodic", self.child_owner), (403, 403))

    def test_plain_member_and_outsider_denied(self):
        self.assertEqual(self._both("rodic", self.both), (403, 403))
        self.assertEqual(self._both("rodic", _user("cizi")), (403, 403))

    def test_anonymous_denied(self):
        self.client.force_authenticate(None)
        r = self.client.get(reverse("workspaces:members", kwargs={"slug": "rodic"}) + "?include_children=1")
        self.assertIn(r.status_code, (401, 403))

    def test_member_operations_not_extended_to_child_people(self):
        """Správa členství zůstává per komunita: owner rodiče nemůže
        odebrat ani povýšit člena, který je jen v podřízené komunitě."""
        self.client.force_authenticate(self.owner)
        for action in ("remove", "promote"):
            url = reverse(f"workspaces:member-{action}", kwargs={"slug": "rodic", "user_id": self.child_only.id})
            r = self.client.post(url)
            self.assertIn(r.status_code, (400, 403, 404), action)
        self.assertEqual(M.objects.get(workspace=self.child, user=self.child_only).status, M.STATUS_ACTIVE)
        self.assertEqual(M.objects.get(workspace=self.child, user=self.child_only).role, M.ROLE_MEMBER)
