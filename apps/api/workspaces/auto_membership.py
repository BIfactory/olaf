"""Automatické členství z potvrzené registrace na akci.

Zadání (Lubo): kdo se s účtem zúčastní akce, stane se členem komunity
akce i komunit, do kterých je akce sdílená. Implementace je záměrně
konzervativní — nesmí obejít existující pravidla vstupu:

- Jen potvrzená registrace (``RSVP.STATUS_YES``) uživatele s účtem
  (ověřený e-mail = jediný stav, ve kterém se lze přihlásit; light /
  guest uživatelé z anonymní registrace ho nemají).
- Jen veřejné komunity (``visibility=public``). Soukromé a neveřejné
  komunity mají vstup jen na pozvánku — automatické členství by
  zpřístupnilo neveřejný obsah, proto se vynechávají.
- Komunita, do které je akce jen *sdílená*, jen když do ní smí sdílet
  pouze správci (``event_sharing_policy=admin_only``) — sdílení je pak
  rozhodnutím správce. U ``members`` může sdílet kdokoli z členů, což
  samo o sobě není souhlas s přijímáním nových členů.
- Osobní komunity (``is_personal``) nikdy.
- Existující záznam členství (active / pending / removed, jakákoli role)
  se nemění: žádná změna role, pending zůstává pending, removed
  zůstává removed.
- Zrušení registrace členství neodebírá; zpětně se nic nedoplňuje.

Vše běží v transakci registrace (v savepointu), takže registrace
a členství se potvrdí spolu. Případná chyba databáze při zakládání
členství registraci nezablokuje — zaloguje se (s ID registrace)
a savepoint se vrátí, takže nevznikne ani částečné členství jen
v některých komunitách. Náprava je idempotentní a cílená: příkaz
``repair_rsvp_memberships`` (jen zadané registrace / akce, výchozí
režim je pouze výpis — nejde o plošný backfill).
"""
from __future__ import annotations

import logging

from django.db import transaction

from .models import Workspace, WorkspaceMember

logger = logging.getLogger(__name__)


def eligible_workspaces(event) -> list[Workspace]:
    """Komunity, do kterých smí účast na ``event`` automaticky přidat."""
    candidates: list[tuple[Workspace, bool]] = [(event.workspace, True)]
    candidates += [(ws, False) for ws in event.shared_workspaces.all()]
    out: list[Workspace] = []
    seen: set[int] = set()
    for ws, is_primary in candidates:
        if ws.pk in seen or ws.is_personal:
            continue
        if ws.visibility != Workspace.VISIBILITY_PUBLIC:
            continue
        if not is_primary and ws.event_sharing_policy != Workspace.EVENT_SHARING_ADMIN_ONLY:
            continue
        seen.add(ws.pk)
        out.append(ws)
    return out


def _qualifies(rsvp) -> bool:
    from events.models import RSVP

    user = rsvp.user
    return bool(
        rsvp.status == RSVP.STATUS_YES
        and user is not None
        and user.is_active
        and user.email_verified
    )


def ensure_rsvp_memberships(rsvp) -> list[int]:
    """Založí chybějící členství pro potvrzenou registraci.

    Idempotentní. Vrací ID komunit, ve kterých členství nově vzniklo.
    Nikdy nevyhazuje výjimku do volajícího (registrace má přednost).
    """
    if not _qualifies(rsvp):
        return []
    try:
        with transaction.atomic():
            return _create(rsvp)
    except Exception:  # registrace má přednost před jakoukoli chybou zde
        # ID v textu zprávy, aby šlo dohledat i v prostém logu; náprava:
        # ``manage.py repair_rsvp_memberships --rsvp <id> --apply``.
        logger.exception(
            "auto_membership: členství z registrace %s se nepodařilo založit",
            rsvp.pk,
            extra={"rsvp_id": rsvp.pk},
        )
        return []


def missing_workspaces(rsvp) -> list[Workspace]:
    """Komunity, kde by registrace měla vytvořit členství, ale žádný
    záznam členství (v jakémkoli stavu) tam zatím není."""
    if not _qualifies(rsvp):
        return []
    existing = set(
        WorkspaceMember.objects.filter(user=rsvp.user).values_list("workspace_id", flat=True)
    )
    return [ws for ws in eligible_workspaces(rsvp.event) if ws.pk not in existing]


def _create(rsvp) -> list[int]:
    from audit.models import AuditLog
    from audit.services import log as audit_log

    event = rsvp.event
    created_ids: list[int] = []
    for ws in eligible_workspaces(event):
        _member, created = WorkspaceMember.objects.get_or_create(
            workspace=ws,
            user=rsvp.user,
            defaults={
                "role": WorkspaceMember.ROLE_MEMBER,
                "status": WorkspaceMember.STATUS_ACTIVE,
            },
        )
        if not created:
            continue  # existující stav i role zůstávají beze změny
        created_ids.append(ws.pk)
        audit_log(
            actor=None,
            action=AuditLog.ACTION_MEMBER_ADD,
            workspace=ws,
            target_type="workspace_member",
            target_id=ws.pk,
            summary="Automaticky přidán člen po potvrzené registraci na akci",
            payload={
                "added_user_ids": [rsvp.user_id],
                "source": "rsvp",
                "event_id": event.pk,
                "rsvp_id": rsvp.pk,
            },
        )
    return created_ids
