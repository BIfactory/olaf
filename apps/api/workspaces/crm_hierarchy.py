"""Souhrnný CRM přehled nadřazené komunity (``?include_children=1``).

Zadání (Lubo): nadřazená komunita vidí všechny lidi z podřízených
komunit, každého jen jednou. Implementace jen čte existující data —
žádné kopie členství, žádné nové tabulky. Důsledky:

- Podřízené komunity = všechny úrovně, ale jen přes *aktivní*
  (schválené) vazby ``parent_community``. Pending vazba ani odpojená
  komunita do souhrnu nepatří; po odpojení přístup končí okamžitě.
- Ochrana proti cyklu (navštívené uzly) a limit hloubky
  (``MAX_DEPTH``, stejný jako ``_would_create_cycle``).
- Osoba je v souhrnu nejvýš jednou (podle User ID) se seznamem
  zdrojových komunit.
- Člen vs. účastník napříč souhrnem: kdo je aktivním členem
  *kterékoli* komunity v rozsahu, je „člen“ (a mezi účastníky se
  neukáže). Účastník = má nezrušenou registraci na akci některé
  komunity v rozsahu, kde nemá žádný záznam členství (stejné pravidlo
  jako v CRM jedné komunity), a není aktivním členem nikde v rozsahu.
- Kontakty (e-mail, telefon) ve stejném rozsahu jako CRM komunity.
  Poznámka a štítky jen z nadřazené komunity — CRM data podřízených
  komunit se nesdílí.

Oprávnění řeší volající view: jen owner/admin nadřazené komunity.
"""
from __future__ import annotations

from django.db.models import Count, Max, Q
from django.utils import timezone

from .models import PersonProfile, Workspace, WorkspaceMember

MAX_DEPTH = 20


def active_descendant_ids(workspace: Workspace) -> list[int]:
    """ID všech podřízených komunit přes aktivní vazby (všechny úrovně,
    bez výchozí komunity). Pořadí: po úrovních."""
    seen = {workspace.pk}
    out: list[int] = []
    frontier = [workspace.pk]
    depth = 0
    while frontier and depth < MAX_DEPTH:
        children = list(
            Workspace.objects.filter(
                parent_community_id__in=frontier,
                parent_link_status=Workspace.PARENT_LINK_ACTIVE,
            )
            .exclude(pk__in=seen)
            .values_list("pk", flat=True)
        )
        seen.update(children)
        out.extend(children)
        frontier = children
        depth += 1
    return out


def _scope(workspace: Workspace) -> list[Workspace]:
    ids = [workspace.pk, *active_descendant_ids(workspace)]
    by_id = Workspace.objects.in_bulk(ids)
    return [by_id[i] for i in ids if i in by_id]


def _event_ids_by_workspace(scope: list[Workspace]) -> dict[int, set[int]]:
    from events.models import Event

    ids = [ws.pk for ws in scope]
    out: dict[int, set[int]] = {pk: set() for pk in ids}
    for ev_id, ws_id in Event.objects.filter(workspace_id__in=ids).values_list(
        "id", "workspace_id"
    ):
        out[ws_id].add(ev_id)
    for ev_id, ws_id in Event.shared_workspaces.through.objects.filter(
        workspace_id__in=ids
    ).values_list("event_id", "workspace_id"):
        out[ws_id].add(ev_id)
    return out


def _source(ws: Workspace) -> dict:
    return {"slug": ws.slug, "name": ws.name}


def _ordered_sources(ws_ids: set[int], scope: list[Workspace]) -> list[dict]:
    # Pořadí podle rozsahu: nadřazená komunita první, pak po úrovních.
    return [_source(ws) for ws in scope if ws.pk in ws_ids]


def _rsvp_stats(user_ids: set[int], event_ids: set[int]) -> dict[int, dict]:
    from accounts.models import User
    from events.models import RSVP

    now = timezone.now()
    active = Q(rsvps__event_id__in=event_ids) & ~Q(rsvps__status=RSVP.STATUS_CANCELLED)
    rows = User.objects.filter(pk__in=user_ids).annotate(
        total_rsvps=Count("rsvps", filter=active, distinct=True),
        upcoming_rsvps=Count(
            "rsvps", filter=active & Q(rsvps__event__ends_at__gte=now), distinct=True
        ),
        past_rsvps=Count(
            "rsvps", filter=active & Q(rsvps__event__ends_at__lt=now), distinct=True
        ),
        last_rsvp_at=Max("rsvps__created_at", filter=active),
    )
    return {
        u.pk: {
            "user": u,
            "total_rsvps": u.total_rsvps,
            "upcoming_rsvps": u.upcoming_rsvps,
            "past_rsvps": u.past_rsvps,
            "last_rsvp_at": u.last_rsvp_at,
        }
        for u in rows
    }


def members_summary(workspace: Workspace, request) -> list[dict]:
    from discussions.serializers import _author_avatar_payload

    scope = _scope(workspace)
    scope_ids = [ws.pk for ws in scope]
    events = _event_ids_by_workspace(scope)
    all_event_ids = set().union(*events.values())

    sources: dict[int, set[int]] = {}
    own_rows: dict[int, WorkspaceMember] = {}
    for m in WorkspaceMember.objects.filter(
        workspace_id__in=scope_ids, status=WorkspaceMember.STATUS_ACTIVE
    ):
        sources.setdefault(m.user_id, set()).add(m.workspace_id)
        if m.workspace_id == workspace.pk:
            own_rows[m.user_id] = m

    stats = _rsvp_stats(set(sources), all_event_ids)
    profiles = {
        p.user_id: p
        for p in PersonProfile.objects.filter(
            workspace=workspace, user_id__in=sources
        ).prefetch_related("tags")
    }

    rows = []
    for user_id, ws_ids in sources.items():
        s = stats[user_id]
        u = s["user"]
        own = own_rows.get(user_id)
        profile = profiles.get(user_id)
        rows.append(
            {
                "id": u.id,
                "profile_slug": u.profile_slug,
                "email": u.email,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "full_name": u.get_full_name(),
                "phone": u.phone,
                "avatar": _author_avatar_payload(u, request),
                "total_rsvps": s["total_rsvps"],
                "upcoming_rsvps": s["upcoming_rsvps"],
                "past_rsvps": s["past_rsvps"],
                "last_rsvp_at": s["last_rsvp_at"],
                # Role a datum vstupu jen z této komunity (null = člen
                # jen podřízené komunity).
                "role": own.role if own else None,
                "joined_at": own.joined_at if own else None,
                "note": profile.note if profile else "",
                "tag_ids": [t.id for t in profile.tags.all()] if profile else [],
                "is_direct_member": own is not None,
                "source_workspaces": _ordered_sources(ws_ids, scope),
            }
        )
    rows.sort(key=lambda r: (not r["is_direct_member"], r["full_name"].lower(), r["id"]))
    return rows


def participants_summary(workspace: Workspace) -> list[dict]:
    from events.models import RSVP

    scope = _scope(workspace)
    scope_ids = [ws.pk for ws in scope]
    events = _event_ids_by_workspace(scope)
    all_event_ids = set().union(*events.values())

    any_rows: dict[int, set[int]] = {}
    active_anywhere: set[int] = set()
    for ws_id, user_id, st in WorkspaceMember.objects.filter(
        workspace_id__in=scope_ids
    ).values_list("workspace_id", "user_id", "status"):
        any_rows.setdefault(ws_id, set()).add(user_id)
        if st == WorkspaceMember.STATUS_ACTIVE:
            active_anywhere.add(user_id)

    sources: dict[int, set[int]] = {}
    for ws in scope:
        rsvp_users = set(
            RSVP.objects.filter(event_id__in=events[ws.pk], user__isnull=False)
            .exclude(status=RSVP.STATUS_CANCELLED)
            .values_list("user_id", flat=True)
        )
        for user_id in rsvp_users - any_rows.get(ws.pk, set()) - active_anywhere:
            sources.setdefault(user_id, set()).add(ws.pk)

    stats = _rsvp_stats(set(sources), all_event_ids)
    rows = []
    for user_id, ws_ids in sources.items():
        s = stats[user_id]
        u = s["user"]
        rows.append(
            {
                "id": u.id,
                "email": u.email,
                "full_name": u.get_full_name(),
                "phone": u.phone,
                "total_rsvps": s["total_rsvps"],
                "upcoming_rsvps": s["upcoming_rsvps"],
                "last_rsvp_at": s["last_rsvp_at"],
                "source_workspaces": _ordered_sources(ws_ids, scope),
            }
        )
    rows.sort(
        key=lambda r: (r["last_rsvp_at"] is None, -(r["last_rsvp_at"].timestamp() if r["last_rsvp_at"] else 0))
    )
    return rows
