"""Event + RSVP views."""
from __future__ import annotations

import contextlib
import secrets

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from accounts.light_user import ExistingVerifiedUserError, create_light_user
from accounts.models import User
from communities.models import Community
from workspaces.models import Workspace

from .models import (
    RSVP,
    Event,
    EventCosting,
    EventCostItem,
    EventFeedback,
    EventImage,
    EventLink,
)
from .permissions import (
    can_manage_event,
    is_workspace_owner,
    is_workspace_super_admin,
)
from .serializers import (
    EventImageSerializer,
    EventPublicSerializer,
    EventSummarySerializer,
    EventWriteSerializer,
    MyRSVPSerializer,
    RSVPCreateSerializer,
    RSVPSerializer,
)
from .tasks import (
    fan_out_event_cancellation_task,
    send_rsvp_confirmation_task,
)


def _load_published_event(workspace_slug: str, event_slug: str):
    """Return the event if it's reachable under this workspace slug.

    Events live in one primary workspace but can be shared into many
    others (Event.shared_workspaces m2m). The URL /<slug>/e/<event>/
    must work for either path — otherwise clicking an event from a
    community that shares it produces a confused 404. We match by
    primary workspace OR shared, falling back to the event's primary
    workspace URL when only the shared path was requested.

    Workspace slug alias (2026-09-11 hotfix): když přijde starý
    workspace slug (typicky `personal-<id>` před cleanup migrací),
    přeložíme ho na canonical přes WorkspaceSlugAlias předtím, než
    hledáme event. Bez tohoto všechny sdílené linky vypadající jako
    `/personal-25/e/…` padaly do 404.

    Event slug alias fallback: pokud přímý match selže i po
    workspace alias resolution, hledáme v EventSlugAlias — když
    owner přejmenoval event slug, staré URL vede na alias a resolved
    event má aktuální canonical slug. Frontend detekuje rozdíl v
    response payloadu a 308 redirect-uje.
    """
    from django.db.models import Q as DQ

    from workspaces.models import Workspace, WorkspaceSlugAlias

    from .models import EventSlugAlias

    # Workspace alias resolution: pokud přímý slug není hit, zkusíme
    # alias tabulku a použijeme canonical slug pro zbytek dotazů.
    ws_slugs_to_try = [workspace_slug]
    if not Workspace.objects.filter(slug=workspace_slug).exists():
        ws_alias = (
            WorkspaceSlugAlias.objects.select_related("workspace")
            .filter(old_slug=workspace_slug)
            .first()
        )
        if ws_alias is not None:
            ws_slugs_to_try.append(ws_alias.workspace.slug)

    event = (
        Event.objects.select_related("workspace")
        .filter(slug=event_slug)
        .filter(
            DQ(workspace__slug__in=ws_slugs_to_try)
            | DQ(shared_workspaces__slug__in=ws_slugs_to_try)
        )
        .first()
    )
    if event is not None:
        return event

    alias = (
        EventSlugAlias.objects.select_related(
            "event", "event__workspace"
        )
        .filter(
            workspace__slug__in=ws_slugs_to_try, old_slug=event_slug
        )
        .first()
    )
    if alias is None:
        return None
    return alias.event


def _render_public_event(event: Event, request: Request) -> Response:
    """Common event landing response — draft placeholder or full serializer.
    Shared between the legacy `/{ws}/e/{slug}/` endpoint and the new
    `/e/{public_id}/` canonical share URL."""
    if event.status == Event.STATUS_DRAFT and not can_manage_event(
        request.user, event
    ):
        return Response(
            {
                "is_draft_preview": True,
                "title": event.title,
                "workspace_name": event.workspace.name,
                "workspace_slug": event.workspace.slug,
                "workspace_logo_url": (
                    event.workspace.logo.url
                    if event.workspace.logo
                    else None
                ),
            },
            status=status.HTTP_200_OK,
        )

    serializer = EventPublicSerializer(event, context={"request": request})
    payload = serializer.data
    if request.user.is_authenticated:
        my_rsvp = (
            RSVP.objects.filter(event=event, user=request.user).first()
        )
        payload["my_rsvp"] = (
            MyRSVPSerializer(my_rsvp).data if my_rsvp else None
        )
        payload["i_am_owner"] = can_manage_event(request.user, event)
    else:
        payload["i_am_owner"] = False
    return Response(payload)


@api_view(["GET"])
@permission_classes([AllowAny])
def public_event_ics(request: Request, public_id: str) -> Response:
    """Veřejný .ics download — link v potvrzovacím mailu, který funguje
    v Outlook mobile / webmailu tam, kde attachment neumí být přidán
    do jiného než defaultního kalendáře.

    UID je generic per-event (bez user_id), aby odkaz šel sdílet i mimo
    mail — kdyby to byl per-RSVP UID, dvě sdílení by v jednom kalendáři
    kolidovala. Uživatel s attachmentem má stále per-user UID (upsert
    při update), takže dva odlišné UIDy si nekopnou.
    """
    from django.http import HttpResponse

    from .calendar import build_ics

    event = (
        Event.objects.select_related("workspace")
        .filter(public_id=public_id, deleted_at__isnull=True)
        .first()
    )
    if event is None:
        return Response(
            {"detail": "Event not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
    body = build_ics(event, rsvp=None)
    response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'inline; filename="{public_id}.ics"'
    response["Cache-Control"] = "public, max-age=300"
    return response


@api_view(["GET"])
@permission_classes([AllowAny])
def public_event_by_hash(request: Request, public_id: str) -> Response:
    """Canonical share URL `/e/<public_id>/` — 2026-09-11 redesign.
    Krátký hash je stabilní přes rename, žije mimo workspace slug
    namespace, vejde se do 20-znakového URL. Staré `/<ws>/e/<slug>`
    routes zůstávají funkční přes public_event níže."""
    event = (
        Event.objects.select_related("workspace")
        .filter(public_id=public_id)
        .first()
    )
    if event is None:
        return Response(
            {"detail": "Event not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
    return _render_public_event(event, request)


@api_view(["GET"])
@permission_classes([AllowAny])
def public_event(request: Request, workspace_slug: str, event_slug: str) -> Response:
    """Public event landing-page data (PRD §4.5).

    Legacy vzorec `/api/events/<ws>/<event>/` — resolvuje workspace i
    event slug přes aliasy. Nový klient sdílí přes public_id (viz
    `public_event_by_hash`), payload nese `public_id`, aby si frontend
    mohl 308 na canonical URL sáhnout.
    """
    event = _load_published_event(workspace_slug, event_slug)
    if event is None:
        return Response(
            {"detail": "Event not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
    return _render_public_event(event, request)


# Guest user helper je sdílený s community-join flow — bydlí v
# `accounts.light_user`. Import viz nahoru.


@api_view(["POST"])
@permission_classes([AllowAny])
def rsvp_event(request: Request, workspace_slug: str, event_slug: str) -> Response:
    """Public RSVP submission (PRD §4.6)."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None:
        return Response(
            {"detail": "Event not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if not event.is_open_for_rsvp:
        return Response(
            {
                "detail": (
                    "This event is not currently accepting registrations."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    serializer = RSVPCreateSerializer(
        data=request.data,
        context={"event_sections": event.effective_questionnaire_sections},
    )
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data

    user = request.user if request.user.is_authenticated else None
    if user is None:
        account = data.get("account") or {}
        # Telefon je globálně povinný (user 2026-09-10). Organizátor
        # musí mít možnost okamžitě zavolat, pokud účastník třeba
        # nedorazí. Per-event toggle na modelu (`require_phone_on_rsvp`)
        # zůstává jako dead field; frontend/backend ho ignorují.
        if not (account.get("phone") or "").strip():
            return Response(
                {
                    "account": {
                        "phone": (
                            "Telefon je povinný pro případ nouze — "
                            "organizátor tě musí umět kontaktovat."
                        ),
                    },
                    "code": "phone_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            user = create_light_user(account)
        except ExistingVerifiedUserError:
            # Frontend ten kód detekuje a ukáže "Tento e-mail už má účet,
            # přihlas se" link. Nezakládáme cizímu uživateli session ani
            # nezavoláme jakoukoli akci, která by jeho data změnila.
            return Response(
                {
                    "account": {
                        "email": (
                            "Tento e-mail už má účet. Přihlas se, prosím."
                        ),
                    },
                    "code": "email_has_account",
                },
                status=status.HTTP_409_CONFLICT,
            )
        if user is None:
            return Response(
                {
                    "account": (
                        "Email, first_name, and last_name are required when "
                        "registering without an account."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Žádný auto-login — guest RSVP zůstává guest. Pokud chce user
        # spravovat svoje registrace, projde signup flow s tím samým
        # e-mailem.
    else:
        # Authenticated user musí mít v profilu telefon. Frontend RSVP
        # form ho vynucuje přes samostatný phone card (viz
        # apps/web/app/[slug]/e/[eventSlug]/rsvp/page.tsx) a ukládá ho
        # na profil ještě před RSVP submitem. Backend safety net —
        # když projde direct API call nebo starý klient, blokujeme.
        if not (user.phone or "").strip():
            return Response(
                {
                    "detail": (
                        "Nemáš v profilu telefon. Doplň ho v Nastavení "
                        "profilu a zkus přihlášku znovu — organizátor ho "
                        "potřebuje pro případ nouze."
                    ),
                    "code": "phone_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    try:
        rsvp = RSVP.create_for_event(
            event=event,
            user=user,
            questionnaire_answers=data["answers"],
        )
    except DjangoValidationError as e:
        return Response(
            {"detail": e.messages[0] if e.messages else str(e)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Fire-and-forget confirmation email. Slight race vs. DB commit is fine:
    # the Celery broker latency is longer than the request commit.
    send_rsvp_confirmation_task.delay(rsvp.pk)

    # Organizer notification — mail + bell + push všem tvůrcům (owner +
    # EventCollaborators). Bez tohoto Olaf reálně nevěděl o dítěti,
    # které se přihlásilo v den akce a přišlo na místo (report 2026-09-25).
    # Best-effort — RSVP samotné už je uložené, případný fail fan-outu
    # nesmí uživateli položit submit.
    import contextlib
    with contextlib.suppress(Exception):
        from .notifications import notify_rsvp_created

        notify_rsvp_created(rsvp)

    return Response(
        MyRSVPSerializer(rsvp, context={"request": request}).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def cancel_my_rsvp(request: Request, workspace_slug: str, event_slug: str) -> Response:
    event = _load_published_event(workspace_slug, event_slug)
    if event is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    try:
        rsvp = RSVP.objects.get(event=event, user=request.user)
    except RSVP.DoesNotExist:
        return Response(
            {"detail": "You have no RSVP for this event."},
            status=status.HTTP_404_NOT_FOUND,
        )

    rsvp.cancel(reason=RSVP.CANCELLATION_SELF)

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_RSVP_CANCEL,
        workspace=event.workspace,
        target_type="rsvp",
        target_id=rsvp.pk,
        summary=f"Zrušil přihlášku na akci „{event.title}”.",
    )

    # Informativní e-mail "registrace zrušena" — closing-the-loop.
    # Best-effort: pokud send selže, cancel sám už proběhl a my
    # nechceme spadnout 500.
    with contextlib.suppress(Exception):
        from .emails import send_rsvp_cancellation

        send_rsvp_cancellation(rsvp, cancelled_by_owner=False)

    return Response(MyRSVPSerializer(rsvp, context={"request": request}).data)


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def cancel_rsvp_by_token(request: Request) -> Response:
    """Magic-link cancel pro guest RSVP.

    Anon registranti nemají session — confirmation e-mail proto obsahuje
    odkaz `…/rsvp/cancel?token=<UUID>` který směřuje na frontend page;
    page volá tenhle endpoint a vrátí status. GET = jen vrátí info o
    RSVP (event title, status), aby se page mohla zeptat na potvrzení;
    POST = sám cancel + audit zápis (`removed_by_self_via_token`).
    Idempotentní — opakovaný POST už-cancelled RSVP vrátí 200.

    Token nese plnou autoritu cancel-u na ten konkrétní RSVP — proto
    UUID v4 (122 bits entropy) místo nějakého kratšího hash-e.
    """
    token = (request.query_params.get("token") or request.data.get("token") or "").strip()
    if not token:
        return Response(
            {"detail": "Missing token."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        rsvp = RSVP.objects.select_related("event", "event__workspace", "user").get(
            cancel_token=token
        )
    except (RSVP.DoesNotExist, DjangoValidationError, ValueError):
        # ValueError padá pro malformed UUID; DoesNotExist pro neznámý.
        # Oba mappnem na 404 — nesplývají info "token existuje vs. ne",
        # což omezuje value bruteforce-em za nulu.
        return Response(
            {"detail": "Invalid token."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        return Response(
            {
                "event_title": rsvp.event.title,
                "event_starts_at": rsvp.event.starts_at.isoformat(),
                "workspace_name": rsvp.event.workspace.name,
                "status": rsvp.status,
                "user_name": rsvp.user.get_full_name() if rsvp.user else "",
            }
        )

    # POST → cancel + audit (idempotentní).
    if rsvp.status != RSVP.STATUS_CANCELLED:
        rsvp.cancel(reason=RSVP.CANCELLATION_BY_TOKEN)

        from audit.models import AuditLog
        from audit.services import log as audit_log

        audit_log(
            actor=rsvp.user,
            action=AuditLog.ACTION_RSVP_CANCEL,
            workspace=rsvp.event.workspace,
            target_type="rsvp",
            target_id=rsvp.pk,
            summary=(
                f'Zrušil registraci na akci „{rsvp.event.title}” '
                f'přes magic-link z e-mailu.'
            ),
            payload={"event_slug": rsvp.event.slug, "via_token": True},
        )

        with contextlib.suppress(Exception):
            from .emails import send_rsvp_cancellation

            send_rsvp_cancellation(rsvp, cancelled_by_owner=False)

    return Response({"status": rsvp.status})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_events(request: Request) -> Response:
    """Events the current user is RSVP-ed to (any non-cancelled status).
    Soft-deleted events are hidden — the owner's Trash decision needs
    to be respected on the participant dashboard too."""
    rsvps = (
        RSVP.objects.filter(user=request.user)
        .exclude(status=RSVP.STATUS_CANCELLED)
        .filter(event__deleted_at__isnull=True)
        .select_related("event", "event__workspace")
        .order_by("event__starts_at")
    )
    serializer = EventSummarySerializer(
        [r.event for r in rsvps], many=True, context={"request": request}
    )
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def owner_events(request: Request) -> Response:
    """Events the current user manages — workspace owner/admin scope,
    plus events where they're an explicit EventCollaborator (co-creator)."""
    from django.db.models import Q

    from .models import EventCollaborator

    managed_ws_ids = list(
        Workspace.objects.filter(
            members__user=request.user,
            members__role__in=["owner", "admin"],
        )
        .values_list("id", flat=True)
        .distinct()
    )
    collab_event_ids = list(
        EventCollaborator.objects.filter(user=request.user)
        .values_list("event_id", flat=True)
        .distinct()
    )
    events = (
        Event.objects.filter(
            Q(workspace_id__in=managed_ws_ids) | Q(id__in=collab_event_ids)
        )
        .select_related("workspace")
        .order_by("-starts_at")
        .distinct()
    )
    serializer = EventSummarySerializer(
        events, many=True, context={"request": request}
    )
    return Response(serializer.data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def ingest_event_from_source(request: Request) -> Response:
    """Extract a draft Event payload from a Notion URL.

    Uses the calling user's stored Notion + Anthropic credentials
    (see /api/auth/me/integrations/). Returns the parsed draft so
    the frontend can mount it in the standard event-create form for
    the owner to review + edit before persisting — we never auto-
    save, AI extracts are fallible.

    Errors map to:
      400 — bad URL, integration missing on this account, page
            invisible to the integration, page empty, LLM didn't
            return JSON.
      502 — upstream Notion or Anthropic API failure (transient).
    """
    from accounts.integrations import safe_decrypt_token

    from .notion_ingest import IngestError, ingest_event_from_notion_url

    url = (request.data.get("url") or "").strip()
    if not url:
        return Response(
            {"url": "URL je povinná."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    notion_token = safe_decrypt_token(
        request.user.notion_integration_token_encrypted
    )
    anthropic_key = safe_decrypt_token(
        request.user.anthropic_api_key_encrypted
    )
    if not notion_token:
        return Response(
            {
                "detail": (
                    "Nemáš připojený Notion. Otevři /settings/integrace "
                    "a vlož svůj Notion integration token."
                ),
                "missing": "notion",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not anthropic_key:
        return Response(
            {
                "detail": (
                    "Nemáš připojený Anthropic API key. Otevři "
                    "/settings/integrace a vlož svůj klíč."
                ),
                "missing": "anthropic",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        draft = ingest_event_from_notion_url(url, notion_token, anthropic_key)
    except IngestError as e:
        return Response(
            {"detail": str(e)},
            status=e.status_code,
        )

    # Idempotency: if this Notion page already produced an event in any
    # workspace the caller owns/admins, return a pointer so the frontend
    # can offer "update existing" vs "create new". The external_ref
    # convention here is `notion:<32-hex>`. Sites that import via the
    # /import/ endpoint use other prefixes (mountain-guide → no prefix
    # for now), so we don't collide.
    page_id = draft.get("notion_page_id") or ""
    existing: dict | None = None
    if page_id:
        from workspaces.models import WorkspaceMember

        managed_ws_ids = list(
            WorkspaceMember.objects.filter(
                user=request.user,
                role__in=[
                    WorkspaceMember.ROLE_OWNER,
                    WorkspaceMember.ROLE_ADMIN,
                ],
            ).values_list("workspace_id", flat=True)
        )
        existing_event = (
            Event.objects.filter(
                external_ref=f"notion:{page_id}",
                workspace_id__in=managed_ws_ids,
            )
            .select_related("workspace")
            .first()
        )
        if existing_event is not None:
            existing = {
                "id": existing_event.pk,
                "slug": existing_event.slug,
                "title": existing_event.title,
                "status": existing_event.status,
                "workspace_slug": existing_event.workspace.slug,
            }
    draft["existing_event"] = existing
    return Response(draft)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_event(request: Request, workspace_slug: str) -> Response:
    """Owner-only create. The workspace is identified by URL slug."""
    from workspaces.models import Workspace

    try:
        workspace = Workspace.objects.get(slug=workspace_slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not is_workspace_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    serializer = EventWriteSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    # Reject slug collision within workspace explicitly (nicer than IntegrityError).
    if Event.objects.filter(
        workspace=workspace, slug=serializer.validated_data["slug"]
    ).exists():
        return Response(
            {"slug": "Event s tímto slug už ve workspace existuje."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    community_slugs = serializer.validated_data.pop("community_slugs", None)
    shared_workspace_slugs = serializer.validated_data.pop(
        "shared_workspace_slugs", None
    )
    event = serializer.save(workspace=workspace)
    if community_slugs is not None:
        _set_event_communities(event, community_slugs)
    if shared_workspace_slugs is not None:
        _set_event_shared_workspaces(
            event, shared_workspace_slugs, requesting_user=request.user
        )

    # Auto-registrace tvůrce jako organizátor. Bez tohohle by owner musel
    # jít na public stránku, přihlásit se, a teprve pak by viděl vlastní
    # akci v „Mé akce" + měl přístup na nástěnku. Owner je workspace_admin,
    # takže create_for_event ho pošle rovnou do STATUS_YES a nastaví
    # is_organizer=True (viz models.py:743). Auto-RSVP je convenience —
    # capacity=0 v draftu apod. by mohlo hodit ValidationError; owner
    # může dodělat ručně, takže selhání nezastavuje create akce.
    import contextlib

    with contextlib.suppress(Exception):
        RSVP.create_for_event(
            event=event, user=request.user, questionnaire_answers={}
        )

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_CREATE,
        workspace=workspace,
        target_type="event",
        target_id=event.pk,
        summary=f'Vytvořil akci „{event.title}”',
        payload={"event_slug": event.slug, "status": event.status},
    )

    # Akce založená rovnou jako zveřejněná (přes API; web zakládá koncept)
    # → stejná notifikace „nová akce v komunitě" jako při zveřejnění
    # úpravou (update_event). Deduplikace a preference řeší
    # notify_event_available_in_workspaces.
    if event.status == Event.STATUS_PUBLISHED:
        from .notifications import notify_event_available_in_workspaces

        target_ids = {event.workspace_id, *event.shared_workspaces.values_list("id", flat=True)}
        with contextlib.suppress(Exception):
            notify_event_available_in_workspaces(
                event, sorted(target_ids), actor=request.user
            )

    return Response(
        EventPublicSerializer(event, context={"request": request}).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def import_schema(request: Request) -> Response:
    """JSON Schema document describing the import payload + block types.

    Public so external clients (Claude Code skills, CLI tools) can fetch
    it at build time without provisioning a token first. Read-only and
    cheap — no need for auth here.
    """
    from .import_schema import EVENT_IMPORT_SCHEMA

    return Response(EVENT_IMPORT_SCHEMA)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def import_event(request: Request, workspace_slug: str) -> Response:
    """Idempotent JSON import from an external source.

    Designed for power-users who prepare an event in a sibling project
    (e.g. the "mountain-guide" Claude Code project) and want to publish
    it into OLAF with a single curl. The payload looks like a full
    EventWriteSerializer body — title, slug, dates, location, capacity,
    pricing, and the `blocks` list rendered on the landing page.

    Behaviour:
      * Always lands as status=draft. The endpoint never publishes
        directly; the owner reviews and flips the status in
        /tvurce/events/<slug>/edit. Keeps the public site safe from a
        misconfigured skript.
      * Idempotent on `external_ref`: a stable string picked by the
        caller per event source (e.g. "beskydy-spring-camp-2026"). A
        re-import with the same ref under the same workspace updates
        the existing event in place. Omitted ref → always create.
      * Auth via session OR Bearer token (accounts.APIToken). Permission
        is workspace owner/admin — same as the standard create endpoint.

    Response:
      201 created (or 200 updated) →
        {event_id, workspace_slug, event_slug, external_ref, status,
         created: bool, edit_url, public_url}
      400 — bad payload (slug/block validation messages).
      403 — caller isn't an owner/admin of this workspace.
      404 — workspace slug doesn't exist.
    """
    from django.conf import settings as dj_settings

    try:
        workspace = Workspace.objects.get(slug=workspace_slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not is_workspace_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    # Copy payload so we can pop our idempotency key + force draft status
    # without mutating request.data (which DRF sometimes treats as
    # immutable depending on the parser).
    data = dict(request.data.items())
    raw_ref = data.pop("external_ref", "")
    if raw_ref is None:
        raw_ref = ""
    if not isinstance(raw_ref, str):
        return Response(
            {"external_ref": "Musí být řetězec."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    external_ref = raw_ref.strip()
    if len(external_ref) > 120:
        return Response(
            {"external_ref": "Max 120 znaků."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Importer must NEVER publish. Owner flips the gate in the UI.
    data["status"] = Event.STATUS_DRAFT

    existing = None
    if external_ref:
        existing = Event.objects.filter(
            workspace=workspace, external_ref=external_ref
        ).first()

    if existing is not None:
        serializer = EventWriteSerializer(
            existing, data=data, partial=True, context={"request": request}
        )
    else:
        serializer = EventWriteSerializer(
            data=data, context={"request": request}
        )
    serializer.is_valid(raise_exception=True)

    # Slug collision check — only relevant on create. An update keeps
    # the existing event row, which already owns its slug.
    if existing is None:
        new_slug = serializer.validated_data.get("slug")
        if new_slug and Event.objects.filter(
            workspace=workspace, slug=new_slug
        ).exists():
            return Response(
                {"slug": "Event s tímto slug už ve workspace existuje."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    community_slugs = serializer.validated_data.pop("community_slugs", None)
    shared_workspace_slugs = serializer.validated_data.pop(
        "shared_workspace_slugs", None
    )

    if existing is not None:
        event = serializer.save()
    else:
        event = serializer.save(
            workspace=workspace, external_ref=external_ref
        )

    if community_slugs is not None:
        _set_event_communities(event, community_slugs)
    if shared_workspace_slugs is not None:
        _set_event_shared_workspaces(
            event, shared_workspace_slugs, requesting_user=request.user
        )

    from audit.models import AuditLog
    from audit.services import log as audit_log

    was_created = existing is None
    audit_log(
        actor=request.user,
        action=(
            AuditLog.ACTION_EVENT_CREATE
            if was_created
            else AuditLog.ACTION_EVENT_UPDATE
        ),
        workspace=workspace,
        target_type="event",
        target_id=event.pk,
        summary=(
            f'Import: vytvořil akci „{event.title}” z externího zdroje'
            if was_created
            else f'Import: aktualizoval akci „{event.title}” z externího zdroje'
        ),
        payload={
            "event_slug": event.slug,
            "external_ref": external_ref,
            "source": "import_endpoint",
        },
    )

    frontend_url = dj_settings.FRONTEND_URL.rstrip("/")
    return Response(
        {
            "event_id": event.pk,
            "workspace_slug": workspace.slug,
            "event_slug": event.slug,
            "external_ref": external_ref,
            "status": event.status,
            "created": was_created,
            "edit_url": f"{frontend_url}/tvurce/events/{event.slug}/edit",
            "public_url": f"{frontend_url}/{workspace.slug}/e/{event.slug}",
        },
        status=(
            status.HTTP_201_CREATED if was_created else status.HTTP_200_OK
        ),
    )


def _set_event_communities(event: Event, community_slugs: list[str]) -> None:
    """Set the event's communities m2m to exactly the matching communities
    in the event's workspace. Silently drops slugs that don't match a
    community in this workspace (UI is the right place to surface that)."""
    if not community_slugs:
        event.communities.clear()
        return
    matches = Community.objects.filter(
        workspace=event.workspace, slug__in=community_slugs
    )
    event.communities.set(matches)


def _set_event_shared_workspaces(
    event: Event, workspace_slugs: list[str], *, requesting_user
) -> None:
    """Replace shared_workspaces with the given slugs.

    Akceptuje jakoukoliv komunitu, ve které má requesting_user
    permission ke sdílení events:
      - role OWNER nebo ADMIN — vždy,
      - role MEMBER — jen pokud má komunita
        `event_sharing_policy=members`.

    Personal workspace + primary workspace eventu se přeskakují
    (primary už je via FK, personal nemá smysl ve share linku).
    """
    from workspaces.models import Workspace, WorkspaceMember

    if not workspace_slugs:
        event.shared_workspaces.clear()
        return

    # Mapa user-ových workspace memberships → role. Jen aktivní členství:
    # pending (žádost) ani removed do komunity sdílet nesmí.
    memberships = (
        WorkspaceMember.objects.filter(
            user=requesting_user, status=WorkspaceMember.STATUS_ACTIVE
        )
        .select_related("workspace")
    )
    role_by_slug: dict[str, str] = {
        m.workspace.slug: m.role for m in memberships
    }
    workspace_by_slug: dict[str, Workspace] = {
        m.workspace.slug: m.workspace for m in memberships
    }

    target_slugs: list[str] = []
    for slug in workspace_slugs:
        if slug == event.workspace.slug:
            continue
        role = role_by_slug.get(slug)
        if not role:
            continue
        ws = workspace_by_slug[slug]
        if ws.is_personal:
            continue
        if role in (
            WorkspaceMember.ROLE_OWNER,
            WorkspaceMember.ROLE_ADMIN,
        ) or ws.event_sharing_policy == Workspace.EVENT_SHARING_MEMBERS:
            target_slugs.append(slug)

    matches = Workspace.objects.filter(slug__in=target_slugs)
    event.shared_workspaces.set(matches)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def link_event_to_notion(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Bind a manually-created event to a Notion page so the standard
    sync flow can take over.

    Sister endpoint to `sync_event_from_source` — that one re-reads an
    already-bound page; this one is what you call once when the event
    was typed up by hand and the owner now wants to fold in a Notion
    page as the source of truth. Stores `external_ref="notion:<id>"`,
    after which the UI exposes the "Aktualizovat z Notion" button on
    the same edit page.

    Body: `{ "url": "<notion page URL or bare page id>" }`.

    Errors:
      400 — missing/unparseable URL, event already bound to a Notion
            page, page id in use by another event in this workspace
      403 — caller can't manage this event
      404 — event not found
    """
    from .notion_ingest import extract_notion_page_id

    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    # Re-linking is allowed when the caller explicitly opts in. UI
    # surface: a "Změnit propojení" button next to "Aktualizovat z Notion"
    # opens the same input form with `replace=true` so the owner can
    # point at a different Notion page (the source moved, organiser
    # forked the canonical doc, etc.). Without the flag we keep the
    # safety net so a stray POST can't silently overwrite the ref.
    allow_replace = bool(request.data.get("replace"))
    if (event.external_ref or "").startswith("notion:") and not allow_replace:
        return Response(
            {
                "detail": (
                    "Akce už je propojená s Notion stránkou. "
                    "Použij „Aktualizovat z Notion“, nebo přidej "
                    "{\"replace\": true} pro výměnu odkazu."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    url = (request.data.get("url") or "").strip()
    if not url:
        return Response(
            {"url": "Vlož URL Notion stránky."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    page_id = extract_notion_page_id(url)
    if not page_id:
        return Response(
            {
                "url": (
                    "Nepoznal jsem v URL Notion page id. "
                    "Otevři stránku v Notion → ⋯ → Copy link."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    ref = f"notion:{page_id}"
    collision = (
        Event.objects.filter(
            workspace=event.workspace, external_ref=ref
        )
        .exclude(pk=event.pk)
        .first()
    )
    if collision is not None:
        return Response(
            {
                "detail": (
                    f"Tahle Notion stránka už je propojená s akcí "
                    f"„{collision.title}“ ({collision.slug})."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    previous_ref = event.external_ref or ""
    event.external_ref = ref
    event.save(update_fields=["external_ref"])

    from audit.models import AuditLog
    from audit.services import log as audit_log

    is_replace = previous_ref.startswith("notion:") and previous_ref != ref
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_UPDATE,
        workspace=event.workspace,
        target_type="event",
        target_id=event.pk,
        summary=(
            f'Změnil Notion propojení akce „{event.title}”'
            if is_replace
            else f'Propojil akci „{event.title}” s Notion stránkou'
        ),
        payload={
            "event_slug": event.slug,
            "external_ref": ref,
            "previous_external_ref": previous_ref or None,
        },
    )

    return Response(
        EventPublicSerializer(event, context={"request": request}).data
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_event_from_source(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Re-read the bound Notion page and apply the new content to an
    existing event. One-click counterpart to the create-from-source
    flow — the user pressed "Aktualizovat z Notion" on the event edit
    page, we look up the source page id stored in `external_ref`, run
    the same ingest pipeline, and PATCH the event in place.

    Idempotent. Keeps slug, status, RSVPs, payments, communities, and
    every field the ingest doesn't extract (capacity overrides typed
    by the organiser stay; only fields Claude actually returns get
    overwritten).

    Errors:
      400 — event has no `notion:<page_id>` ref / Notion or Anthropic
            token missing / Notion page empty / Claude JSON malformed
      403 — caller can't manage this event
      404 — event not found
      502 — upstream Notion or Anthropic transient failure
    """
    from accounts.integrations import safe_decrypt_token

    from .notion_ingest import IngestError, ingest_event_from_page_id

    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    ref = event.external_ref or ""
    if not ref.startswith("notion:"):
        return Response(
            {
                "detail": (
                    "Tato akce nemá vázanou Notion stránku. "
                    "Otevři „Vytvořit z odkazu“, paste URL a sync ji "
                    "tímhle tlačítkem napříště."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    page_id = ref[len("notion:") :].strip()
    if not page_id:
        return Response(
            {"detail": "external_ref má prefix 'notion:' ale prázdné ID."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    notion_token = safe_decrypt_token(
        request.user.notion_integration_token_encrypted
    )
    anthropic_key = safe_decrypt_token(
        request.user.anthropic_api_key_encrypted
    )
    if not notion_token:
        return Response(
            {
                "detail": (
                    "Nemáš připojený Notion. Otevři /settings/integrace "
                    "a vlož svůj Notion integration token."
                ),
                "missing": "notion",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not anthropic_key:
        return Response(
            {
                "detail": (
                    "Nemáš připojený Anthropic API key. Otevři "
                    "/settings/integrace a vlož svůj klíč."
                ),
                "missing": "anthropic",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        draft = ingest_event_from_page_id(
            page_id, notion_token, anthropic_key
        )
    except IngestError as e:
        return Response({"detail": str(e)}, status=e.status_code)

    # Apply only what Claude actually returned (drop None values so we
    # don't blank out fields the user already filled). Keep slug pinned
    # — sync must never break the public URL.
    extractable = (
        "title",
        "description",
        "starts_at",
        "ends_at",
        "location_text",
        "meeting_point_text",
        "location_url",
        "capacity",
        "price_amount",
        "price_currency",
        "price_note",
        "blocks",
    )
    patch: dict = {}
    for key in extractable:
        if key in draft and draft[key] not in (None, ""):
            patch[key] = draft[key]
    # Blocks: never patch to empty. Claude returning blocks=[] means
    # "I didn't manage to extract any" — not "wipe the landing". Owner
    # can clear blocks themselves in the builder if that's really what
    # they want. Also avoids fields_updated noise when Claude returned
    # empty blocks against an event that also had empty blocks.
    if "blocks" in patch and not patch["blocks"]:
        patch.pop("blocks")

    serializer = EventWriteSerializer(event, data=patch, partial=True)
    serializer.is_valid(raise_exception=True)
    updated_event = serializer.save()

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_UPDATE,
        workspace=event.workspace,
        target_type="event",
        target_id=event.pk,
        summary=f'Sync „{event.title}” z Notion',
        payload={
            "event_slug": event.slug,
            "source": "notion_sync",
            "fields_updated": sorted(patch.keys()),
        },
    )

    return Response(
        {
            "event_id": updated_event.pk,
            "event_slug": updated_event.slug,
            "workspace_slug": updated_event.workspace.slug,
            "fields_updated": sorted(patch.keys()),
            "notes": draft.get("notes") or [],
        }
    )


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_event(request: Request, workspace_slug: str, event_slug: str) -> Response:
    """Owner-only update."""
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    serializer = EventWriteSerializer(event, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)

    # Draft slug refresh: dokud je akce ještě draft a user nezasílá
    # explicit slug, regenerujeme slug z nového titlu. Publikované
    # akce mají slug „locked" — přejmenování jen vytvoří EventSlugAlias
    # skrz pre_save signal. User request 2026-09-11: kopie a nové
    # drafty nesmí mít v URL zbytky jako „-kopie" nebo staré názvy.
    if (
        "title" in serializer.validated_data
        and "slug" not in serializer.validated_data
        and event.status == Event.STATUS_DRAFT
    ):
        from django.utils.text import slugify

        base = slugify(serializer.validated_data["title"]) or "akce"
        candidate = base
        n = 2
        while (
            Event.objects.filter(workspace=event.workspace, slug=candidate)
            .exclude(pk=event.pk)
            .exists()
        ):
            candidate = f"{base}-{n}"
            n += 1
        if candidate != event.slug:
            serializer.validated_data["slug"] = candidate

    new_slug = serializer.validated_data.get("slug")
    if (
        new_slug
        and new_slug != event.slug
        and Event.objects.filter(workspace=event.workspace, slug=new_slug)
        .exclude(pk=event.pk)
        .exists()
    ):
        return Response(
            {"slug": "Event s tímto slug už ve workspace existuje."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    has_communities = "community_slugs" in serializer.validated_data
    community_slugs = serializer.validated_data.pop("community_slugs", None)
    has_shared = "shared_workspace_slugs" in serializer.validated_data
    shared_workspace_slugs = serializer.validated_data.pop(
        "shared_workspace_slugs", None
    )

    # Snapshot participant-visible fields BEFORE save so we can
    # diff against the post-save state and fan out a bell-feed
    # notification per active RSVPed user.
    from .notifications import (
        diff_changed_fields,
        notify_event_available_in_workspaces,
        notify_event_updated,
        snapshot_event_for_diff,
    )

    before = snapshot_event_for_diff(event)
    # Snapshot pro „nová akce v komunitě" notif — status předtím (draft
    # vs published) + set aktuálních shared_workspace ids. Diff s
    # post-save stavem řekne, jestli se má rozjet fan-out. User request
    # 2026-09-10.
    before_status = event.status
    before_shared_ids = set(
        event.shared_workspaces.values_list("id", flat=True)
    )
    event = serializer.save()

    # 2026-09-20: dřívější obousměrný sync `event.location_url` <-> Map
    # block's `map_url` byl odstraněn. User request: `location_url` je
    # odkaz na místo srazu (hero systémová dlaždice „Místo"), zatímco
    # Map block `map_url` je odkaz na trasu — mají být nezávislé.

    after = snapshot_event_for_diff(event)
    changed = diff_changed_fields(before, after)

    if has_communities:
        _set_event_communities(event, community_slugs or [])
    if has_shared:
        _set_event_shared_workspaces(
            event, shared_workspace_slugs or [], requesting_user=request.user
        )

    # Best-effort: notification fan-out runs after the structural
    # save so a failure here (e.g. the DB hiccupping on bulk_create)
    # doesn't unwind the event update itself.
    with contextlib.suppress(Exception):
        notify_event_updated(event, changed, actor=request.user)

    # „Nová akce v komunitě" notif — trigger v dvou případech:
    #  (a) event přešel do PUBLISHED. Poslat mail primary workspace
    #      i všem community shares.
    #  (b) už-published event dostal nový community share.
    # Dedup přes Notification.payload event_id (viz
    # notify_event_available_in_workspaces).
    after_status = event.status
    after_shared_ids = set(
        event.shared_workspaces.values_list("id", flat=True)
    )
    just_published = (
        before_status != Event.STATUS_PUBLISHED
        and after_status == Event.STATUS_PUBLISHED
    )
    newly_shared_ids = after_shared_ids - before_shared_ids
    target_workspace_ids: set[int] = set()
    if just_published:
        target_workspace_ids.add(event.workspace_id)
        target_workspace_ids |= after_shared_ids
    elif after_status == Event.STATUS_PUBLISHED and newly_shared_ids:
        target_workspace_ids |= newly_shared_ids
    if target_workspace_ids:
        with contextlib.suppress(Exception):
            notify_event_available_in_workspaces(
                event,
                list(target_workspace_ids),
                actor=request.user,
            )

    if changed:
        from audit.models import AuditLog
        from audit.services import log as audit_log

        audit_log(
            actor=request.user,
            action=AuditLog.ACTION_EVENT_UPDATE,
            workspace=event.workspace,
            target_type="event",
            target_id=event.pk,
            summary=(
                f'Upravil akci „{event.title}” — '
                f'{", ".join(changed)}'
            ),
            payload={"event_slug": event.slug, "changed_fields": changed},
        )

    return Response(EventPublicSerializer(event, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def duplicate_event(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-only: clone an event into a new Draft. Useful for recurring
    events ("we run 20 výběhů a year, mostly the same") — see PRD §4.5
    Templates (V1.5).

    New event:
    - title = original (bez "(kopie)" suffixu — status=draft badge to
      říká líp než text v názvu)
    - slug = čistý slugify(title)[-N] dedup — nikdy neobsahuje "-kopie"
      (2026-09-11 user report „run-01-kopie vypadá neprofesionálně")
    - status = draft
    - cancellation_reason = "" (start clean)
    - cover file is duplicated, not referenced
    - dates, location, content blocks, questionnaire sections — all copied
    - operational config (price, gear, risks, required docs, owner
      checklist) — copied so the new draft is workable, not empty
    - RSVPs, gallery images, co-creators — NOT copied
    """
    from django.core.files.base import ContentFile
    from django.utils.text import slugify

    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    base = slugify(event.title) or "akce"
    new_slug = base
    n = 2
    while Event.objects.filter(workspace=event.workspace, slug=new_slug).exists():
        new_slug = f"{base}-{n}"
        n += 1

    copy = Event.objects.create(
        workspace=event.workspace,
        slug=new_slug,
        title=event.title,
        description=event.description,
        starts_at=event.starts_at,
        ends_at=event.ends_at,
        tz=event.tz,
        location_text=event.location_text,
        meeting_point_text=event.meeting_point_text,
        location_url=event.location_url,
        capacity=event.capacity,
        waitlist_enabled=event.waitlist_enabled,
        visibility=event.visibility,
        status=Event.STATUS_DRAFT,
        requires_approval=event.requires_approval,
        cancellation_reason="",
        blocks=list(event.blocks or []),
        enabled_questionnaire_sections=list(
            event.enabled_questionnaire_sections or []
        ),
        price_amount=event.price_amount,
        price_currency=event.price_currency,
        price_note=event.price_note,
        payment_in_cash=event.payment_in_cash,
        billing_profile=event.billing_profile,
        recommended_gear_list=event.recommended_gear_list,
        # JSONFields — copy the value, not the reference, so editing
        # one event's list can't mutate the other's.
        risk_checklist=[dict(r) for r in (event.risk_checklist or [])],
        required_documents=[dict(d) for d in (event.required_documents or [])],
    )

    # Owner's checklist items copy too — that's the bulk of the
    # setup work, and the whole point of duplication is to skip it.
    from .models import EventChecklistItem

    bulk: list[EventChecklistItem] = []
    for item in event.checklist_items.all():
        bulk.append(
            EventChecklistItem(
                event=copy,
                title=item.title,
                description=item.description,
                category=item.category,
                done=False,
                sort_order=item.sort_order,
                remind_audience=item.remind_audience,
            )
        )
    if bulk:
        EventChecklistItem.objects.bulk_create(bulk)

    # Reset risk checklist statuses — the new event hasn't been
    # prepped yet, but the labels/categories/notes are still useful.
    if copy.risk_checklist:
        for item in copy.risk_checklist:
            item["status"] = "open"
        copy.save(update_fields=["risk_checklist"])

    # Duplicate the cover so deleting one doesn't strip the other.
    if event.cover:
        try:
            event.cover.open("rb")
            content = event.cover.read()
            filename = event.cover.name.rsplit("/", 1)[-1]
            copy.cover.save(filename, ContentFile(content), save=True)
        finally:
            event.cover.close()

    return Response(
        EventPublicSerializer(copy).data,
        status=status.HTTP_201_CREATED,
    )


GALLERY_MAX_IMAGES = 20
# Modern phone photos commonly land in the 4-10 MB range — 5 MB was rejecting
# typical uploads. Bumped to 20 MB v 06/2026 — iPhone 16 ProRAW + HEIC full-
# res atakují 15+ MB a typický owner po campu sype celou kolekci. Server-side
# downscale + JPEG re-encode v downscale_upload sníží disk footprint zpátky
# na sub-MB hodnoty, takže větší vstup nezdraží storage.
GALLERY_MAX_BYTES = 20 * 1024 * 1024


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
@parser_classes([MultiPartParser, FormParser])
def event_images(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """List (public) + upload (owner) of gallery images for an event."""
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "GET":
        qs = event.images.all()
        return Response(EventImageSerializer(qs, many=True).data)

    # POST — gallery upload. Předtím to gateoval `is_workspace_owner`,
    # což ale vyloučí EventCollaborators (co-creators) → 403 i pro
    # legitimní spolutvůrce. Sjednoceno s ostatními event-management
    # endpointy které používají `can_manage_event` (workspace
    # owner/admin OR explicit collaborator).
    if not request.user.is_authenticated or not can_manage_event(
        request.user, event
    ):
        return Response(status=status.HTTP_403_FORBIDDEN)

    upload = request.FILES.get("image")
    if not upload:
        return Response(
            {"image": "Soubor je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if upload.size > GALLERY_MAX_BYTES:
        mb = GALLERY_MAX_BYTES // (1024 * 1024)
        return Response(
            {"detail": f"Obrázek je moc velký — maximum je {mb} MB."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if event.images.count() >= GALLERY_MAX_IMAGES:
        return Response(
            {"detail": f"Maximum je {GALLERY_MAX_IMAGES} obrázků v galerii."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    next_order = (
        event.images.order_by("-sort_order").values_list("sort_order", flat=True).first()
        or 0
    ) + 1
    # Phones upload 3-5 MB JPEGs at 4000+ px; an event landing with
    # 20 of those is multiple megabytes per pageview. Downscale to
    # 1600px on the long side + re-encode JPEG at quality 82 before
    # we persist, keeping the original aspect ratio. Result: 200-400
    # KB per image, fast load on 4G + PWA.
    from .image_utils import UnsupportedImageError

    try:
        processed = _downscale_upload(upload)
    except UnsupportedImageError as exc:
        return Response(
            {"image": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    img = EventImage.objects.create(
        event=event,
        image=processed,
        alt_text=request.data.get("alt_text", "") or "",
        sort_order=next_order,
    )
    return Response(
        EventImageSerializer(img).data,
        status=status.HTTP_201_CREATED,
    )


def _downscale_upload(upload):
    """Backward-compat shim — keep call sites working while the shared
    helper migrates. Delegates to events.image_utils."""
    from .image_utils import downscale_upload

    return downscale_upload(upload)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def event_image_detail(
    request: Request, workspace_slug: str, event_slug: str, image_id: int
) -> Response:
    """Owner-only delete of a single gallery image."""
    try:
        img = EventImage.objects.select_related("event__workspace").get(
            event__workspace__slug=workspace_slug,
            event__slug=event_slug,
            pk=image_id,
        )
    except EventImage.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, img.event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    img.image.delete(save=False)
    img.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def event_block_image_upload(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Upload an image referenced from inside a block payload (hero cover,
    prose image, day image, …).

    Unlike `event_images`, this does NOT create an EventImage row. The file
    lands in media/events/blocks/<event-id>/ and the URL goes straight into
    the block JSON. Keeps the public gallery (event.images) from listing
    every cover photo someone uploaded for a hero block.
    """
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    upload = request.FILES.get("image")
    if not upload:
        return Response(
            {"detail": "Soubor je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if upload.size > GALLERY_MAX_BYTES:
        mb = GALLERY_MAX_BYTES // (1024 * 1024)
        return Response(
            {"detail": f"Obrázek je moc velký — maximum je {mb} MB."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from django.core.files.storage import default_storage

    # Pass through the same downscale + EXIF-rotation pipeline as the
    # gallery uploads. Předtím se file ukládal as-is → 4000+ px iPhone
    # JPEGy zpomalovaly landing + portrait fotky byly naležato.
    from .image_utils import UnsupportedImageError, downscale_upload

    try:
        processed = downscale_upload(upload)
    except UnsupportedImageError as exc:
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # downscale vždycky vrací JPEG (raise → fallback výš).
    name = f"events/blocks/{event.pk}/{secrets.token_urlsafe(12)}.jpg"
    saved_path = default_storage.save(name, processed)
    return Response(
        {"url": default_storage.url(saved_path)},
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_images_reorder(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-only reorder. Body: {"order": [3, 1, 2]} — ids in desired order."""
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    order = request.data.get("order")
    if not isinstance(order, list) or not all(isinstance(x, int) for x in order):
        return Response(
            {"order": "Očekávaný seznam celých čísel (ids)."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    existing_ids = set(event.images.values_list("id", flat=True))
    if set(order) != existing_ids:
        return Response(
            {"order": "Seznam musí obsahovat přesně všechna id obrázků akce."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    for new_pos, img_id in enumerate(order, start=1):
        EventImage.objects.filter(pk=img_id).update(sort_order=new_pos)

    qs = event.images.all()
    return Response(EventImageSerializer(qs, many=True).data)


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def event_cover(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-only cover image upload/clear. POST multipart `cover`; DELETE clears."""
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if request.method == "DELETE":
        if event.cover:
            event.cover.delete(save=False)
        event.cover = None
        event.save(update_fields=["cover", "updated_at"])
        return Response(EventPublicSerializer(event, context={"request": request}).data)

    upload = request.FILES.get("cover")
    if not upload:
        return Response(
            {"cover": "Soubor je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    max_bytes = 8 * 1024 * 1024
    if upload.size > max_bytes:
        return Response(
            {"cover": "Maximální velikost je 8 MB."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Same downscale + JPEG re-encode pipeline as the gallery uploads —
    # owners drop iPhone-original 4000+ px JPEGs in here and the public
    # landing pays the load-time cost on every visit otherwise.
    from .image_utils import UnsupportedImageError, downscale_upload

    try:
        processed = downscale_upload(upload)
    except UnsupportedImageError as exc:
        return Response(
            {"cover": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if event.cover:
        event.cover.delete(save=False)
    event.cover = processed
    event.save(update_fields=["cover", "updated_at"])
    return Response(EventPublicSerializer(event, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def cancel_event(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-only cancel. Fan-outs cancellation email to active RSVPs."""
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if event.status == Event.STATUS_CANCELLED:
        return Response(EventPublicSerializer(event, context={"request": request}).data)

    reason = (request.data.get("reason") or "").strip()
    event.status = Event.STATUS_CANCELLED
    event.cancellation_reason = reason
    event.save(update_fields=["status", "cancellation_reason", "updated_at"])

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_CANCEL,
        workspace=event.workspace,
        target_type="event",
        target_id=event.pk,
        summary=f'Zrušil akci „{event.title}”',
        payload={"event_slug": event.slug, "reason": reason},
    )

    fan_out_event_cancellation_task.delay(event.pk, reason)
    return Response(EventPublicSerializer(event, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def soft_delete_event(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner soft-deletes an event. Row is hidden from the default
    manager (so all public + admin lists stop showing it) but kept in
    the DB for 30 days so it can be restored from the Trash. After
    30 days the `events.purge_old_soft_deletes` Celery task hard-
    deletes it."""
    try:
        event = Event.all_objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)
    already_deleted = event.deleted_at is not None
    event.soft_delete(user=request.user)
    if not already_deleted:
        from audit.models import AuditLog
        from audit.services import log as audit_log

        audit_log(
            actor=request.user,
            action=AuditLog.ACTION_EVENT_SOFT_DELETE,
            workspace=event.workspace,
            target_type="event",
            target_id=event.pk,
            summary=f'Smazal akci „{event.title}” do koše',
            payload={"event_slug": event.slug},
        )
    return Response(
        EventPublicSerializer(event, context={"request": request}).data
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def restore_event(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Bring a soft-deleted event back. Only available while the row
    is still inside the 30-day retention window."""
    try:
        event = Event.all_objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)
    if event.deleted_at is None:
        return Response(
            {"detail": "Akce není smazaná."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    event.restore()
    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_RESTORE,
        workspace=event.workspace,
        target_type="event",
        target_id=event.pk,
        summary=f'Obnovil akci „{event.title}” z koše',
        payload={"event_slug": event.slug},
    )
    return Response(
        EventPublicSerializer(event, context={"request": request}).data
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def purge_event(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Hard-delete a soft-deleted event NOW (skip the 30-day wait).
    Refuses to act on a live event — purge is destructive enough that
    we want a two-step path (soft_delete → purge) every time."""
    try:
        event = Event.all_objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)
    if event.deleted_at is None:
        return Response(
            {
                "detail": (
                    "Před hard-delete musí být akce nejdřív v koši "
                    "(soft-delete)."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Capture identity BEFORE the row is gone — the audit row needs
    # to outlive its target.
    audit_ctx = {
        "event_id": event.pk,
        "event_slug": event.slug,
        "event_title": event.title,
        "workspace": event.workspace,
    }
    event.delete()
    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_PURGE,
        workspace=audit_ctx["workspace"],
        target_type="event",
        target_id=audit_ctx["event_id"],
        summary=f'Smazal akci „{audit_ctx["event_title"]}" napořád',
        payload={"event_slug": audit_ctx["event_slug"]},
    )
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def deleted_events_list(request: Request) -> Response:
    """Trash list — soft-deleted events the calling user can manage.
    Mirrors the scope of `owner_events`."""
    from django.db.models import Q

    from .models import EventCollaborator

    managed_ws_ids = list(
        Workspace.objects.filter(
            members__user=request.user,
            members__role__in=["owner", "admin"],
        )
        .values_list("id", flat=True)
        .distinct()
    )
    collab_event_ids = list(
        EventCollaborator.objects.filter(user=request.user)
        .values_list("event_id", flat=True)
        .distinct()
    )
    events = (
        Event.all_objects.filter(deleted_at__isnull=False)
        .filter(
            Q(workspace_id__in=managed_ws_ids) | Q(id__in=collab_event_ids)
        )
        .select_related("workspace", "deleted_by")
        .order_by("-deleted_at")
        .distinct()
    )
    serializer = EventSummarySerializer(
        events, many=True, context={"request": request}
    )
    return Response(serializer.data)


def _owner_event_or_403(request, workspace_slug: str, event_slug: str):
    """Resolve event + verify manager access. Workspace owner/admin OR
    explicit event co-creator. Returns (event, None) on success or
    (None, Response)."""
    from .permissions import can_manage_event

    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return None, Response(status=status.HTTP_404_NOT_FOUND)
    if not can_manage_event(request.user, event):
        return None, Response(status=status.HTTP_403_FORBIDDEN)
    return event, None


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def approve_rsvp(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Approve a pending_approval RSVP — moves to yes, or waitlist if full."""
    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        rsvp = RSVP.objects.select_related("user").get(pk=rsvp_id, event=event)
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if rsvp.status != RSVP.STATUS_PENDING_APPROVAL:
        return Response(
            {"detail": "RSVP není ve stavu pending_approval."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Capacity-aware: if at capacity AND waitlist enabled, send to waitlist.
    if event.is_at_capacity and event.waitlist_enabled:
        rsvp.status = RSVP.STATUS_WAITLIST
        rsvp.waitlist_position = RSVP._next_waitlist_position(event)
    elif event.is_at_capacity:
        return Response(
            {"detail": "Akce je naplněná a waitlist není povolený."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    else:
        rsvp.status = RSVP.STATUS_YES
        rsvp.waitlist_position = None
    rsvp.save(update_fields=["status", "waitlist_position", "updated_at"])

    send_rsvp_confirmation_task.delay(rsvp.pk)

    # In-app bell — best-effort, doesn't block on email/push pipeline.
    with contextlib.suppress(Exception):
        from .notifications import notify_rsvp_approved

        notify_rsvp_approved(rsvp)

    from audit.models import AuditLog
    from audit.services import log as audit_log

    applicant_name = rsvp.user.get_full_name() if rsvp.user else "(neznámý)"
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_RSVP_APPROVE,
        workspace=event.workspace,
        target_type="rsvp",
        target_id=rsvp.pk,
        summary=f'Schválil přihlášku {applicant_name} na „{event.title}”',
        payload={
            "event_slug": event.slug,
            "rsvp_status": rsvp.status,
        },
    )

    return Response(RSVPSerializer(rsvp, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def reject_rsvp(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Reject a pending_approval RSVP — moves to cancelled."""
    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        rsvp = RSVP.objects.select_related("user").get(
            pk=rsvp_id, event=event
        )
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if rsvp.status != RSVP.STATUS_PENDING_APPROVAL:
        return Response(
            {"detail": "RSVP není ve stavu pending_approval."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    reason = (request.data.get("reason") or "").strip()
    rsvp.cancel(reason=RSVP.CANCELLATION_OWNER)

    with contextlib.suppress(Exception):
        from .notifications import notify_rsvp_rejected

        notify_rsvp_rejected(rsvp, reason=reason)

    from audit.models import AuditLog
    from audit.services import log as audit_log

    applicant_name = rsvp.user.get_full_name() if rsvp.user else "(neznámý)"
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_RSVP_REJECT,
        workspace=event.workspace,
        target_type="rsvp",
        target_id=rsvp.pk,
        summary=f'Zamítl přihlášku {applicant_name} na „{event.title}”',
        payload={"event_slug": event.slug, "reason": reason},
    )

    return Response(RSVPSerializer(rsvp, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def remove_rsvp(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Owner-side hard-remove libovolného RSVP.

    `reject_rsvp` funguje jen na `pending_approval` (zamítnutí žádosti).
    Když ale ownerovi vznikne duplicitní účastník (přihláška dvakrát ze
    stejného telefonu / jména, badge `⚠ Duplikát?`), potřebuje ho jít
    smazat z rosteru. Tady fyzicky smažeme RSVP + EventCollaborator —
    re-přihlášení pak projde standardně schvalováním. FIFO promote
    z waitlistu se vyřeší uvnitř `delete_by_owner()`.

    User report (2026-06-24): odebrání organizátora ho přepnulo na
    cancelled, ale EventCollaborator zůstal viset → po re-přihlášce
    `get_or_create` revivnul starou RSVP s `is_organizer=True` a user
    sedl v pending_approval s edit-právy. Hard-delete tu loop láme.
    """
    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        rsvp = RSVP.objects.select_related("user").get(pk=rsvp_id, event=event)
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    # Self-protection: nikdo nesmí odebrat sám sebe přes tenhle
    # endpoint — k tomu slouží `cancel_my_rsvp` (oznámí mu cancellation
    # mail, audit log v jeho jméně). Bez tohohle gate by collaborator
    # mohl v jedné akci kliknout "remove" na svoji RSVP a vypadnout
    # bez záznamu "odebrán pořadatelem".
    if rsvp.user_id == request.user.id:
        return Response(
            {
                "detail": (
                    "Sám sebe odebrat takhle nemůžeš. Použij \"Zrušit "
                    "moji registraci\" v tvojí registraci."
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Super-admin (zakladatel workspace) je chráněn — collaborator /
    # admin ho nesmí odebrat z žádné akce. Jediný kdo to může je on
    # sám (přes vlastní cancel_my_rsvp výš). Bez tohohle by sub-
    # collaborator mohl smazat vlastníka, kterého workspace odvozuje
    # od jeho User row.
    if rsvp.user_id and is_workspace_super_admin(rsvp.user, event.workspace):
        return Response(
            {
                "detail": (
                    "Zakladatel workspace nemůže být odebrán z akce."
                ),
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    from audit.models import AuditLog
    from audit.services import log as audit_log

    participant_name = (
        rsvp.user.get_full_name() if rsvp.user else "(neznámý)"
    )
    participant_email = rsvp.user.email if rsvp.user else ""
    was_organizer = rsvp.is_organizer
    rsvp_pk_before_delete = rsvp.pk

    # Audit + email PŘED delete: snapshot zachycuje stav, mail šablona
    # potřebuje rsvp.pk pro odkazy, a po `delete_by_owner()` je objekt
    # bez pk.
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_RSVP_REJECT,
        workspace=event.workspace,
        target_type="rsvp",
        target_id=rsvp_pk_before_delete,
        summary=(
            f'Odebral účastníka „{participant_name}” z akce '
            f'„{event.title}”'
        ),
        payload={
            "event_slug": event.slug,
            "rsvp_id": rsvp_pk_before_delete,
            "removed_by_owner": True,
            "was_organizer": was_organizer,
            "participant_email": participant_email,
        },
    )

    with contextlib.suppress(Exception):
        from .emails import send_rsvp_cancellation

        send_rsvp_cancellation(rsvp, cancelled_by_owner=True)

    rsvp.delete_by_owner()

    return Response(
        {
            "removed": True,
            "rsvp_id": rsvp_pk_before_delete,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def dismiss_duplicate_hint(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Owner ručně zruší "Možný duplikát" badge na konkrétním RSVP.

    Užití: otec + syn registrovaní pod stejným jménem; nebo automatika
    triggered false-positive (např. dva lidé sdílí firemní telefon).
    Owner klikne ✕ na badgi → tady se uloží `duplicate_dismissed=True`
    a detekce dál RSVP přeskakuje. Per-event, idempotentní.
    """
    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        rsvp = RSVP.objects.select_related("user").get(pk=rsvp_id, event=event)
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not rsvp.duplicate_dismissed:
        rsvp.duplicate_dismissed = True
        rsvp.save(update_fields=["duplicate_dismissed", "updated_at"])
    return Response(RSVPSerializer(rsvp, context={"request": request}).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def participant_profile(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Owner view of a participant's profile basics (name, phone, address,
    emergency contact). Surfaces just enough for the owner to call/identify
    the person without exposing internal user fields.
    """
    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        rsvp = RSVP.objects.select_related("user").get(pk=rsvp_id, event=event)
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    user = rsvp.user
    if user is None:
        return Response(
            {"detail": "Účastník registrovaný bez účtu — profil není dostupný."},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(
        {
            "rsvp_id": rsvp.id,
            "user_id": user.id,
            "profile_slug": user.profile_slug,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "full_name": user.get_full_name() or user.email,
            "email": user.email,
            "phone": user.phone,
            "address": {
                "street": user.address_street,
                "city": user.address_city,
                "zip": user.address_zip,
                "country": user.address_country,
                # Legacy single-line, only shown when structured is empty.
                "legacy": user.address,
            },
            "emergency_contact": {
                "name": user.emergency_contact_name,
                "phone": user.emergency_contact_phone,
                "relationship": user.emergency_contact_relationship,
            },
            # RSVP-scoped data — status, platba, odpovědi z dotazníku.
            # Organizátor tak vidí kompletní „vyplněnou přihlášku" bez
            # skákání mezi rosterem a někam jinam.
            "rsvp": {
                "status": rsvp.status,
                "is_organizer": rsvp.is_organizer,
                "waitlist_position": rsvp.waitlist_position,
                "payment_status": rsvp.payment_status,
                "payment_due_amount": (
                    str(rsvp.payment_due_amount)
                    if rsvp.payment_due_amount is not None
                    else None
                ),
                "payment_currency": rsvp.payment_currency,
                "created_at": rsvp.created_at.isoformat(),
                "questionnaire_answers": rsvp.questionnaire_answers or {},
                "enabled_questionnaire_sections": (
                    event.effective_questionnaire_sections
                ),
            },
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_rsvps(request: Request, workspace_slug: str, event_slug: str) -> Response:
    """Owner-only list of RSVPs for an event (with questionnaire answers)."""
    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    # Self-heal pre-PR-#240 stav: pokud má event pending_approval RSVPs
    # pro workspace owner/admina, upgradujeme je rovnou na yes +
    # is_organizer + payment_waived. Backend od #240 je takhle nastavuje
    # přímo při create, ale starší rows zůstaly v DB. Bezpečné — owner
    # by tam nikdy neměl být v pending_approval flow.
    from workspaces.models import WorkspaceMember

    admin_user_ids = list(
        WorkspaceMember.objects.filter(
            workspace=event.workspace,
            role__in=[
                WorkspaceMember.ROLE_OWNER,
                WorkspaceMember.ROLE_ADMIN,
            ],
        ).values_list("user_id", flat=True)
    )
    if admin_user_ids:
        RSVP.objects.filter(
            event=event,
            status=RSVP.STATUS_PENDING_APPROVAL,
            user_id__in=admin_user_ids,
        ).update(
            status=RSVP.STATUS_YES,
            is_organizer=True,
            payment_status=RSVP.PAYMENT_WAIVED,
            waitlist_position=None,
        )

    rsvps = list(
        RSVP.objects.filter(event=event)
        .exclude(status=RSVP.STATUS_CANCELLED)
        .select_related("user")
        .order_by("status", "waitlist_position", "created_at")
    )
    from .duplicates import detect_duplicates

    duplicate_hints_map = detect_duplicates(rsvps)
    return Response(
        RSVPSerializer(
            rsvps,
            many=True,
            context={
                "duplicate_hints_map": duplicate_hints_map,
                "request": request,
            },
        ).data
    )


# ---------------------------------------------------------------------------
# Slice 5 — RSVP payment endpoints
# ---------------------------------------------------------------------------


def _my_rsvp_or_404(user, workspace_slug: str, event_slug: str):
    """Helper: load the current user's RSVP for an event, or return None."""
    try:
        return RSVP.objects.select_related("event", "event__workspace").get(
            event__workspace__slug=workspace_slug,
            event__slug=event_slug,
            user=user,
        )
    except RSVP.DoesNotExist:
        return None


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_rsvp_payment(request: Request, workspace_slug: str, event_slug: str) -> Response:
    """Payment instructions for the current user's RSVP.

    Returns the structured info the frontend needs to render a QR + IBAN
    + variable symbol panel. 404 when there's no RSVP, 400 when the
    event is free, 200 with the data otherwise.

    When the event is `payment_in_cash`, returns 200 with
    `payment_type="cash_on_site"` + amount only — no IBAN/QR, since
    payment happens offline on arrival.
    """
    rsvp = _my_rsvp_or_404(request.user, workspace_slug, event_slug)
    if rsvp is None:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not rsvp.event.price_amount:
        return Response(
            {"detail": "Tato akce je zdarma — žádná platba se neřeší."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if rsvp.event.payment_in_cash:
        return Response(
            {
                "payment_type": "cash_on_site",
                "status": rsvp.payment_status,
                "amount": str(
                    rsvp.payment_due_amount or rsvp.event.price_amount
                ),
                "currency": (
                    rsvp.payment_currency or rsvp.event.price_currency
                ),
                "variable_symbol": rsvp.variable_symbol,
                "iban": "",
                "bank_name": "",
                "due_days": 0,
                "qr_png_url": None,
                "message": "",
                "paid_at": rsvp.paid_at,
            }
        )

    workspace = rsvp.event.workspace
    qr_url = (
        request.build_absolute_uri(
            f"/api/events/{workspace_slug}/{event_slug}/rsvp/payment/qr.png"
        )
        if workspace.payment_iban
        else None
    )
    return Response(
        {
            "payment_type": "bank_transfer",
            "status": rsvp.payment_status,
            "amount": str(rsvp.payment_due_amount or rsvp.event.price_amount),
            "currency": rsvp.payment_currency or rsvp.event.price_currency,
            "variable_symbol": rsvp.variable_symbol,
            "iban": workspace.payment_iban,
            "bank_name": workspace.payment_bank_name,
            "due_days": workspace.payment_due_days,
            "qr_png_url": qr_url,
            "message": f"{workspace.name} — {rsvp.event.title}"[:60],
            "paid_at": rsvp.paid_at,
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_rsvp_payment_qr(
    request: Request, workspace_slug: str, event_slug: str
) -> HttpResponse:
    """Render the QR Platba PNG for the current user's RSVP. Inline image."""
    from .payments import build_qr_png, build_spayd_string

    rsvp = _my_rsvp_or_404(request.user, workspace_slug, event_slug)
    if rsvp is None or not rsvp.event.price_amount:
        return HttpResponse(status=404)

    workspace = rsvp.event.workspace
    if not workspace.payment_iban:
        return HttpResponse(status=404)

    spayd = build_spayd_string(
        iban=workspace.payment_iban,
        amount=rsvp.payment_due_amount or rsvp.event.price_amount,
        currency=rsvp.payment_currency or rsvp.event.price_currency or "CZK",
        variable_symbol=rsvp.variable_symbol,
        message=f"{workspace.name} — {rsvp.event.title}",
    )
    png = build_qr_png(spayd)
    response = HttpResponse(png, content_type="image/png")
    # Short cache: VS doesn't change, but if the owner edits the IBAN
    # mid-flight we want it to refresh quickly.
    response["Cache-Control"] = "private, max-age=300"
    return response


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def mark_rsvp_paid(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Owner action: mark an RSVP as paid (manual reconciliation in V1).

    V1.5 will replace this with a Fio bank webhook that matches incoming
    payments by variable_symbol + amount and flips the status automatically.
    """
    try:
        rsvp = RSVP.objects.select_related("event", "event__workspace").get(
            pk=rsvp_id,
            event__workspace__slug=workspace_slug,
            event__slug=event_slug,
        )
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, rsvp.event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if rsvp.payment_status == RSVP.PAYMENT_PAID:
        return Response(RSVPSerializer(rsvp, context={"request": request}).data)

    rsvp.payment_status = RSVP.PAYMENT_PAID
    rsvp.paid_at = timezone.now()
    rsvp.save(update_fields=["payment_status", "paid_at", "updated_at"])

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_RSVP_MARK_PAID,
        workspace=rsvp.event.workspace,
        target_type="rsvp",
        target_id=rsvp.pk,
        summary=(
            f"Označil/a přihlášku {rsvp.user.get_full_name() or rsvp.user.email} "
            f"na akci „{rsvp.event.title}” jako zaplacenou."
        ),
        payload={
            "amount": str(rsvp.payment_due_amount or ""),
            "currency": rsvp.payment_currency or "",
            "variable_symbol": rsvp.variable_symbol or "",
        },
    )

    # Auto-generate the invoice (Slice 8). Idempotent.
    # Don't block mark-paid on invoice issues; owner can regenerate later.
    import contextlib

    from .models import generate_invoice_for_rsvp

    with contextlib.suppress(Exception):
        generate_invoice_for_rsvp(rsvp)

    return Response(RSVPSerializer(rsvp, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def toggle_rsvp_organizer(
    request: Request, workspace_slug: str, event_slug: str, rsvp_id: int
) -> Response:
    """Flip the organizer flag on an RSVP. Body: {is_organizer: bool}.

    On → waives any pending payment + clears payment_due_amount so no
    QR / invoice is expected from this person.
    Off → recomputes payment from event price (same path as a fresh
    RSVP would take, minus changing status)."""
    try:
        rsvp = RSVP.objects.select_related("event", "event__workspace").get(
            pk=rsvp_id,
            event__workspace__slug=workspace_slug,
            event__slug=event_slug,
        )
    except RSVP.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, rsvp.event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    is_organizer = bool(request.data.get("is_organizer"))

    # Workspace zakladatel (super-admin) musí zůstat organizátorem —
    # je vlastníkem akce, nemá smysl, aby ho někdo (ani on sám)
    # převedl na běžného účastníka a začal se počítat do kapacity.
    # User report: "pořád si sám sobě mohu odebrat organizátora, což
    # je blbost".
    if (
        not is_organizer
        and rsvp.user_id
        and is_workspace_super_admin(rsvp.user, rsvp.event.workspace)
    ):
        return Response(
            {
                "detail": (
                    "Zakladatel workspace musí zůstat organizátorem akce."
                ),
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    rsvp.is_organizer = is_organizer

    if is_organizer:
        # No money, no paper trail.
        rsvp.payment_status = RSVP.PAYMENT_WAIVED
        rsvp.payment_due_amount = None
        rsvp.paid_at = None
    elif rsvp.event.price_amount and rsvp.payment_status == RSVP.PAYMENT_WAIVED:
        # Was organizer, now isn't — recompute the bill so they're back
        # in the normal payment flow.
        rsvp.payment_status = RSVP.PAYMENT_PENDING
        rsvp.payment_due_amount = rsvp.event.price_amount
        rsvp.payment_currency = rsvp.event.price_currency or "CZK"

    rsvp.save(
        update_fields=[
            "is_organizer",
            "payment_status",
            "payment_due_amount",
            "payment_currency",
            "paid_at",
            "updated_at",
        ]
    )

    # Sync s public landing „Organizátoři" blokem. Owner report: „odstranil
    # jsem organizátora, ale na veřejné stránce zůstal". Root cause: block
    # je statická JSONField konfigurace (`user_ids[]`), roster toggle
    # upravuje `RSVP.is_organizer` — dvě různá data. Když owner remove-uje
    # z rosteru, chce, aby to zmizelo i z veřejné stránky. Sync děláme jen
    # v remove směru: add do bloku zůstává explicitní akce v landing
    # editoru (owner může chtít někoho v bloku bez toho, aby byl v rosteru
    # — externí kouč, apod.).
    if not is_organizer and rsvp.user_id:
        event = rsvp.event
        blocks = event.blocks or []
        changed = False
        for block in blocks:
            if block.get("type") != "organizers":
                continue
            payload = block.get("payload") or {}
            user_ids = payload.get("user_ids") or []
            if rsvp.user_id in user_ids:
                payload["user_ids"] = [
                    uid for uid in user_ids if uid != rsvp.user_id
                ]
                block["payload"] = payload
                changed = True
        if changed:
            event.blocks = blocks
            event.save(update_fields=["blocks", "updated_at"])

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_RSVP_TOGGLE_ORGANIZER,
        workspace=rsvp.event.workspace,
        target_type="rsvp",
        target_id=rsvp.pk,
        summary=(
            f"{'Označil/a' if is_organizer else 'Zrušil/a'} "
            f"{rsvp.user.get_full_name() or rsvp.user.email} jako organizátora "
            f"akce „{rsvp.event.title}”."
        ),
        payload={"is_organizer": is_organizer},
    )
    return Response(RSVPSerializer(rsvp, context={"request": request}).data)


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def rsvp_gear_checklist(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Toggle a single gear-checklist item for the requester's own RSVP.

    Body: {item_id: int, is_checked: bool}.

    The state lives on RSVP.gear_checklist (dict[str item_id, str ISO
    timestamp]). Setting is_checked=true upserts the timestamp; false
    deletes the key. We don't validate item_id against the event's
    recommended_gear_list — the FE only shows real items, and even a
    stale id at worst clutters the JSON (no security implication)."""
    try:
        event = Event.objects.get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    try:
        rsvp = RSVP.objects.get(event=event, user=request.user)
    except RSVP.DoesNotExist:
        return Response(
            {"detail": "Nemáš registraci na tuto akci."},
            status=status.HTTP_404_NOT_FOUND,
        )

    raw_id = request.data.get("item_id")
    is_checked = bool(request.data.get("is_checked"))
    try:
        item_id_str = str(int(raw_id))
    except (TypeError, ValueError):
        return Response(
            {"item_id": "Neplatné ID položky."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    state = dict(rsvp.gear_checklist or {})
    if is_checked:
        state[item_id_str] = timezone.now().isoformat()
    else:
        state.pop(item_id_str, None)
    rsvp.gear_checklist = state
    rsvp.save(update_fields=["gear_checklist", "updated_at"])
    return Response({"gear_checklist": state})


# ---------------------------------------------------------------------------
# Slice 7 — RSVP documents (uploads tied to required_documents)
# ---------------------------------------------------------------------------


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def my_rsvp_documents(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """List or upload the current user's RSVP documents.

    GET: returns required_documents schema + uploaded files.
    POST (multipart): {key, file} → creates RSVPDocument row.
    """
    from .models import RSVPDocument
    from .serializers import RSVPDocumentSerializer

    rsvp = _my_rsvp_or_404(request.user, workspace_slug, event_slug)
    if rsvp is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "GET":
        docs = RSVPDocument.objects.filter(rsvp=rsvp)
        # Participant only sees docs marked required=True. Optional
        # entries (required=False) sit in the owner's config for future
        # rules but would confuse the participant view — the summary
        # badge already counts only required, so listing optionals
        # alongside made "0/1 doloženo" look wrong when 2 rows were
        # shown. Uploads for optional keys still work (POST accepts
        # them) so historical data stays valid.
        required = [
            d for d in (rsvp.event.required_documents or []) if d.get("required")
        ]
        return Response(
            {
                "required": required,
                "uploaded": RSVPDocumentSerializer(docs, many=True).data,
            }
        )

    # POST
    key = (request.data.get("key") or "").strip()
    file_obj = request.FILES.get("file")
    if not key or not file_obj:
        return Response(
            {"detail": "Vyžadovaná pole: key, file."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    valid_keys = {d.get("key") for d in (rsvp.event.required_documents or [])}
    if key not in valid_keys:
        return Response(
            {"key": "Neznámý typ dokumentu."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    doc = RSVPDocument.objects.create(
        rsvp=rsvp,
        key=key,
        file=file_obj,
        original_name=getattr(file_obj, "name", "")[:255],
    )
    return Response(
        RSVPDocumentSerializer(doc).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def my_rsvp_document_detail(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    document_id: int,
) -> Response:
    """Delete a previously-uploaded document. Self-service so participant
    can re-upload after a mistake."""
    from .models import RSVPDocument

    rsvp = _my_rsvp_or_404(request.user, workspace_slug, event_slug)
    if rsvp is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    try:
        doc = RSVPDocument.objects.get(pk=document_id, rsvp=rsvp)
    except RSVPDocument.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if doc.verified_at:
        return Response(
            {"detail": "Dokument už ověřil organizátor, nelze smazat."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    doc.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_move_workspace(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Move an event to a different workspace owned by the same user.

    User report 2026-06-25: akce vytvořená v personal-2 (před tím, než
    si user založil olaf-adventures) má URL `/personal-2/e/<slug>/` a
    visí pod jeho personal komunitou. Chce ji přesunout do
    `olaf-adventures` — tady je endpoint.

    Bezpečnost: target workspace musí být v role OWNER pro tohoto
    user-a. Slug se NEmění; redirect handle na frontend (nová URL
    `/<new-ws>/e/<slug>/`). Existující RSVPs zůstávají, fakturace
    + audit log dál odkazují na původní event id.
    """
    from workspaces.models import Workspace, WorkspaceMember

    from .models import Event

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err

    target_slug = (request.data.get("target_workspace_slug") or "").strip()
    if not target_slug:
        return Response(
            {"target_workspace_slug": "Vyplň cílovou komunitu."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if target_slug == event.workspace.slug:
        return Response(
            {"target_workspace_slug": "Akce už v této komunitě je."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        target_ws = Workspace.objects.get(slug=target_slug)
    except Workspace.DoesNotExist:
        return Response(
            {"target_workspace_slug": "Komunita neexistuje."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    is_owner_of_target = WorkspaceMember.objects.filter(
        user=request.user,
        workspace=target_ws,
        role__in=[WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN],
    ).exists()
    if not is_owner_of_target:
        return Response(
            {"target_workspace_slug": "Nemáš oprávnění do této komunity."},
            status=status.HTTP_403_FORBIDDEN,
        )

    # Pokud event ve `shared_workspaces` cílovou ws obsahuje, odstranit
    # ji odtud (po move se stane primární — držet ji v share linku
    # by mátlo).
    event.shared_workspaces.remove(target_ws)

    # Slug unique pouze v rámci workspace — po přesunu může konfliktovat
    # s jiným event slug-em pod cílovou komunitou.
    if Event.objects.filter(workspace=target_ws, slug=event.slug).exclude(pk=event.pk).exists():
        return Response(
            {
                "target_workspace_slug": (
                    f'V komunitě „{target_ws.name}" už existuje akce se stejným slug-em.'
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    old_workspace_slug = event.workspace.slug
    event.workspace = target_ws
    event.save(update_fields=["workspace", "updated_at"])

    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action="event.move_workspace",
        workspace=target_ws,
        target_type="event",
        target_id=event.pk,
        summary=(
            f'Přesunul akci „{event.title}" '
            f'z {old_workspace_slug} do {target_ws.slug}'
        ),
        payload={
            "old_workspace_slug": old_workspace_slug,
            "new_workspace_slug": target_ws.slug,
            "event_slug": event.slug,
        },
    )

    return Response(
        {
            "ok": True,
            "new_workspace_slug": target_ws.slug,
            "event_slug": event.slug,
        }
    )


# ---------------------------------------------------------------------------
# Documents bulk view — owner-side review across all RSVPs of an event
# ---------------------------------------------------------------------------


def _serialize_doc_for_owner(
    doc, *, request: Request
) -> dict:
    rsvp = doc.rsvp
    user = rsvp.user
    user_name = user.get_full_name() if user else ""
    user_email = user.email if user else ""
    # required_documents je list — najdeme label podle key
    label = ""
    for entry in rsvp.event.required_documents or []:
        if entry.get("key") == doc.key:
            label = entry.get("label") or ""
            break
    try:
        url = (
            request.build_absolute_uri(doc.file.url)
            if request
            else doc.file.url
        )
    except Exception:
        url = ""
    return {
        "id": doc.pk,
        "rsvp_id": rsvp.pk,
        "user_id": rsvp.user_id,
        "user_full_name": user_name,
        "user_email": user_email,
        "key": doc.key,
        "label": label,
        "original_name": doc.original_name,
        "url": url,
        "uploaded_at": doc.uploaded_at,
        "verified_at": doc.verified_at,
        "verified_by_name": (
            doc.verified_by.get_full_name() if doc.verified_by else ""
        ),
        "rejected_at": doc.rejected_at,
        "rejected_by_name": (
            doc.rejected_by.get_full_name() if doc.rejected_by else ""
        ),
        "reject_reason": doc.reject_reason,
        "status": doc.status,
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_documents(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-side bulk view všech nahraných dokumentů pro event.

    Vrací list dokumentů napříč všemi účastníky + souhrn požadavků
    z `event.required_documents`. Frontend si je sám seskupí podle
    účastníka nebo statusu.
    """
    from .models import RSVPDocument

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err

    docs = (
        RSVPDocument.objects.filter(rsvp__event=event)
        .select_related("rsvp__user", "rsvp__event", "verified_by", "rejected_by")
        .order_by("rsvp__user__last_name", "rsvp__user__first_name", "key", "-uploaded_at")
    )
    return Response(
        {
            "required_documents": event.required_documents or [],
            "documents": [
                _serialize_doc_for_owner(d, request=request) for d in docs
            ],
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_document_verify(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    document_id: int,
) -> Response:
    """Owner označí dokument za schválený."""
    from audit.services import log as audit_log

    from .models import RSVPDocument

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        doc = RSVPDocument.objects.select_related("rsvp__user").get(
            pk=document_id, rsvp__event=event
        )
    except RSVPDocument.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    doc.verified_at = timezone.now()
    doc.verified_by = request.user
    # Verify ruší případný reject — fresh „ok" stav.
    doc.rejected_at = None
    doc.rejected_by = None
    doc.reject_reason = ""
    doc.save(
        update_fields=[
            "verified_at",
            "verified_by",
            "rejected_at",
            "rejected_by",
            "reject_reason",
        ]
    )

    user_name = doc.rsvp.user.get_full_name() if doc.rsvp.user else "(neznámý)"
    audit_log(
        actor=request.user,
        action="rsvp.doc_verify",
        workspace=event.workspace,
        target_type="rsvp_document",
        target_id=doc.pk,
        summary=f'Schválil dokument „{doc.original_name or doc.key}" účastníka {user_name}',
        payload={"event_slug": event.slug, "rsvp_id": doc.rsvp_id, "key": doc.key},
    )
    return Response(_serialize_doc_for_owner(doc, request=request))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_document_unverify(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    document_id: int,
) -> Response:
    """Owner zruší předchozí schválení (např. po druhém pohledu)."""
    from .models import RSVPDocument

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    try:
        doc = RSVPDocument.objects.get(pk=document_id, rsvp__event=event)
    except RSVPDocument.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    doc.verified_at = None
    doc.verified_by = None
    doc.save(update_fields=["verified_at", "verified_by"])
    return Response(_serialize_doc_for_owner(doc, request=request))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_document_reject(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    document_id: int,
) -> Response:
    """Owner zamítne dokument s důvodem. Účastníkovi pošleme e-mail."""
    from audit.services import log as audit_log

    from .emails import send_rsvp_document_rejected
    from .models import RSVPDocument

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err

    reason = (request.data.get("reason") or "").strip()
    if not reason:
        return Response(
            {"reason": "Vyplň důvod, ať účastník ví, co je špatně."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(reason) > 500:
        return Response(
            {"reason": "Důvod je moc dlouhý (max 500 znaků)."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        doc = RSVPDocument.objects.select_related(
            "rsvp__user", "rsvp__event"
        ).get(pk=document_id, rsvp__event=event)
    except RSVPDocument.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    doc.rejected_at = timezone.now()
    doc.rejected_by = request.user
    doc.reject_reason = reason
    # Reject ruší případný verified stav.
    doc.verified_at = None
    doc.verified_by = None
    doc.save(
        update_fields=[
            "rejected_at",
            "rejected_by",
            "reject_reason",
            "verified_at",
            "verified_by",
        ]
    )

    user_name = doc.rsvp.user.get_full_name() if doc.rsvp.user else "(neznámý)"
    audit_log(
        actor=request.user,
        action="rsvp.doc_reject",
        workspace=event.workspace,
        target_type="rsvp_document",
        target_id=doc.pk,
        summary=f'Zamítl dokument „{doc.original_name or doc.key}" účastníka {user_name}',
        payload={
            "event_slug": event.slug,
            "rsvp_id": doc.rsvp_id,
            "key": doc.key,
            "reason": reason,
        },
    )

    with contextlib.suppress(Exception):
        send_rsvp_document_rejected(doc)

    return Response(_serialize_doc_for_owner(doc, request=request))


# ---------------------------------------------------------------------------
# Slice 8 — Invoices (V1 minimum: list, detail, edit; no PDF yet)
# ---------------------------------------------------------------------------


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_invoices(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-only list of all invoices generated for an event."""
    from .models import Invoice
    from .serializers import InvoiceSerializer

    try:
        event = Event.objects.select_related("workspace").get(
            workspace__slug=workspace_slug, slug=event_slug
        )
    except Event.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not can_manage_event(request.user, event):
        return Response(status=status.HTTP_403_FORBIDDEN)

    from .models import refresh_invoice_supplier

    qs = (
        Invoice.objects.filter(rsvp__event=event)
        .select_related(
            "rsvp",
            "rsvp__user",
            "rsvp__event",
            "rsvp__event__workspace",
            "rsvp__event__billing_profile",
        )
        .order_by("-issued_at")
    )
    # Live-sync supplier_* on every read — billing profile changes flow
    # into existing invoices without manual regen.
    invoices = [refresh_invoice_supplier(inv) for inv in qs]
    return Response(InvoiceSerializer(invoices, many=True).data)


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def invoice_detail(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    invoice_id: int,
) -> Response:
    """Owner reads / edits a single invoice. Editing is intentionally
    permissive in V1 — owner can fix anything in the snapshot."""
    from .models import Invoice
    from .serializers import InvoiceSerializer

    try:
        invoice = Invoice.objects.select_related(
            "rsvp", "rsvp__user", "rsvp__event", "rsvp__event__workspace"
        ).get(
            pk=invoice_id,
            rsvp__event__workspace__slug=workspace_slug,
            rsvp__event__slug=event_slug,
        )
    except Invoice.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not is_workspace_owner(request.user, invoice.rsvp.event.workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if request.method == "GET":
        from .models import refresh_invoice_supplier

        invoice = refresh_invoice_supplier(invoice)
        return Response(InvoiceSerializer(invoice).data)

    serializer = InvoiceSerializer(invoice, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_invoice(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Participant read-only view of their own invoice for an event."""
    from .models import refresh_invoice_supplier
    from .serializers import InvoiceSerializer

    rsvp = _my_rsvp_or_404(request.user, workspace_slug, event_slug)
    if rsvp is None:
        return Response(status=status.HTTP_404_NOT_FOUND)
    try:
        invoice = rsvp.invoice
    except Exception:
        return Response(status=status.HTTP_404_NOT_FOUND)
    invoice = refresh_invoice_supplier(invoice)
    return Response(InvoiceSerializer(invoice).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def invoice_pdf(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    invoice_id: int,
) -> HttpResponse:
    """Stream the invoice as a PDF. Owner or the invoice's own
    participant can download."""
    from .invoice_pdf import render_invoice_pdf
    from .models import Invoice, refresh_invoice_supplier

    try:
        invoice = Invoice.objects.select_related(
            "rsvp",
            "rsvp__user",
            "rsvp__event",
            "rsvp__event__workspace",
            "rsvp__event__billing_profile",
        ).get(
            pk=invoice_id,
            rsvp__event__workspace__slug=workspace_slug,
            rsvp__event__slug=event_slug,
        )
    except Invoice.DoesNotExist:
        return HttpResponse(status=404)

    is_owner = is_workspace_owner(request.user, invoice.rsvp.event.workspace)
    is_participant = invoice.rsvp.user_id == request.user.id
    if not (is_owner or is_participant):
        return HttpResponse(status=403)

    # Live-sync supplier_* from the current billing profile so the PDF
    # always reflects the latest. Customer fields stay snapshotted.
    invoice = refresh_invoice_supplier(invoice)

    pdf = render_invoice_pdf(invoice)
    filename = f"{invoice.number}.pdf"
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def invoice_qr(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    invoice_id: int,
) -> HttpResponse:
    """Render the invoice's QR Platba as a PNG. Owner or the invoice's
    own participant can fetch."""
    from .models import Invoice
    from .payments import build_qr_png, build_spayd_string

    try:
        invoice = Invoice.objects.select_related(
            "rsvp", "rsvp__user", "rsvp__event", "rsvp__event__workspace"
        ).get(
            pk=invoice_id,
            rsvp__event__workspace__slug=workspace_slug,
            rsvp__event__slug=event_slug,
        )
    except Invoice.DoesNotExist:
        return HttpResponse(status=404)

    is_owner = is_workspace_owner(request.user, invoice.rsvp.event.workspace)
    is_participant = invoice.rsvp.user_id == request.user.id
    if not (is_owner or is_participant):
        return HttpResponse(status=403)

    # Fallback chain for IBAN: invoice snapshot → workspace.payment_iban.
    # Catches older invoices generated before billing profiles landed,
    # or invoices manually edited blank.
    iban = invoice.supplier_iban or invoice.rsvp.event.workspace.payment_iban
    if not iban or not invoice.total:
        return HttpResponse(status=404)

    spayd = build_spayd_string(
        iban=iban,
        amount=invoice.total,
        currency=invoice.currency or "CZK",
        variable_symbol=invoice.variable_symbol,
        message=f"{invoice.supplier_name} — {invoice.number}",
    )
    png = build_qr_png(spayd)
    response = HttpResponse(png, content_type="image/png")
    response["Cache-Control"] = "private, max-age=300"
    return response


# ---------------------------------------------------------------------------
# Slice 11 — Event roadmap / checklist
# ---------------------------------------------------------------------------


def _load_event_for_owner(workspace_slug: str, event_slug: str, user):
    """Common preamble for owner-only event endpoints."""
    try:
        event = Event.objects.select_related(
            "workspace", "billing_profile"
        ).get(workspace__slug=workspace_slug, slug=event_slug)
    except Event.DoesNotExist:
        return None, Response(status=status.HTTP_404_NOT_FOUND)
    if not is_workspace_owner(user, event.workspace):
        return None, Response(status=status.HTTP_403_FORBIDDEN)
    return event, None


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_checklist(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner-only roadmap: auto-derived state items + manual items + presets."""
    from .checklist import CHECKLIST_PRESETS, auto_items_for_event
    from .models import EventChecklistItem
    from .serializers import EventChecklistItemSerializer

    event, err = _load_event_for_owner(workspace_slug, event_slug, request.user)
    if err is not None:
        return err

    auto = auto_items_for_event(event)
    manual = EventChecklistItem.objects.filter(event=event)
    return Response(
        {
            "auto": [
                {
                    "key": a.key,
                    "title": a.title,
                    "description": a.description,
                    "done": a.done,
                    "category": a.category,
                    "action_href": a.action_href,
                }
                for a in auto
            ],
            "manual": EventChecklistItemSerializer(manual, many=True).data,
            "presets": CHECKLIST_PRESETS,
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def checklist_items(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner adds a manual checklist item from scratch."""
    from .models import EventChecklistItem
    from .serializers import EventChecklistItemSerializer

    event, err = _load_event_for_owner(workspace_slug, event_slug, request.user)
    if err is not None:
        return err

    title = (request.data.get("title") or "").strip()
    if not title:
        return Response(
            {"title": "Vyplň titulek."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    item = EventChecklistItem.objects.create(
        event=event,
        title=title[:200],
        description=(request.data.get("description") or "").strip(),
        category=(request.data.get("category") or "").strip()[:40],
    )
    return Response(
        EventChecklistItemSerializer(item).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def checklist_item_detail(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    item_id: int,
) -> Response:
    from .models import EventChecklistItem
    from .serializers import EventChecklistItemSerializer

    event, err = _load_event_for_owner(workspace_slug, event_slug, request.user)
    if err is not None:
        return err

    try:
        item = EventChecklistItem.objects.get(pk=item_id, event=event)
    except EventChecklistItem.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # PATCH — flip done, edit title/description/category/sort_order.
    if "done" in request.data:
        item.done = bool(request.data["done"])
    if "title" in request.data:
        title = str(request.data["title"]).strip()[:200]
        if title:
            item.title = title
    if "description" in request.data:
        item.description = str(request.data["description"]).strip()
    if "category" in request.data:
        item.category = str(request.data["category"]).strip()[:40]
    if "sort_order" in request.data:
        import contextlib

        with contextlib.suppress(TypeError, ValueError):
            item.sort_order = max(0, int(request.data["sort_order"]))

    if "remind_at" in request.data:
        from django.utils.dateparse import parse_datetime

        raw = request.data["remind_at"]
        new_remind_at = parse_datetime(raw) if raw else None
        if new_remind_at != item.remind_at:
            item.remind_at = new_remind_at
            item.remind_sent_at = None
    if "remind_audience" in request.data:
        candidate = str(request.data["remind_audience"]).strip()
        valid = {c for c, _ in EventChecklistItem.REMIND_AUDIENCE_CHOICES}
        if candidate in valid:
            item.remind_audience = candidate

    item.save()
    return Response(EventChecklistItemSerializer(item).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def checklist_item_send_now(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    item_id: int,
) -> Response:
    """Owner override — force-send the reminder for this item right now."""
    from .models import EventChecklistItem
    from .serializers import EventChecklistItemSerializer
    from .tasks import send_checklist_reminder_now_task

    event, err = _load_event_for_owner(workspace_slug, event_slug, request.user)
    if err is not None:
        return err

    try:
        item = EventChecklistItem.objects.get(pk=item_id, event=event)
    except EventChecklistItem.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    send_checklist_reminder_now_task.delay(item.pk)
    item.refresh_from_db()
    return Response(EventChecklistItemSerializer(item).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def checklist_from_preset(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Spawn a fresh manual item from a preset key."""
    from .checklist import CHECKLIST_PRESETS
    from .models import EventChecklistItem
    from .serializers import EventChecklistItemSerializer

    event, err = _load_event_for_owner(workspace_slug, event_slug, request.user)
    if err is not None:
        return err

    key = (request.data.get("key") or "").strip()
    preset = next((p for p in CHECKLIST_PRESETS if p["key"] == key), None)
    if preset is None:
        return Response(
            {"key": "Neznámý preset."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    item = EventChecklistItem.objects.create(
        event=event,
        title=preset["title"],
        description=preset["description"],
        category=preset["category"],
    )
    return Response(
        EventChecklistItemSerializer(item).data,
        status=status.HTTP_201_CREATED,
    )


# ---------------------------------------------------------------------------
# Event co-creators (Spolutvůrci)
# ---------------------------------------------------------------------------


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def event_collaborators(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """List current co-creators on this event (GET), or add a new one
    by email (POST). Only callers with manage rights see / mutate."""
    from .models import EventCollaborator

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err

    if request.method == "GET":
        rows = (
            EventCollaborator.objects.filter(event=event)
            .select_related("user")
            .order_by("created_at")
        )
        return Response(
            [
                {
                    "id": c.id,
                    "user_id": c.user_id,
                    "email": c.user.email,
                    "full_name": c.user.get_full_name() or c.user.email,
                    "created_at": c.created_at,
                }
                for c in rows
            ]
        )

    email = (request.data.get("email") or "").strip().lower()
    if not email:
        return Response(
            {"email": "Vyplň e-mail."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        target = User.objects.get(email=email)
    except User.DoesNotExist:
        return Response(
            {"email": "Uživatel s tímto e-mailem na olafu zatím není. Ať si nejdřív vytvoří účet."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if target == request.user:
        return Response(
            {"detail": "Spolutvůrcem nemůžeš být ty sám — už event spravuješ."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Workspace owner/admin doesn't need an explicit collaborator row;
    # they already manage this event through workspace role.
    if is_workspace_owner(target, event.workspace):
        return Response(
            {"detail": "Tato osoba už event spravuje přes komunitu."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    collab, created = EventCollaborator.objects.get_or_create(
        event=event,
        user=target,
        defaults={"added_by": request.user},
    )
    return Response(
        {
            "id": collab.id,
            "user_id": collab.user_id,
            "email": collab.user.email,
            "full_name": collab.user.get_full_name() or collab.user.email,
            "created_at": collab.created_at,
        },
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_organizer_pool(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Eligible organizers pro Organizers landing block picker.

    Union {workspace owner + admins} + {EventCollaborators}, deduplikované
    podle user_id. Vrací slim user payload — display_name + bio + avatar_url
    + role tag, takže picker v editoru vidí kdo má vyplněné údaje. Owner-only
    (collaborator stačí), neslouží jako public endpoint.
    """
    from workspaces.models import WorkspaceMember

    from .models import EventCollaborator

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err

    seen: dict[int, dict] = {}

    def _slim_user(u, *, role: str) -> dict:
        if u.id in seen:
            # První role vyhrává — workspace owner > admin > collaborator.
            return seen[u.id]
        avatar_url = ""
        if u.avatar:
            try:
                avatar_url = request.build_absolute_uri(u.avatar.url)
            except Exception:
                avatar_url = u.avatar.url
        payload = {
            "user_id": u.id,
            "profile_slug": u.profile_slug,
            "display_name": u.display_name or u.get_full_name(),
            "full_name": u.get_full_name(),
            "email": u.email,
            "bio": u.bio,
            "avatar_url": avatar_url,
            "avatar_focal_x": u.avatar_focal_x,
            "avatar_focal_y": u.avatar_focal_y,
            "avatar_zoom": u.avatar_zoom,
            "role": role,
        }
        seen[u.id] = payload
        return payload

    owners_admins = (
        WorkspaceMember.objects.filter(
            workspace=event.workspace,
            role__in=[WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN],
        )
        .select_related("user")
        .order_by("role", "joined_at")
    )
    for wm in owners_admins:
        _slim_user(
            wm.user,
            role="owner" if wm.role == WorkspaceMember.ROLE_OWNER else "admin",
        )

    collabs = (
        EventCollaborator.objects.filter(event=event)
        .select_related("user")
        .order_by("created_at")
    )
    for c in collabs:
        _slim_user(c.user, role="collaborator")

    return Response(list(seen.values()))


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def event_collaborator_detail(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    user_id: int,
) -> Response:
    from .models import EventCollaborator

    event, err = _owner_event_or_403(request, workspace_slug, event_slug)
    if err:
        return err
    EventCollaborator.objects.filter(event=event, user_id=user_id).delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def bulk_match_payments(
    request: Request, workspace_slug: str
) -> Response:
    """Workspace-scoped bulk payment matching.

    Pro každý vstupní záznam `{variable_symbol, amount}` najde RSVP
    s odpovídajícím VS v daném workspace, ověří amount match a
    flipne payment_status na `paid`. Idempotentní — už zaplacené
    RSVPs jsou v `already_paid`, nikdy se nedupluje audit row nebo
    invoice.

    Tento endpoint je generic JSON sink — frontend ho volá s daty
    vytaženými z paste Fio statementu (V1.5 pak Fio webhook adapter
    posílá rovnou sem). Žádná závislost na konkrétním bank API.

    Body:
        {
          "matches": [
            {"variable_symbol": "20240042", "amount": "1500.00", "currency": "CZK"},
            ...
          ]
        }

    Returns 200 + summary:
        {
          "matched":      [{vs, rsvp_id, user_email, amount}],
          "amount_mismatch": [{vs, rsvp_id, expected, received}],
          "already_paid": [{vs, rsvp_id}],
          "not_found":    [{vs}],
          "summary": {matched, amount_mismatch, already_paid, not_found}
        }
    """
    from decimal import Decimal, InvalidOperation

    try:
        workspace = Workspace.objects.get(slug=workspace_slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not is_workspace_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    matches_in = request.data.get("matches")
    if not isinstance(matches_in, list):
        return Response(
            {"detail": "`matches` musí být list objektů s `variable_symbol` a `amount`."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    matched: list[dict] = []
    amount_mismatch: list[dict] = []
    already_paid: list[dict] = []
    not_found: list[dict] = []

    from audit.models import AuditLog
    from audit.services import log as audit_log

    from .models import generate_invoice_for_rsvp

    for entry in matches_in:
        if not isinstance(entry, dict):
            continue
        vs = str(entry.get("variable_symbol", "")).strip()
        amount_raw = entry.get("amount")
        if not vs or amount_raw is None:
            continue
        try:
            amount = Decimal(str(amount_raw))
        except (InvalidOperation, ValueError):
            continue

        rsvp = (
            RSVP.objects.filter(
                event__workspace=workspace,
                variable_symbol=vs,
            )
            .select_related("event", "event__workspace", "user")
            .order_by("created_at")
            .first()
        )
        if rsvp is None:
            not_found.append({"variable_symbol": vs})
            continue

        if rsvp.payment_status == RSVP.PAYMENT_PAID:
            already_paid.append(
                {"variable_symbol": vs, "rsvp_id": rsvp.pk}
            )
            continue

        expected = rsvp.payment_due_amount
        if expected is not None and abs(amount - expected) > Decimal("1.00"):
            # Tolerance 1 Kč — někdy přijde s diakrtikou v haléřích.
            amount_mismatch.append(
                {
                    "variable_symbol": vs,
                    "rsvp_id": rsvp.pk,
                    "expected": str(expected),
                    "received": str(amount),
                }
            )
            continue

        rsvp.payment_status = RSVP.PAYMENT_PAID
        rsvp.paid_at = timezone.now()
        rsvp.save(update_fields=["payment_status", "paid_at", "updated_at"])

        audit_log(
            actor=request.user,
            action=AuditLog.ACTION_RSVP_MARK_PAID,
            workspace=workspace,
            target_type="rsvp",
            target_id=rsvp.pk,
            summary=(
                f"Spárováno přes bulk-match: přihláška "
                f"{rsvp.user.get_full_name() or rsvp.user.email} na "
                f'akci „{rsvp.event.title}".'
            ),
            payload={
                "amount": str(amount),
                "currency": entry.get("currency") or rsvp.payment_currency,
                "variable_symbol": vs,
                "source": "bulk_match",
            },
        )

        import contextlib

        with contextlib.suppress(Exception):
            generate_invoice_for_rsvp(rsvp)

        matched.append(
            {
                "variable_symbol": vs,
                "rsvp_id": rsvp.pk,
                "user_email": rsvp.user.email,
                "amount": str(amount),
            }
        )

    return Response(
        {
            "matched": matched,
            "amount_mismatch": amount_mismatch,
            "already_paid": already_paid,
            "not_found": not_found,
            "summary": {
                "matched": len(matched),
                "amount_mismatch": len(amount_mismatch),
                "already_paid": len(already_paid),
                "not_found": len(not_found),
            },
        }
    )


# ------------------------------------------------------------------ feedback


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def feedback_by_token(request: Request, token: str) -> Response:
    """Public feedback endpoint pro post-event dotazník.

    GET vrátí kontext akce + případnou už uloženou odpověď (aby form
    mohl přednatáhnout hodnoty když se user vrátí přes link znovu).
    POST je upsert — druhý submit přepíše první. Token = UUID v4 z
    `RSVP.feedback_token`; malformed / neznámý → 404 (neleak info).

    Zámerně BEZ TTL/expiry: organizátor rozešle žádost ručně, form
    může přijít týdny po akci a user na něj klikne, až se dostane
    k mailu. Rušíme jen když RSVP samo zmizí (cascade)."""
    try:
        rsvp = RSVP.objects.select_related(
            "event", "event__workspace", "user"
        ).get(feedback_token=token)
    except (RSVP.DoesNotExist, DjangoValidationError, ValueError):
        return Response(
            {"detail": "Invalid token."}, status=status.HTTP_404_NOT_FOUND
        )

    event = rsvp.event
    existing = EventFeedback.objects.filter(rsvp=rsvp).first()

    if request.method == "GET":
        return Response(
            {
                "event_title": event.title,
                "event_starts_at": event.starts_at.isoformat(),
                "event_ends_at": event.ends_at.isoformat(),
                # Krátká lokalita pro heading — organizátor u pár akcí za
                # sebou pozná, které se týče. `location_text` je user-
                # editable free-text (např. „Beskydy, chata Bečva").
                "event_location": event.location_text or "",
                "existing": (
                    {
                        "rating": existing.rating,
                        "went_well": existing.went_well,
                        "could_improve": existing.could_improve,
                        "consented_to_publish": existing.consented_to_publish,
                        "updated_at": existing.updated_at.isoformat(),
                    }
                    if existing
                    else None
                ),
            }
        )

    from .serializers import FeedbackSubmitSerializer

    ser = FeedbackSubmitSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data

    # Snapshot jméno + e-mail v okamžiku submitu — přežije případné
    # smazání RSVP nebo přejmenování usera.
    snapshot_email = rsvp.user.email if rsvp.user else ""
    snapshot_name = rsvp.user.get_full_name() if rsvp.user else ""

    feedback, _created = EventFeedback.objects.update_or_create(
        rsvp=rsvp,
        defaults={
            "event": event,
            "email": snapshot_email,
            "name": snapshot_name,
            "rating": data["rating"],
            "went_well": data.get("went_well", ""),
            "could_improve": data.get("could_improve", ""),
            "consented_to_publish": data.get("consented_to_publish", False),
        },
    )
    return Response(
        {
            "rating": feedback.rating,
            "went_well": feedback.went_well,
            "could_improve": feedback.could_improve,
            "consented_to_publish": feedback.consented_to_publish,
            "updated_at": feedback.updated_at.isoformat(),
        },
        status=status.HTTP_200_OK,
    )


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def event_feedback(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Owner surface — GET vrátí seznam odpovědí, POST spustí fan-out
    mailů všem YES non-organizer RSVP.

    Gate: `can_manage_event` (workspace owner/admin nebo co-creator).
    Fan-out je synchronní přes Celery EAGER mode v prod (viz settings_prod);
    jeden špatný adresát nesmí shodit ostatní → `fail_silently=True`
    uvnitř `send_feedback_request`."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "GET":
        from .serializers import EventFeedbackSerializer

        qs = EventFeedback.objects.filter(event=event).order_by("-created_at")
        return Response(EventFeedbackSerializer(qs, many=True).data)

    # POST → fan-out. Idempotence: opakovaný trigger prostě rozešle
    # znovu (mail servery si duplicity vyřeší). Bez rate-limitingu ve
    # V1 — organizátor button v UI drží confirm dialog jako gate.
    rsvps = list(
        RSVP.objects.filter(
            event=event,
            status=RSVP.STATUS_YES,
            is_organizer=False,
        ).select_related("user", "event", "event__workspace")
    )

    sent = 0
    from .emails import send_feedback_request

    for rsvp in rsvps:
        if rsvp.user is None or not rsvp.user.email:
            continue
        with contextlib.suppress(Exception):
            send_feedback_request(rsvp)
            sent += 1

    from audit.models import AuditLog
    from audit.services import log as audit_log

    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_UPDATE,
        workspace=event.workspace,
        target_type="event",
        target_id=event.pk,
        summary=(
            f'Rozeslána žádost o zpětnou vazbu k akci „{event.title}" '
            f"({sent} příjemc{'e' if sent == 1 else 'ů'})."
        ),
        payload={"event_slug": event.slug, "recipients": sent},
    )

    return Response({"sent": sent})


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def event_feedback_publish(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    feedback_id: int,
) -> Response:
    """Toggle `is_public` na jednotlivé zpětné vazbě — reference se
    tak objeví na landing proběhlé akce + v public API.

    Owner-only. Body: `{"is_public": true|false}`. Bez consent-u
    participanta stále smí owner publish, jen se zobrazí zkrácené
    jméno („Jana H."). User request 2026-09-14.
    """
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return Response(status=status.HTTP_404_NOT_FOUND)

    fb = EventFeedback.objects.filter(event=event, pk=feedback_id).first()
    if fb is None:
        return Response(
            {"detail": "Feedback not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    is_public = request.data.get("is_public")
    if not isinstance(is_public, bool):
        return Response(
            {"is_public": "Musí být boolean."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    fb.is_public = is_public
    fb.save(update_fields=["is_public", "updated_at"])

    from audit.models import AuditLog
    from audit.services import log as audit_log

    verb = "zveřejněna" if is_public else "schována"
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_EVENT_UPDATE,
        workspace=event.workspace,
        target_type="event",
        target_id=event.pk,
        summary=f'Reference k akci „{event.title}" — {verb}.',
        payload={"feedback_id": fb.pk, "is_public": is_public},
    )

    from .serializers import EventFeedbackSerializer

    return Response(EventFeedbackSerializer(fb).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_references(request: Request, workspace_slug: str) -> Response:
    """Owner přehled všech zpětných vazeb napříč akcemi workspacu —
    včetně flagu, jestli je konkrétní reference zveřejněná. Používá
    to `/tvurce/reference` stránka.

    Gate: owner/admin workspacu (kdokoli kdo může spravovat aspoň
    jednu akci; v praxi = workspace owner).
    """
    from workspaces.models import Workspace

    from .models import EventFeedback
    from .permissions import is_workspace_owner
    from .serializers import EventFeedbackSerializer

    try:
        workspace = Workspace.objects.get(slug=workspace_slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not is_workspace_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    qs = (
        EventFeedback.objects.filter(event__workspace=workspace)
        .select_related("event", "event__workspace")
        .order_by("-created_at")
    )
    return Response(EventFeedbackSerializer(qs, many=True).data)


def _feedback_csv_bytes(event: Event) -> bytes:
    """Vygeneruje CSV bytes se zpětnou vazbou k akci — sdílený helper
    pro /feedback.csv endpoint a full-export ZIP."""
    import csv
    from io import StringIO

    buf = StringIO()
    buf.write("﻿")  # UTF-8 BOM pro Excel na Windows
    w = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_ALL)
    w.writerow([
        "Datum",
        "Jméno",
        "E-mail",
        "Hodnocení",
        "Co se povedlo",
        "Co příště jinak",
    ])
    for fb in EventFeedback.objects.filter(event=event).order_by("-created_at"):
        w.writerow([
            fb.created_at.strftime("%Y-%m-%d %H:%M"),
            fb.name,
            fb.email,
            fb.rating,
            fb.went_well,
            fb.could_improve,
        ])
    return buf.getvalue().encode("utf-8")


def _participants_csv_bytes(event: Event) -> bytes:
    """Vygeneruje CSV bytes se seznamem účastníků + odpovědmi na dotazník.
    Sloupce: id, jméno, e-mail, telefon, status, organizátor, platba,
    částka, přihlášen_od + dynamické sloupce pro každou otázku dotazníku,
    kterou má event zapnutou."""
    import csv
    from io import StringIO

    from .serializers import SECTION_FIELDS

    enabled = list(event.enabled_questionnaire_sections or [])
    q_keys: list[str] = []
    for s in enabled:
        q_keys.extend(SECTION_FIELDS.get(s, []))

    buf = StringIO()
    buf.write("﻿")
    w = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_ALL)
    headers = [
        "ID",
        "Jméno",
        "E-mail",
        "Telefon",
        "Status",
        "Organizátor",
        "Platba",
        "Částka",
        "Přihlášen od",
        *q_keys,
    ]
    w.writerow(headers)

    rsvps = RSVP.objects.filter(event=event).select_related("user").order_by(
        "created_at"
    )
    for r in rsvps:
        full_name = r.user.get_full_name() if r.user else ""
        email = r.user.email if r.user else ""
        phone = getattr(r.user, "phone", "") if r.user else ""
        row = [
            r.pk,
            full_name,
            email,
            phone,
            r.status,
            "ano" if r.is_organizer else "",
            r.payment_status,
            str(r.payment_due_amount or ""),
            r.created_at.strftime("%Y-%m-%d %H:%M"),
        ]
        answers = r.questionnaire_answers or {}
        for k in q_keys:
            row.append(_stringify_answer(answers.get(k)))
        w.writerow(row)

    return buf.getvalue().encode("utf-8")


def _stringify_answer(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "ano" if v else "ne"
    if isinstance(v, list | tuple):
        return ", ".join(str(x) for x in v)
    return str(v)


def _checklist_csv_bytes(event: Event) -> bytes:
    """Roadmap úkoly (EventChecklistItem) — CSV pro export."""
    import csv
    from io import StringIO

    from .models import EventChecklistItem

    buf = StringIO()
    buf.write("﻿")
    w = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_ALL)
    w.writerow([
        "Titul",
        "Popis",
        "Kategorie",
        "Hotovo",
        "Datum splnění",
        "Připomínka",
    ])
    for item in EventChecklistItem.objects.filter(event=event).order_by(
        "sort_order", "id"
    ):
        w.writerow([
            item.title,
            item.description,
            item.category,
            "ano" if item.done else "",
            item.done_at.strftime("%Y-%m-%d") if item.done_at else "",
            item.remind_at.strftime("%Y-%m-%d %H:%M") if item.remind_at else "",
        ])
    return buf.getvalue().encode("utf-8")


def _event_json_bytes(event: Event) -> bytes:
    """Event metadata + landing bloky jako JSON — pro follow-up práci
    s AI nebo strojové re-použití obsahu akce."""
    import json

    payload = {
        "id": event.pk,
        "slug": event.slug,
        "title": event.title,
        "starts_at": event.starts_at.isoformat(),
        "ends_at": event.ends_at.isoformat(),
        "tz": event.tz,
        "status": event.status,
        "location_text": event.location_text,
        "location_url": event.location_url,
        "meeting_point_text": event.meeting_point_text,
        "description": event.description,
        "capacity": event.capacity,
        "price_amount": str(event.price_amount) if event.price_amount else None,
        "price_currency": event.price_currency,
        "price_note": event.price_note,
        "payment_in_cash": event.payment_in_cash,
        "workspace": {
            "slug": event.workspace.slug,
            "name": event.workspace.name,
        },
        "blocks": event.blocks or [],
        "required_documents": event.required_documents or [],
        "enabled_questionnaire_sections": (
            event.enabled_questionnaire_sections or []
        ),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


# ------------------------------------------------------------------ my tasks


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_tasks(request: Request) -> Response:
    """Dashboard „Mé úkoly" pro Tvůrce shell.

    Vrací dvě sekce:
    - `assigned_to_me` — úkoly, kde jsem assignee (napříč všemi akcemi).
    - `on_events_i_manage` — úkoly z akcí, kde jsem owner/co-creator,
      s assignee != já (přehled, co ostatní na mých akcích řeší).

    Vše jen `done=False`, řazené podle `due_at ASC NULLS LAST`
    (nejbližší deadline nahoře, unassigned deadline dole).
    """
    from django.db.models import Q
    from django.db.models.expressions import Case, Value, When

    from .models import EventChecklistItem, EventCollaborator

    user = request.user

    # Akce, kde je user owner/admin komunity nebo explicit co-creator.
    from workspaces.models import WorkspaceMember

    admin_ws_ids = list(
        WorkspaceMember.objects.filter(
            user=user,
            role__in=[
                WorkspaceMember.ROLE_OWNER,
                WorkspaceMember.ROLE_ADMIN,
            ],
        ).values_list("workspace_id", flat=True)
    )
    collab_event_ids = list(
        EventCollaborator.objects.filter(user=user).values_list(
            "event_id", flat=True
        )
    )

    base = (
        EventChecklistItem.objects.select_related(
            "event", "event__workspace", "assignee"
        )
        .filter(done=False)
        # NULLS LAST — Postgres dependency, ale celý stack běží na PG.
        .annotate(
            _due_null=Case(
                When(due_at__isnull=True, then=Value(1)),
                default=Value(0),
            )
        )
        .order_by("_due_null", "due_at", "id")
    )

    assigned = list(base.filter(assignee=user))
    on_mine = list(
        base.filter(
            Q(event__workspace_id__in=admin_ws_ids)
            | Q(event_id__in=collab_event_ids)
        )
        .exclude(assignee=user)
        .exclude(assignee__isnull=True)  # unassigned = organizer's own worry
    )

    from .serializers import EventChecklistItemSerializer

    return Response(
        {
            "assigned_to_me": EventChecklistItemSerializer(assigned, many=True).data,
            "on_events_i_manage": EventChecklistItemSerializer(
                on_mine, many=True
            ).data,
        }
    )


# ------------------------------------------------------------------ links


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def event_links(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """GET vrátí odkazy — pro anon jen `is_public=True`, pro owner/co-
    creator všechny (interní + veřejné). POST vytvoří nový odkaz;
    owner-only. Krátkodobě dvouúčelový endpoint (list pro obě publika),
    aby veřejná landing stránka a admin cockpit sdíleli jeden GET a
    frontend nemusel řešit dva různé URL."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    is_manager = can_manage_event(request.user, event)

    if request.method == "GET":
        qs = EventLink.objects.filter(event=event).order_by("sort_order", "id")
        if not is_manager:
            qs = qs.filter(is_public=True)
        from .serializers import EventLinkSerializer

        return Response(EventLinkSerializer(qs, many=True).data)

    # POST — vytvoření vyžaduje owner/co-creator
    if not is_manager:
        return Response(status=status.HTTP_403_FORBIDDEN)

    from .serializers import EventLinkSerializer

    ser = EventLinkSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    link = EventLink.objects.create(
        event=event, created_by=request.user, **ser.validated_data
    )
    return Response(
        EventLinkSerializer(link).data, status=status.HTTP_201_CREATED
    )


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def event_link_detail(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    link_id: int,
) -> Response:
    """Owner-only update / delete jednoho odkazu."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return Response(status=status.HTTP_404_NOT_FOUND)

    try:
        link = EventLink.objects.get(pk=link_id, event=event)
    except EventLink.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        link.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    from .serializers import EventLinkSerializer

    ser = EventLinkSerializer(link, data=request.data, partial=True)
    ser.is_valid(raise_exception=True)
    ser.save()
    return Response(EventLinkSerializer(link).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_export_zip(
    request: Request, workspace_slug: str, event_slug: str
) -> HttpResponse:
    """Komplexní export akce jako ZIP — pro follow-up práci mimo aplikaci
    (Excel, AI analýza, offline záloha). Obsah:
    - `event.json` — meta, landing bloky, dotazníkové sekce, required docs
    - `participants.csv` — seznam RSVPs + odpovědi dotazníku
    - `feedback.csv` — post-event zpětné vazby
    - `checklist.csv` — roadmap úkoly

    Vše CSVčka s UTF-8 BOM + `;` delimiter (Excel + česká lokalizace).
    """
    import io
    import zipfile

    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return HttpResponse(status=404)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("event.json", _event_json_bytes(event))
        zf.writestr("participants.csv", _participants_csv_bytes(event))
        zf.writestr("feedback.csv", _feedback_csv_bytes(event))
        zf.writestr("checklist.csv", _checklist_csv_bytes(event))

    resp = HttpResponse(buf.getvalue(), content_type="application/zip")
    resp["Content-Disposition"] = (
        f'attachment; filename="{event.slug}-export.zip"'
    )
    return resp


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_feedback_csv(
    request: Request, workspace_slug: str, event_slug: str
) -> HttpResponse:
    """CSV export všech zpětných vazeb k akci. Sdílí builder s
    komplexním exportem (`_feedback_csv_bytes`)."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return HttpResponse(status=404)

    resp = HttpResponse(
        _feedback_csv_bytes(event), content_type="text/csv; charset=utf-8"
    )
    resp["Content-Disposition"] = (
        f'attachment; filename="zpetne-vazby-{event.slug}.csv"'
    )
    return resp


# ------------------------------------------------------------------ costing


def _summarize_costing(event: Event, costing: EventCosting) -> dict:
    """Spočte plán vs skutečnost, break-even, doporučenou cenu, výnosy
    a zisk. Pure function — žádné DB writes; jen čte řádky costing +
    RSVP county + `event.price_amount`.

    Když `expected_paying_count` nebo `paid_count` je 0/None, per-person
    total pro danou stranu vrátí None (dashboard pak ukáže „N/A" místo
    ZeroDivisionError)."""
    from decimal import Decimal

    items = list(costing.items.all())
    expected_n = costing.expected_paying_count or 0
    paid_n = (
        RSVP.objects.filter(
            event=event, status=RSVP.STATUS_YES, is_organizer=False,
            payment_status=RSVP.PAYMENT_PAID,
        ).count()
    )
    confirmed_n = (
        RSVP.objects.filter(
            event=event, status=RSVP.STATUS_YES, is_organizer=False,
        ).count()
    )

    def _side_total(field: str, n_persons: int) -> Decimal | None:
        # None = pro tuto stranu chybí data (nemá cenu per-person bez N).
        any_present = False
        total = Decimal("0")
        for it in items:
            amt = getattr(it, field)
            if amt is None:
                continue
            any_present = True
            if it.kind == EventCostItem.KIND_PER_PERSON:
                if n_persons <= 0:
                    # Per-person řádek bez N → nemůžu spočítat spolehlivě
                    return None
                total += amt * n_persons
            else:
                total += amt
        return total if any_present else None

    plan_total = _side_total("planned_amount", expected_n)
    actual_total = _side_total("actual_amount", paid_n)

    def _break_even(total: Decimal | None, n: int) -> Decimal | None:
        if total is None or n <= 0:
            return None
        return (total / n).quantize(Decimal("0.01"))

    break_even_plan = _break_even(plan_total, expected_n)
    break_even_actual = _break_even(actual_total, paid_n)

    suggested_price = None
    if break_even_plan is not None and costing.margin_pct is not None:
        suggested_price = (
            break_even_plan * (Decimal("1") + costing.margin_pct / Decimal("100"))
        ).quantize(Decimal("0.01"))

    # Očekávané výnosy = event.price_amount * expected_paying_count.
    price = event.price_amount
    expected_revenue = None
    if price and expected_n > 0:
        expected_revenue = (price * expected_n).quantize(Decimal("0.01"))

    # Skutečné výnosy = součet payment_due_amount za paid RSVPs.
    from django.db.models import Sum

    actual_revenue = (
        RSVP.objects.filter(
            event=event, status=RSVP.STATUS_YES, is_organizer=False,
            payment_status=RSVP.PAYMENT_PAID,
        ).aggregate(s=Sum("payment_due_amount"))["s"]
    )
    if actual_revenue is None:
        actual_revenue = Decimal("0")
    actual_revenue = actual_revenue.quantize(Decimal("0.01"))

    def _profit(rev: Decimal | None, cost: Decimal | None) -> Decimal | None:
        if rev is None or cost is None:
            return None
        return (rev - cost).quantize(Decimal("0.01"))

    return {
        "currency": event.price_currency or "CZK",
        "expected_paying_count": expected_n,
        "confirmed_count": confirmed_n,
        "paid_count": paid_n,
        "plan_total": str(plan_total) if plan_total is not None else None,
        "actual_total": str(actual_total) if actual_total is not None else None,
        "break_even_per_person_plan": (
            str(break_even_plan) if break_even_plan is not None else None
        ),
        "break_even_per_person_actual": (
            str(break_even_actual) if break_even_actual is not None else None
        ),
        "current_price": str(price) if price else None,
        "suggested_price": (
            str(suggested_price) if suggested_price is not None else None
        ),
        "expected_revenue": (
            str(expected_revenue) if expected_revenue is not None else None
        ),
        "actual_revenue": str(actual_revenue),
        "profit_plan": (
            str(_profit(expected_revenue, plan_total))
            if _profit(expected_revenue, plan_total) is not None
            else None
        ),
        "profit_actual": (
            str(_profit(actual_revenue, actual_total))
            if _profit(actual_revenue, actual_total) is not None
            else None
        ),
    }


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def event_costing(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """Meta (enabled/expected/margin/notes) + spočítaný dashboard.

    GET vrací kompletní payload: `meta`, `items`, `summary`.
    PUT upsert meta (bez řádků — ty mají vlastní endpoint)."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return Response(status=status.HTTP_404_NOT_FOUND)

    costing, _ = EventCosting.objects.get_or_create(event=event)

    from .serializers import EventCostingSerializer, EventCostItemSerializer

    if request.method == "PUT":
        ser = EventCostingSerializer(costing, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()

    return Response(
        {
            "meta": EventCostingSerializer(costing).data,
            "items": EventCostItemSerializer(
                costing.items.all().order_by("sort_order", "id"), many=True
            ).data,
            "summary": _summarize_costing(event, costing),
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_cost_items(
    request: Request, workspace_slug: str, event_slug: str
) -> Response:
    """POST vytvoří nový řádek kalkulace."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return Response(status=status.HTTP_404_NOT_FOUND)
    costing, _ = EventCosting.objects.get_or_create(event=event)

    from .serializers import EventCostItemSerializer

    ser = EventCostItemSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    item = EventCostItem.objects.create(costing=costing, **ser.validated_data)
    return Response(
        EventCostItemSerializer(item).data, status=status.HTTP_201_CREATED
    )


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def event_cost_item_detail(
    request: Request,
    workspace_slug: str,
    event_slug: str,
    item_id: int,
) -> Response:
    """PATCH / DELETE jednoho řádku kalkulace."""
    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return Response(status=status.HTTP_404_NOT_FOUND)
    try:
        item = EventCostItem.objects.get(pk=item_id, costing__event=event)
    except EventCostItem.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    from .serializers import EventCostItemSerializer

    ser = EventCostItemSerializer(item, data=request.data, partial=True)
    ser.is_valid(raise_exception=True)
    ser.save()
    return Response(EventCostItemSerializer(item).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_costing_csv(
    request: Request, workspace_slug: str, event_slug: str
) -> HttpResponse:
    """CSV export kalkulace — pro follow-up práci v Excelu."""
    import csv
    from io import StringIO

    event = _load_published_event(workspace_slug, event_slug)
    if event is None or not can_manage_event(request.user, event):
        return HttpResponse(status=404)
    try:
        costing = EventCosting.objects.get(event=event)
    except EventCosting.DoesNotExist:
        return HttpResponse(status=404)

    buf = StringIO()
    buf.write("﻿")  # UTF-8 BOM pro Excel Windows
    w = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_ALL)
    w.writerow([
        "Název",
        "Typ",
        "Plánovaná částka",
        "Skutečná částka",
        "Poznámka",
    ])
    kind_labels = {
        EventCostItem.KIND_FIXED: "Fixní",
        EventCostItem.KIND_PER_PERSON: "Na osobu",
    }
    for it in costing.items.all().order_by("sort_order", "id"):
        w.writerow([
            it.name,
            kind_labels.get(it.kind, it.kind),
            str(it.planned_amount) if it.planned_amount is not None else "",
            str(it.actual_amount) if it.actual_amount is not None else "",
            it.notes,
        ])
    resp = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = (
        f'attachment; filename="kalkulace-{event.slug}.csv"'
    )
    return resp
