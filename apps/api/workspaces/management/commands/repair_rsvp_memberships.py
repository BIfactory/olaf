"""Cílená náprava automatického členství z potvrzených registrací.

Použití po chybě zalogované ``auto_membership`` (zpráva obsahuje ID
registrace)::

    python manage.py repair_rsvp_memberships --rsvp 123 456
    python manage.py repair_rsvp_memberships --event 42 --apply

Bez ``--apply`` jen vypíše, co by se doplnilo. Rozsah je vždy omezen
na zadané registrace nebo akce — plošný backfill příkaz neumí.
Používá stejná pravidla jako běžná registrace (idempotentní, existující
členství včetně pending/removed nemění). Vypisuje jen ID, žádné
osobní údaje.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from workspaces.auto_membership import ensure_rsvp_memberships, missing_workspaces


class Command(BaseCommand):
    help = "Doplní chybějící automatické členství pro zadané registrace / akce."

    def add_arguments(self, parser):
        parser.add_argument("--rsvp", type=int, nargs="+", default=[], help="ID registrací")
        parser.add_argument("--event", type=int, nargs="+", default=[], help="ID akcí")
        parser.add_argument("--apply", action="store_true", help="Opravdu zapsat (jinak jen výpis)")

    def handle(self, *args, **opts):
        from events.models import RSVP

        if not opts["rsvp"] and not opts["event"]:
            raise CommandError("Zadej --rsvp nebo --event (plošný backfill není podporován).")
        qs = (
            RSVP.objects.filter(status=RSVP.STATUS_YES, user__isnull=False)
            .filter(Q(pk__in=opts["rsvp"]) | Q(event_id__in=opts["event"]))
            .select_related("event__workspace", "user")
            .order_by("pk")
        )
        pending = 0
        created = 0
        for rsvp in qs:
            missing = missing_workspaces(rsvp)
            if not missing:
                continue
            pending += len(missing)
            ids = [ws.pk for ws in missing]
            if opts["apply"]:
                done = ensure_rsvp_memberships(rsvp)
                created += len(done)
                self.stdout.write(f"rsvp={rsvp.pk} doplněno workspace_ids={done}")
            else:
                self.stdout.write(f"rsvp={rsvp.pk} chybí workspace_ids={ids}")
        mode = "zapsáno" if opts["apply"] else "jen výpis"
        self.stdout.write(f"Hotovo ({mode}): chybějících={pending}, doplněno={created}")
