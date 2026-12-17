import contextlib

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from accounts.light_user import ExistingVerifiedUserError, create_light_user

from .models import Workspace, WorkspaceMember, WorkspaceSlugAlias
from .serializers import (
    WorkspaceCreateSerializer,
    WorkspacePublicSerializer,
    WorkspaceWriteSerializer,
)


def _resolve_workspace(slug: str) -> Workspace | None:
    """Vrátí Workspace pro daný slug, případně přes WorkspaceSlugAlias.

    2026-09-11: přejmenování komunit (typicky `personal-<id>` cleanup)
    vytváří aliasy — všechny views by měly resolvovat přes tohle,
    aby staré URL nepadaly do 404. Frontend detekuje `slug != param`
    a 308 přesměruje na canonical.
    """
    ws = Workspace.objects.filter(slug=slug).first()
    if ws is not None:
        return ws
    alias = (
        WorkspaceSlugAlias.objects.select_related("workspace")
        .filter(old_slug=slug)
        .first()
    )
    return alias.workspace if alias else None


def _get_workspace_or_alias(slug: str) -> Workspace:
    """Drop-in náhrada za `_get_workspace_or_alias(slug)` — pro
    existující try/except DoesNotExist bloky. Zachovává původní API,
    ale hledá i přes WorkspaceSlugAlias.
    """
    ws = _resolve_workspace(slug)
    if ws is None:
        raise Workspace.DoesNotExist(f"Workspace {slug!r} not found")
    return ws


class WorkspaceContactThrottle(AnonRateThrottle):
    """Per-IP rate limit pro kontaktní formulář. 5 / hodinu / IP.

    Bez tohohle by jediný script-kid mohl ownerovi e-mailovou
    schránku zaplavit přes public formulář. Throttle scope běží
    napříč všemi workspace-y — útok nelze rozjet roundrobinem přes
    víc workspace slugů ze stejné IP.
    """

    scope = "workspace_contact"
    rate = "5/hour"


def _is_owner(user, workspace: Workspace) -> bool:
    """Operational owner-or-admin check. Despite the name, admins pass
    too — matches events.permissions.is_workspace_owner semantics."""
    if not user or not user.is_authenticated:
        return False
    return WorkspaceMember.objects.filter(
        workspace=workspace,
        user=user,
        role__in=[WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN],
    ).exists()


def _can_view_workspace_people(user, workspace: Workspace) -> bool:
    """Anyone who can manage at least one event in this workspace can
    see its Lidé list — owners/admins via WorkspaceMember and event
    co-creators via EventCollaborator. The co-creator's edit screen
    needs this so they can pick a fellow spolutvůrce from the list."""
    if not user or not user.is_authenticated:
        return False
    if _is_owner(user, workspace):
        return True
    from events.models import EventCollaborator
    return EventCollaborator.objects.filter(
        user=user, event__workspace=workspace
    ).exists()


def _wants_children(request: Request) -> bool:
    """``?include_children=1`` — souhrnný CRM přehled vč. podřízených
    komunit (workspaces.crm_hierarchy)."""
    return request.query_params.get("include_children") in ("1", "true")


WORKSPACE_IMAGE_MAX_BYTES = 8 * 1024 * 1024


def _user_role_in_workspace(user, workspace: Workspace) -> str | None:
    """Role jen *aktivního* člena. Pending (čeká na schválení) a removed
    nemají přístup člena — soukromou komunitu ani koncepty akcí nevidí.
    Stav žádosti vrací serializer přes `my_membership`."""
    if not user or not user.is_authenticated:
        return None
    membership = WorkspaceMember.objects.filter(
        workspace=workspace, user=user, status=WorkspaceMember.STATUS_ACTIVE
    ).first()
    return membership.role if membership else None


def _user_is_member(user, workspace: Workspace) -> bool:
    """Jen aktivní člen (viz `_user_role_in_workspace`)."""
    if not user or not user.is_authenticated:
        return False
    return WorkspaceMember.objects.filter(
        workspace=workspace, user=user, status=WorkspaceMember.STATUS_ACTIVE
    ).exists()


@api_view(["GET"])
@permission_classes([AllowAny])
def public_workspace(request: Request, slug: str) -> Response:
    """Public workspace profile (PRD §4.3).

    Visibility rules:
      - public   → 200 to anyone
      - unlisted → 200 to anyone with the URL
      - private  → 200 only to members; 404 otherwise (no existence leak)
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if workspace.visibility == Workspace.VISIBILITY_PRIVATE and not _user_is_member(
        request.user, workspace
    ):
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    serializer = WorkspacePublicSerializer(workspace, context={"request": request})
    return Response(serializer.data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_workspace(request: Request) -> Response:
    """Create a new workspace. The authenticated user becomes its owner.

    Any authenticated user can hit this — there's no "I'm a creator" gate.
    The act of creating the workspace is what makes them one.
    """
    serializer = WorkspaceCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    with transaction.atomic():
        workspace = serializer.save()
        WorkspaceMember.objects.create(
            workspace=workspace,
            user=request.user,
            role=WorkspaceMember.ROLE_OWNER,
        )
    data = WorkspacePublicSerializer(workspace, context={"request": request}).data
    data["my_role"] = WorkspaceMember.ROLE_OWNER
    data["member_count"] = 1
    return Response(data, status=status.HTTP_201_CREATED)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_personal_workspace(request: Request) -> Response:
    """Get-or-create the user's personal workspace.

    Personal workspaces are lazy tenant containers so any user can spin
    up an event without first founding a community. Slug se generuje
    ze jména (2026-09-11 — dřív bylo `personal-<user_id>`, ale to
    vypadalo neprofesionálně v URL; existující workspacy přejmenovala
    migrace 0012).

    Hidden from /api/workspaces/ public discovery and from `mine` if
    the user has other workspaces — they're plumbing, not a destination.
    """
    from django.utils.text import slugify

    user = request.user

    # Existující personal workspace najdeme přes membership (owner) +
    # is_personal, ne přes slug — starý slug `personal-<id>` už tam
    # nebude po migraci 0012.
    existing = (
        Workspace.objects.filter(
            is_personal=True,
            members__user=user,
            members__role=WorkspaceMember.ROLE_OWNER,
        )
        .distinct()
        .first()
    )
    if existing is not None:
        data = WorkspacePublicSerializer(
            existing, context={"request": request}
        ).data
        data["my_role"] = WorkspaceMember.ROLE_OWNER
        return Response(data)

    full_name = user.get_full_name() or user.email.split("@", 1)[0]
    name = f"{full_name} — můj prostor"

    # Slug generujeme jen ze jména (bez „-muj-prostor" suffixu, který
    # slug jen prodlužoval — 2026-09-11). Kolize s existující komunitou
    # dedupujeme přes -N. Fallback `w-<pk>` když je jméno prázdné.
    base = (slugify(full_name) or f"w-{user.pk}")[:50].rstrip("-")
    candidate = base
    n = 2
    while Workspace.objects.filter(slug=candidate).exists():
        suffix = f"-{n}"
        candidate = f"{base[: 50 - len(suffix)]}{suffix}"
        n += 1

    workspace = Workspace.objects.create(
        slug=candidate,
        name=name,
        is_personal=True,
        default_tz="Europe/Prague",
        visibility=Workspace.VISIBILITY_UNLISTED,
    )
    WorkspaceMember.objects.create(
        workspace=workspace,
        user=user,
        role=WorkspaceMember.ROLE_OWNER,
    )
    data = WorkspacePublicSerializer(workspace, context={"request": request}).data
    data["my_role"] = WorkspaceMember.ROLE_OWNER
    return Response(data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_workspaces(request: Request) -> Response:
    """Workspaces the current user belongs to (any role).

    Returns workspace data + viewer's role on each + `can_share_events`
    flag (= true iff user může do téhle komunity sdílet akce — owner/
    admin vždy, members jen pokud `event_sharing_policy=members`).
    """
    memberships = (
        WorkspaceMember.objects.filter(user=request.user)
        .select_related("workspace")
        .exclude(workspace__is_personal=True)
        .order_by("workspace__name")
    )
    out = []
    for m in memberships:
        data = WorkspacePublicSerializer(
            m.workspace, context={"request": request}
        ).data
        data["my_role"] = m.role
        # Sdílet smí jen aktivní člen (pending/removed ne).
        data["can_share_events"] = (
            m.status == WorkspaceMember.STATUS_ACTIVE
            and _user_can_share_events(m.role, m.workspace)
        )
        out.append(data)
    return Response(out)


def _user_can_share_events(role: str, workspace: Workspace) -> bool:
    """Owner + admin smí vždy. Běžný member jen pokud má komunita
    politiku „members". Použito v `my_workspaces` + při validaci
    PATCH event.community_slugs."""
    if role in (WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN):
        return True
    return workspace.event_sharing_policy == Workspace.EVENT_SHARING_MEMBERS


@api_view(["GET", "PATCH"])
@permission_classes([AllowAny])
def workspace_detail(request: Request, slug: str) -> Response:
    """Workspace detail with viewer's role + member count.

    GET — same visibility rules as `public_workspace`. Authenticated members
    additionally see their role; non-members see the public view.
    PATCH — owner-only; updates writable profile fields.
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    viewer_role = _user_role_in_workspace(request.user, workspace)

    if request.method == "PATCH":
        if not _is_owner(request.user, workspace):
            return Response(status=status.HTTP_403_FORBIDDEN)
        serializer = WorkspaceWriteSerializer(
            workspace, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        # Fall through to GET-style response so the client gets the merged view.

    if workspace.visibility == Workspace.VISIBILITY_PRIVATE and viewer_role is None:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    data = WorkspacePublicSerializer(
        workspace, context={"request": request}
    ).data
    data["my_role"] = viewer_role
    data["member_count"] = WorkspaceMember.objects.filter(
        workspace=workspace
    ).count()
    return Response(data)


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def workspace_logo(request: Request, slug: str) -> Response:
    """Owner-only logo upload / delete."""
    return _handle_workspace_image(request, slug, field="logo")


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def workspace_cover(request: Request, slug: str) -> Response:
    """Owner-only cover upload / delete."""
    return _handle_workspace_image(request, slug, field="cover")


def _handle_workspace_image(request: Request, slug: str, *, field: str) -> Response:
    """Shared logic for logo / cover endpoints — keeps the two view bodies
    one-liners. `field` must be "logo" or "cover" (matches Workspace.<field>).
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    file_field = getattr(workspace, field)

    if request.method == "DELETE":
        if file_field:
            file_field.delete(save=False)
            setattr(workspace, field, None)
            del_fields = [field]
            if field == "logo":
                workspace.logo_transparent = False
                del_fields.append("logo_transparent")
            workspace.save(update_fields=del_fields)
        return Response(
            WorkspacePublicSerializer(workspace, context={"request": request}).data
        )

    upload = request.FILES.get(field) or request.FILES.get("image")
    if not upload:
        return Response(
            {"detail": "Soubor je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if upload.size > WORKSPACE_IMAGE_MAX_BYTES:
        mb = WORKSPACE_IMAGE_MAX_BYTES // (1024 * 1024)
        return Response(
            {"detail": f"Obrázek je moc velký — maximum je {mb} MB."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Same downscale + JPEG pipeline as event uploads — phones produce
    # multi-megabyte JPEGs that crush mobile pageload time otherwise.
    # Logos are usually small (rare for someone to upload a 4000px
    # logo), but the helper short-circuits when the source is already
    # under max_dim so calling it costs nothing in the common case.
    #
    # Logo path: `preserve_alpha=True` — když má zdroj skutečnou
    # transparency (typicky monochromatická ikona), uložíme PNG s
    # alpha místo JPEG s bílým composite. Landing pak render bez
    # bílého rám containeru → user nedostane „černý rámeček kolem
    # kruhu" artefakt.
    from events.image_utils import (
        UnsupportedImageError,
        _detect_alpha,
        downscale_upload,
    )

    is_logo = field == "logo"
    logo_has_alpha = False
    if is_logo:
        # Sanity-detekce alpha PŘED downscale — potřebujeme flag pro
        # DB, downscale_upload sám flag nevrací.
        try:
            from PIL import Image, ImageOps

            upload.seek(0)
            _probe = ImageOps.exif_transpose(Image.open(upload))
            logo_has_alpha = _detect_alpha(_probe)
        except Exception:
            # Corrupt / unsupported — downscale to zachytí a vrátí 400.
            logo_has_alpha = False

    try:
        processed = downscale_upload(upload, preserve_alpha=is_logo)
    except UnsupportedImageError as exc:
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if file_field:
        file_field.delete(save=False)
    setattr(workspace, field, processed)
    update_fields = [field]
    # Fresh cover = fresh crop. Reset focal na center + zoom 100 %,
    # ať uživatel nedostane starý výřez na jiné fotce. Logo focal
    # nemá (je to 1:1 kontejner na malý grafický prvek).
    if field == "cover":
        workspace.cover_focal_x = 50.0
        workspace.cover_focal_y = 50.0
        workspace.cover_zoom = 100.0
        update_fields.extend(["cover_focal_x", "cover_focal_y", "cover_zoom"])
    if is_logo:
        workspace.logo_transparent = logo_has_alpha
        update_fields.append("logo_transparent")
    workspace.save(update_fields=update_fields)
    return Response(
        WorkspacePublicSerializer(workspace, context={"request": request}).data
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def workspace_events(request: Request, slug: str) -> Response:
    """Events for a single workspace.

    Public visitors see only `published` (and `closed` / `completed`) events.
    Workspace members see all statuses incl. draft.
    """
    # Local import to keep module-load order clean.
    from events.models import Event
    from events.serializers import EventSummarySerializer

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    viewer_role = _user_role_in_workspace(request.user, workspace)

    if workspace.visibility == Workspace.VISIBILITY_PRIVATE and viewer_role is None:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    # An event shows up in this workspace's list if it's *owned* by this
    # workspace OR has been shared into it (Slice 3 cross-workspace m2m).
    #
    # Nested community propagation (Slice 3 vize „community awareness"):
    # když má tato workspace parent s active linkem, přidáme i parent's
    # eventy — Olaf Adventures kemp se zobrazí i členům lokální komunity,
    # aniž by museli explicitně přidat parent do shared_workspaces
    # každé akce.
    from django.db.models import Q

    lookup_workspaces = {workspace.pk}
    parent = workspace.parent_community
    depth = 0
    while (
        parent is not None
        and workspace.parent_link_status == Workspace.PARENT_LINK_ACTIVE
        and depth < 20
    ):
        lookup_workspaces.add(parent.pk)
        # Grandparent chain — pokud budoucí verze umožní hlubší
        # hierarchii. Prozatím two-tier, ale query je připravená.
        if parent.parent_link_status != Workspace.PARENT_LINK_ACTIVE:
            break
        parent = parent.parent_community
        depth += 1

    qs = (
        Event.objects.filter(
            Q(workspace_id__in=lookup_workspaces)
            | Q(shared_workspaces__in=lookup_workspaces)
        )
        .select_related("workspace")
        .distinct()
    )
    if viewer_role is None:
        qs = qs.exclude(status=Event.STATUS_DRAFT)
    qs = qs.order_by("-starts_at")
    return Response(
        EventSummarySerializer(
            qs, many=True, context={"request": request}
        ).data
    )


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([WorkspaceContactThrottle])
def workspace_contact(request: Request, slug: str) -> Response:
    """Public contact form — pošle zprávu na e-mail uložený v
    `workspace.social_links.email`.

    Owner-ovou e-mail adresu nikdy nevracíme v public response
    (WorkspacePublicSerializer ji stripe), takže k odeslání musí
    user projít tímhle endpointem. Throttle 5/h/IP brání spam-loop.

    Vstup: {name, email, message}. Reply-to nastavíme na user-ův
    e-mail, takže owner odpovídá přímo v mailovém klientu.
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if workspace.visibility == Workspace.VISIBILITY_PRIVATE:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    contact_email = (workspace.social_links or {}).get("email")
    if not contact_email:
        return Response(
            {"detail": "Tato komunita zatím nemá vyplněný kontaktní e-mail."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    name = (request.data.get("name") or "").strip()
    sender_email = (request.data.get("email") or "").strip()
    message = (request.data.get("message") or "").strip()

    errors: dict[str, str] = {}
    if not name:
        errors["name"] = "Vyplň prosím tvoje jméno."
    if not sender_email or "@" not in sender_email:
        errors["email"] = "Vyplň platný e-mail, kam ti správce odpoví."
    if not message:
        errors["message"] = "Napiš krátkou zprávu, na co se ptáš."
    if len(message) > 5000:
        errors["message"] = "Zpráva je moc dlouhá (max 5 000 znaků)."
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)

    with contextlib.suppress(Exception):
        from notifications.email_sender import send_branded_email

        send_branded_email(
            subject=f"[{workspace.name}] Zpráva přes kontaktní formulář",
            template_base="emails/workspace_contact",
            context={
                "workspace": workspace,
                "sender_name": name,
                "sender_email": sender_email,
                "message": message,
            },
            recipient_list=[contact_email],
            reply_to=[sender_email],
        )

    return Response({"sent": True})


# ---------------------------------------------------------------------------
# Slice 9 — Členové komunity (owner-only views)
# ---------------------------------------------------------------------------


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_members(request: Request, slug: str) -> Response:
    """List explicit, active WorkspaceMembers for the community roster.

    V2: members are an explicit relationship, not RSVP-derived. A row
    here means the owner deliberately added the person (or the V1
    backfill carried them over from a non-cancelled RSVP). RSVPers who
    are not members go through the /participants/ endpoint and can be
    promoted to members via /members/add/.

    Each row is enriched with RSVP stats (total / upcoming / past) so
    the CRM table can show "what they've registered for" alongside
    their membership status, but the canonical filter is the member
    row, not the RSVP.

    Owner-only because it includes contact info.
    """
    from django.db.models import Count, Max
    from django.db.models import Q as DQ
    from django.utils import timezone

    from events.models import RSVP, Event

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if _wants_children(request):
        # Souhrn přes hierarchii jen pro owner/admin této komunity —
        # spolupořadatelé akcí (EventCollaborator) ho neuvidí.
        if not _is_owner(request.user, workspace):
            return Response(status=status.HTTP_403_FORBIDDEN)
        from .crm_hierarchy import members_summary

        return Response(members_summary(workspace, request))

    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    event_ids = list(
        Event.objects.filter(
            DQ(workspace=workspace) | DQ(shared_workspaces=workspace)
        )
        .values_list("id", flat=True)
        .distinct()
    )

    now = timezone.now()
    memberships = (
        WorkspaceMember.objects.filter(
            workspace=workspace,
            status=WorkspaceMember.STATUS_ACTIVE,
        )
        .select_related("user")
        .annotate(
            total_rsvps=Count(
                "user__rsvps",
                filter=DQ(user__rsvps__event_id__in=event_ids)
                & ~DQ(user__rsvps__status=RSVP.STATUS_CANCELLED),
                distinct=True,
            ),
            upcoming_rsvps=Count(
                "user__rsvps",
                filter=DQ(
                    user__rsvps__event_id__in=event_ids,
                    user__rsvps__event__ends_at__gte=now,
                )
                & ~DQ(user__rsvps__status=RSVP.STATUS_CANCELLED),
                distinct=True,
            ),
            past_rsvps=Count(
                "user__rsvps",
                filter=DQ(
                    user__rsvps__event_id__in=event_ids,
                    user__rsvps__event__ends_at__lt=now,
                )
                & ~DQ(user__rsvps__status=RSVP.STATUS_CANCELLED),
                distinct=True,
            ),
            last_rsvp_at=Max(
                "user__rsvps__created_at",
                filter=DQ(user__rsvps__event_id__in=event_ids)
                & ~DQ(user__rsvps__status=RSVP.STATUS_CANCELLED),
            ),
        )
        .order_by("-joined_at", "user_id")
    )

    # Pull profile (note + tag ids) per user in one query — keeps the
    # roster response O(1) regardless of how many tags are attached.
    from .models import PersonProfile
    profiles_by_user: dict[int, PersonProfile] = {
        p.user_id: p
        for p in PersonProfile.objects.filter(
            workspace=workspace
        ).prefetch_related("tags")
    }

    from discussions.serializers import _author_avatar_payload

    return Response(
        [
            {
                "id": m.user.id,
                "profile_slug": m.user.profile_slug,
                "email": m.user.email,
                "first_name": m.user.first_name,
                "last_name": m.user.last_name,
                "full_name": m.user.get_full_name(),
                "phone": m.user.phone,
                "avatar": _author_avatar_payload(m.user, request),
                "total_rsvps": m.total_rsvps,
                "upcoming_rsvps": m.upcoming_rsvps,
                "past_rsvps": m.past_rsvps,
                "last_rsvp_at": m.last_rsvp_at,
                "role": m.role,
                "joined_at": m.joined_at,
                "note": (
                    profiles_by_user[m.user_id].note
                    if m.user_id in profiles_by_user
                    else ""
                ),
                "tag_ids": (
                    [t.id for t in profiles_by_user[m.user_id].tags.all()]
                    if m.user_id in profiles_by_user
                    else []
                ),
            }
            for m in memberships
        ]
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_member_detail(
    request: Request, slug: str, user_id: int
) -> Response:
    """Profile + RSVP history for one member, scoped to this workspace."""
    from django.db.models import Q as DQ

    from accounts.models import User
    from events.models import RSVP, Event

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    try:
        member = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    event_ids = list(
        Event.objects.filter(
            DQ(workspace=workspace) | DQ(shared_workspaces=workspace)
        )
        .values_list("id", flat=True)
        .distinct()
    )

    rsvps = (
        RSVP.objects.filter(user=member, event_id__in=event_ids)
        .select_related("event")
        .order_by("-event__starts_at")
    )

    return Response(
        {
            "id": member.id,
            "email": member.email,
            "first_name": member.first_name,
            "last_name": member.last_name,
            "full_name": member.get_full_name(),
            "phone": member.phone,
            "bio": member.bio,
            "fitness_level": member.fitness_level,
            "diet": member.diet,
            "tshirt_size": member.tshirt_size,
            "rsvps": [
                {
                    "id": r.id,
                    "event_slug": r.event.slug,
                    "event_title": r.event.title,
                    "event_starts_at": r.event.starts_at,
                    "event_workspace_slug": r.event.workspace.slug,
                    "status": r.status,
                    "payment_status": r.payment_status,
                    "created_at": r.created_at,
                }
                for r in rsvps
            ],
        }
    )


# ---------------------------------------------------------------------------
# V2 explicit membership — add / remove / participants
# ---------------------------------------------------------------------------


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_member_remove(
    request: Request, slug: str, user_id: int
) -> Response:
    """Remove a member from the community (status → removed).

    Idempotent: removing an already-removed row is a no-op (returns
    200). RSVPs and PersonProfile are NOT touched — the person can
    still appear in /participants/ if they have RSVPs, and the owner
    can add them back any time.

    Guards (mirror promote/demote logic to avoid surprises):
      - 400 if target is OWNER (must hand over first)
      - 400 if target is ADMIN (must demote first — keeps the audit
        trail of "lost admin" separate from "removed from community")
      - 400 if caller is removing themselves (use /members/handover/
        to leave the workspace cleanly)
      - 403 if caller is not workspace owner/admin
    """
    from events.permissions import is_workspace_super_admin

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not is_workspace_super_admin(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if request.user.id == user_id:
        return Response(
            {"detail": "Sebe nemůžeš odebrat. Pokud chceš opustit komunitu, předej nejdřív vlastnictví."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        member = WorkspaceMember.objects.get(
            workspace=workspace, user_id=user_id
        )
    except WorkspaceMember.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if member.role == WorkspaceMember.ROLE_OWNER:
        return Response(
            {"detail": "Ownera nelze odebrat — předej nejdřív vlastnictví."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if member.role == WorkspaceMember.ROLE_ADMIN:
        return Response(
            {"detail": "Admina nejdřív degraduj na člena, pak ho odeber."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if member.status == WorkspaceMember.STATUS_ACTIVE:
        member.status = WorkspaceMember.STATUS_REMOVED
        member.save(update_fields=["status"])
        _audit_membership_change(
            actor=request.user,
            workspace=workspace,
            action="remove",
            removed_user_id=user_id,
        )
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_participants(request: Request, slug: str) -> Response:
    """List users who have RSVPed to workspace events but are NOT
    active community members.

    Owner workflow: see the "Účastníci" sub-view, pick rows that
    deserve to be members, hit "Přidat do komunity" → POST
    /members/add/ with the selected user_ids. The reverse direction
    (an active member who hasn't RSVPed) doesn't surface here — that's
    just an explicitly added member with no event history yet.
    """
    from django.db.models import Count, Max
    from django.db.models import Q as DQ
    from django.utils import timezone

    from accounts.models import User
    from events.models import RSVP, Event

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if _wants_children(request):
        # Souhrn přes hierarchii jen pro owner/admin této komunity —
        # spolupořadatelé akcí (EventCollaborator) ho neuvidí.
        if not _is_owner(request.user, workspace):
            return Response(status=status.HTTP_403_FORBIDDEN)
        from .crm_hierarchy import participants_summary

        return Response(participants_summary(workspace))

    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    event_ids = list(
        Event.objects.filter(
            DQ(workspace=workspace) | DQ(shared_workspaces=workspace)
        )
        .values_list("id", flat=True)
        .distinct()
    )

    # Exclude both active AND removed members. Removed = owner explicitly
    # kicked them out — they don't belong in the "Přidat do komunity"
    # candidate list (would be confusing). They're surfaced separately
    # via /removed-members/ for undo.
    any_member_ids = set(
        WorkspaceMember.objects.filter(workspace=workspace).values_list(
            "user_id", flat=True
        )
    )

    now = timezone.now()
    users = (
        User.objects.filter(rsvps__event_id__in=event_ids)
        .exclude(rsvps__status=RSVP.STATUS_CANCELLED)
        .exclude(id__in=any_member_ids)
        .annotate(
            total_rsvps=Count(
                "rsvps",
                filter=DQ(rsvps__event_id__in=event_ids)
                & ~DQ(rsvps__status=RSVP.STATUS_CANCELLED),
                distinct=True,
            ),
            upcoming_rsvps=Count(
                "rsvps",
                filter=DQ(
                    rsvps__event_id__in=event_ids,
                    rsvps__event__ends_at__gte=now,
                )
                & ~DQ(rsvps__status=RSVP.STATUS_CANCELLED),
                distinct=True,
            ),
            last_rsvp_at=Max(
                "rsvps__created_at",
                filter=DQ(rsvps__event_id__in=event_ids)
                & ~DQ(rsvps__status=RSVP.STATUS_CANCELLED),
            ),
        )
        .distinct()
        .order_by("-last_rsvp_at")
    )

    return Response(
        [
            {
                "id": u.id,
                "email": u.email,
                "full_name": u.get_full_name(),
                "phone": u.phone,
                "total_rsvps": u.total_rsvps,
                "upcoming_rsvps": u.upcoming_rsvps,
                "last_rsvp_at": u.last_rsvp_at,
            }
            for u in users
        ]
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_removed_members(
    request: Request, slug: str
) -> Response:
    """List members the owner explicitly removed.

    Surfaces them as a collapsed "Odebraní členové" section in the UI
    — useful for undo (re-add via standard /members/add/ flow). Doesn't
    include RSVP stats; if owner wants those they'll re-add and see
    them in the regular member roster.
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    rows = (
        WorkspaceMember.objects.filter(
            workspace=workspace,
            status=WorkspaceMember.STATUS_REMOVED,
        )
        .select_related("user")
        .order_by("-joined_at", "user_id")
    )
    return Response(
        [
            {
                "id": m.user_id,
                "email": m.user.email,
                "full_name": m.user.get_full_name(),
                "removed_at": m.joined_at,
            }
            for m in rows
        ]
    )


def _audit_membership_change(
    *,
    actor,
    workspace,
    action: str,
    added_user_ids: list[int] | None = None,
    removed_user_id: int | None = None,
) -> None:
    """Audit log for explicit add / remove. Promote / demote keep
    using `_audit_role_change` — those are role transitions, this is
    membership presence."""
    from audit.models import AuditLog
    from audit.services import log as audit_log

    if action == "add" and added_user_ids:
        summary = (
            f"Přidal {len(added_user_ids)} členů do komunity"
            if len(added_user_ids) != 1
            else "Přidal člena do komunity"
        )
        audit_log(
            actor=actor,
            action=AuditLog.ACTION_MEMBER_ADD,
            workspace=workspace,
            target_type="workspace_member",
            target_id=workspace.pk,
            summary=summary,
            payload={"added_user_ids": added_user_ids},
        )
    elif action == "remove" and removed_user_id is not None:
        audit_log(
            actor=actor,
            action=AuditLog.ACTION_MEMBER_REMOVE,
            workspace=workspace,
            target_type="workspace_member",
            target_id=removed_user_id,
            summary="Odebral člena z komunity",
            payload={"removed_user_id": removed_user_id},
        )


# ---------------------------------------------------------------------------
# Multi-admin — promote / demote (super-admin only)
# ---------------------------------------------------------------------------


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_member_promote(
    request: Request, slug: str, user_id: int
) -> Response:
    """Promote a member to admin (super-admin only). No-ops if already
    admin or owner."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    from events.permissions import is_workspace_super_admin

    if not is_workspace_super_admin(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    from accounts.models import User
    from events.models import RSVP

    # Sanity-check that the target user has any presence in this
    # workspace at all (RSVP or existing membership) — we don't want
    # owners promoting strangers via id-guessing.
    try:
        target = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    has_presence = (
        RSVP.objects.filter(
            user=target, event__workspace=workspace
        ).exists()
        or WorkspaceMember.objects.filter(
            workspace=workspace, user=target
        ).exists()
    )
    if not has_presence:
        return Response(
            {"detail": "Tento uživatel není v komunitě (žádný RSVP ani členství)."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    member, _ = WorkspaceMember.objects.get_or_create(
        workspace=workspace,
        user=target,
        defaults={"role": WorkspaceMember.ROLE_MEMBER},
    )
    if member.role == WorkspaceMember.ROLE_OWNER:
        return Response(
            {"detail": "Owner už má všechna práva."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if member.role != WorkspaceMember.ROLE_ADMIN:
        old_role = member.role
        member.role = WorkspaceMember.ROLE_ADMIN
        member.save(update_fields=["role"])
        _audit_role_change(
            actor=request.user,
            workspace=workspace,
            member=member,
            old_role=old_role,
            new_role=member.role,
        )
    return Response({"user_id": member.user_id, "role": member.role})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_member_demote(
    request: Request, slug: str, user_id: int
) -> Response:
    """Demote an admin back to member (super-admin only). Cannot demote
    the owner — there must always be at least one owner."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    from events.permissions import is_workspace_super_admin

    if not is_workspace_super_admin(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    try:
        member = WorkspaceMember.objects.get(workspace=workspace, user_id=user_id)
    except WorkspaceMember.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if member.role == WorkspaceMember.ROLE_OWNER:
        return Response(
            {"detail": "Ownera nelze degradovat — předej nejdřív vlastnictví."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if member.role != WorkspaceMember.ROLE_MEMBER:
        old_role = member.role
        member.role = WorkspaceMember.ROLE_MEMBER
        member.save(update_fields=["role"])
        _audit_role_change(
            actor=request.user,
            workspace=workspace,
            member=member,
            old_role=old_role,
            new_role=member.role,
        )
    return Response({"user_id": member.user_id, "role": member.role})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_member_handover(
    request: Request, slug: str, user_id: int
) -> Response:
    """Hand over ownership to another admin (super-admin only).

    Atomically swaps roles: caller (current owner) becomes admin;
    target (must be admin) becomes owner. The new owner can then
    demote / remove the old one if they choose. This is the only
    way to change the workspace owner — single-owner invariant is
    preserved by the swap.
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    from django.db import transaction

    from events.permissions import is_workspace_super_admin

    if not is_workspace_super_admin(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if request.user.id == user_id:
        return Response(
            {"detail": "Vlastnictví nemůžeš předat sám sobě."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        target = WorkspaceMember.objects.get(
            workspace=workspace, user_id=user_id
        )
    except WorkspaceMember.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if target.role != WorkspaceMember.ROLE_ADMIN:
        return Response(
            {
                "detail": (
                    "Vlastnictví můžeš předat jen někomu, kdo už je adminem. "
                    "Nejdřív ho povyš na admina."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    me = WorkspaceMember.objects.get(workspace=workspace, user=request.user)
    with transaction.atomic():
        me.role = WorkspaceMember.ROLE_ADMIN
        me.save(update_fields=["role"])
        target.role = WorkspaceMember.ROLE_OWNER
        target.save(update_fields=["role"])

    _audit_role_change(
        actor=request.user,
        workspace=workspace,
        member=target,
        old_role=WorkspaceMember.ROLE_ADMIN,
        new_role=target.role,
    )
    _audit_role_change(
        actor=request.user,
        workspace=workspace,
        member=me,
        old_role=WorkspaceMember.ROLE_OWNER,
        new_role=me.role,
    )

    return Response(
        {
            "new_owner_id": target.user_id,
            "old_owner_id": me.user_id,
            "old_owner_role": me.role,
        }
    )


def _audit_role_change(
    *, actor, workspace, member, old_role: str, new_role: str
) -> None:
    """Single source of truth for the workspace_member.role_change audit row."""
    from audit.models import AuditLog
    from audit.services import log as audit_log

    target_name = (
        member.user.get_full_name() if member.user_id else "(unknown user)"
    )
    audit_log(
        actor=actor,
        action=AuditLog.ACTION_MEMBER_ROLE_CHANGE,
        workspace=workspace,
        target_type="workspace_member",
        target_id=member.pk,
        summary=(
            f'Změnil roli {target_name}: {old_role} → {new_role}'
        ),
        payload={
            "user_id": member.user_id,
            "old_role": old_role,
            "new_role": new_role,
        },
    )


# ---------------------------------------------------------------------------
# Lidé CRM — workspace-scoped tags + per-person notes + CSV export
# ---------------------------------------------------------------------------


def _serialize_tag(t) -> dict:
    return {
        "id": t.id,
        "name": t.name,
        "color": t.color,
        "sort_order": t.sort_order,
    }


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def person_tags(request: Request, slug: str) -> Response:
    """List + create tags for a workspace's Lidé CRM."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    from .models import PersonTag

    if request.method == "GET":
        qs = PersonTag.objects.filter(workspace=workspace)
        return Response([_serialize_tag(t) for t in qs])

    # Create. Owner/admin only — co-creators are read-only on tags so
    # they can't pollute the workspace vocabulary.
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)
    name = (request.data.get("name") or "").strip()
    if not name:
        return Response(
            {"name": "Tag musí mít název."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    color = (request.data.get("color") or "").strip()[:20]
    tag, created = PersonTag.objects.get_or_create(
        workspace=workspace,
        name=name[:40],
        defaults={"color": color},
    )
    return Response(
        _serialize_tag(tag),
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def person_tag_detail(request: Request, slug: str, tag_id: int) -> Response:
    """Rename / recolor / delete a tag. Owner/admin only.

    Deleting a tag drops it from everyone it was assigned to (cascade
    via the m2m through table); profiles + people stay untouched."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    from .models import PersonTag

    try:
        tag = PersonTag.objects.get(pk=tag_id, workspace=workspace)
    except PersonTag.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        tag.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    if "name" in request.data:
        n = str(request.data["name"]).strip()
        if n:
            tag.name = n[:40]
    if "color" in request.data:
        tag.color = str(request.data["color"]).strip()[:20]
    if "sort_order" in request.data:
        with contextlib.suppress(TypeError, ValueError):
            tag.sort_order = int(request.data["sort_order"])
    tag.save()
    return Response(_serialize_tag(tag))


def _get_or_create_profile(workspace, user):
    """Profiles are lazy — create on first write only."""
    from .models import PersonProfile

    profile, _ = PersonProfile.objects.get_or_create(
        workspace=workspace, user=user
    )
    return profile


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def person_note(request: Request, slug: str, user_id: int) -> Response:
    """Set the free-text CRM note on a person within this workspace."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    from accounts.models import User

    try:
        person = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    profile = _get_or_create_profile(workspace, person)
    profile.note = str(request.data.get("note") or "")[:5000]
    profile.save(update_fields=["note", "updated_at"])
    return Response({"note": profile.note})


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
def person_tag_assignment(
    request: Request, slug: str, user_id: int, tag_id: int
) -> Response:
    """Attach (POST) / detach (DELETE) one tag from one person."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    from accounts.models import User

    from .models import PersonTag

    try:
        person = User.objects.get(pk=user_id)
        tag = PersonTag.objects.get(pk=tag_id, workspace=workspace)
    except (User.DoesNotExist, PersonTag.DoesNotExist):
        return Response(status=status.HTTP_404_NOT_FOUND)

    profile = _get_or_create_profile(workspace, person)
    if request.method == "POST":
        profile.tags.add(tag)
    else:
        profile.tags.remove(tag)
    return Response({"tag_ids": list(profile.tags.values_list("id", flat=True))})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_members_csv(request: Request, slug: str):
    """CSV dump of the Lidé roster — owner-tooling for newsletter
    handoff, accounting, retention review. Includes note + tag names
    so the spreadsheet matches what the owner sees on screen."""
    import csv as _csv
    import io as _io

    from django.db.models import Count, Max
    from django.db.models import Q as DQ
    from django.http import HttpResponse
    from django.utils import timezone

    from accounts.models import User
    from events.models import RSVP, Event

    from .models import PersonProfile

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _can_view_workspace_people(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    event_ids = list(
        Event.objects.filter(
            DQ(workspace=workspace) | DQ(shared_workspaces=workspace)
        )
        .values_list("id", flat=True)
        .distinct()
    )
    now = timezone.now()
    role_user_ids = list(
        WorkspaceMember.objects.filter(workspace=workspace).values_list(
            "user_id", flat=True
        )
    )
    users = (
        User.objects.filter(
            DQ(rsvps__event_id__in=event_ids) | DQ(id__in=role_user_ids)
        )
        .exclude(rsvps__status=RSVP.STATUS_CANCELLED)
        .annotate(
            total_rsvps=Count("rsvps", filter=DQ(rsvps__event_id__in=event_ids)),
            upcoming_rsvps=Count(
                "rsvps",
                filter=DQ(
                    rsvps__event_id__in=event_ids,
                    rsvps__event__ends_at__gte=now,
                )
                & ~DQ(rsvps__status=RSVP.STATUS_CANCELLED),
            ),
            past_rsvps=Count(
                "rsvps",
                filter=DQ(
                    rsvps__event_id__in=event_ids,
                    rsvps__event__ends_at__lt=now,
                )
                & ~DQ(rsvps__status=RSVP.STATUS_CANCELLED),
            ),
            last_rsvp_at=Max("rsvps__created_at"),
        )
        .distinct()
        .order_by("-last_rsvp_at")
    )
    profiles = {
        p.user_id: p
        for p in PersonProfile.objects.filter(workspace=workspace).prefetch_related(
            "tags"
        )
    }
    role_by_user = dict(
        WorkspaceMember.objects.filter(workspace=workspace).values_list(
            "user_id", "role"
        )
    )

    buf = _io.StringIO()
    # Excel-friendly BOM so the UTF-8 column with diacritics renders
    # right when the owner double-clicks the file on macOS / Windows.
    buf.write("﻿")
    w = _csv.writer(buf)
    w.writerow(
        [
            "Jméno",
            "E-mail",
            "Telefon",
            "Role",
            "Akcí celkem",
            "Nadcházejících",
            "Minulých",
            "Poslední registrace",
            "Tagy",
            "Poznámka",
        ]
    )
    for u in users:
        profile = profiles.get(u.id)
        tag_names = (
            ", ".join(t.name for t in profile.tags.all()) if profile else ""
        )
        note = profile.note if profile else ""
        last = u.last_rsvp_at.strftime("%Y-%m-%d") if u.last_rsvp_at else ""
        w.writerow(
            [
                u.get_full_name() or "",
                u.email,
                u.phone or "",
                role_by_user.get(u.id, ""),
                u.total_rsvps,
                u.upcoming_rsvps,
                u.past_rsvps,
                last,
                tag_names,
                note.replace("\n", " ").strip(),
            ]
        )

    filename = f"lide-{workspace.slug}-{timezone.now():%Y-%m-%d}.csv"
    response = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# ---------------------------------------------------------------------------
# Fio bank reconciliation (V1.5 — replaces "Označit zaplaceno" manual flow)
# ---------------------------------------------------------------------------


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_members_bulk_email(
    request: Request, slug: str
) -> Response:
    """Owner-only: send one e-mail to a curated subset of the Lidé roster.

    Body: {user_ids: int[], subject: str, body: str}.

    Each recipient gets their own message (separate To: header) so they
    don't see each other's addresses. The owner is set as Reply-To so
    replies go back to them, not to the platform inbox.

    Bounded to people who already RSVPed to (or hold a role in) this
    workspace — same surface the Lidé endpoint exposes — so owners
    can't spray to arbitrary user ids.
    """
    from django.db.models import Q as DQ

    from accounts.models import User
    from events.models import RSVP, Event

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    user_ids = request.data.get("user_ids")
    subject = (request.data.get("subject") or "").strip()
    body = (request.data.get("body") or "").strip()
    if not isinstance(user_ids, list) or not user_ids:
        return Response(
            {"user_ids": "Vyber alespoň jednoho člověka."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not subject:
        return Response(
            {"subject": "Vyplň předmět."}, status=status.HTTP_400_BAD_REQUEST
        )
    if not body:
        return Response(
            {"body": "Vyplň text e-mailu."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Safety cap — owner sprays to a huge selection would be both a
    # spam vector and a tarpit for the worker. 200 is well above any
    # real OLAF community size for V1.
    if len(user_ids) > 200:
        return Response(
            {"user_ids": "Max 200 příjemců na jedno odeslání."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Roster scope mirrors workspace_members — anyone who's RSVPed
    # to an event in this workspace OR holds a role.
    event_ids = list(
        Event.objects.filter(
            DQ(workspace=workspace) | DQ(shared_workspaces=workspace)
        ).values_list("id", flat=True).distinct()
    )
    role_user_ids = list(
        WorkspaceMember.objects.filter(workspace=workspace).values_list(
            "user_id", flat=True
        )
    )
    eligible_ids = set(
        User.objects.filter(
            DQ(rsvps__event_id__in=event_ids) | DQ(id__in=role_user_ids)
        )
        .exclude(rsvps__status=RSVP.STATUS_CANCELLED)
        .values_list("id", flat=True)
        .distinct()
    )

    sent = 0
    skipped = 0
    author_name = request.user.get_full_name() or request.user.email
    reply_to = [request.user.email] if request.user.email else None
    # Owner's free-form body je vsazen do branded HTML šablony
    # (workspace_broadcast). Reply-To míří zpět na ownera tak že
    # případné odpovědi nelandnou na platform inbox.
    from notifications.email_sender import send_branded_email

    for uid in user_ids:
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            skipped += 1
            continue
        if uid_int not in eligible_ids:
            skipped += 1
            continue
        try:
            recipient = User.objects.get(pk=uid_int)
        except User.DoesNotExist:
            skipped += 1
            continue
        if not recipient.email:
            skipped += 1
            continue
        try:
            send_branded_email(
                subject=subject,
                template_base="emails/workspace_broadcast",
                context={
                    "subject": subject,
                    "body": body,
                    "author_name": author_name,
                    "workspace": workspace,
                },
                recipient_list=[recipient.email],
                reply_to=reply_to,
                fail_silently=True,
            )
            sent += 1
        except Exception:
            skipped += 1

    return Response({"sent": sent, "skipped": skipped})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def workspace_payments_reconcile(request: Request, slug: str) -> Response:
    """Upload a Fio bank CSV ("Stažení v CSV") and auto-mark every
    matched RSVP as paid. Returns a summary so the owner can see what
    landed + what still needs manual handling.

    Permissions: workspace owner/admin only — manipulating payment
    state isn't something co-creators should do.
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    upload = request.FILES.get("file")
    if upload is None:
        return Response(
            {"file": "Nahraj CSV výpis z Fia (Účet → Stažení v CSV)."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if upload.size > 4 * 1024 * 1024:
        return Response(
            {"file": "Výpis je moc velký (max 4 MB)."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from events.payments_reconcile import reconcile_workspace

    result = reconcile_workspace(workspace=workspace, csv_content=upload.read())

    def _tx_dict(tx):
        return {
            "date": tx.when.isoformat() if tx.when else None,
            "amount": str(tx.amount),
            "variable_symbol": tx.variable_symbol,
            "message": tx.message,
            "counterparty": tx.counterparty,
        }

    return Response(
        {
            "total_rows": result.total_rows,
            "credits": result.credits,
            "matched": [
                {
                    "tx": _tx_dict(m.tx),
                    "rsvp_id": m.rsvp_id,
                    "event_title": m.event_title,
                    "user_full_name": m.user_full_name,
                    "user_email": m.user_email,
                    "amount_mismatch": m.amount_mismatch,
                }
                for m in result.matched
            ],
            "unmatched": [_tx_dict(t) for t in result.unmatched],
            "already_paid": [_tx_dict(t) for t in result.already_paid],
        }
    )


# ---------------------------------------------------------------------------
# Workspace invitations — three ways to add a person to a komunita
# ---------------------------------------------------------------------------


def _frontend_base() -> str:
    from django.conf import settings as _s
    return getattr(_s, "FRONTEND_URL", "http://localhost:3000").rstrip("/")


def _send_workspace_invitation_email(invitation):
    """Best-effort: send the e-mail, never let it crash the request."""
    from notifications.email_sender import send_branded_email

    accept_url = f"{_frontend_base()}/invitations/{invitation.token}"
    with contextlib.suppress(Exception):
        send_branded_email(
            subject=f"Pozvánka do komunity {invitation.workspace.name} — olaf",
            template_base="emails/workspace_invitation",
            context={
                "invitation": invitation,
                "workspace": invitation.workspace,
                "accept_url": accept_url,
                "invited_by_name": (
                    invitation.invited_by.get_full_name()
                    if invitation.invited_by
                    else ""
                ),
            },
            recipient_list=[invitation.email],
            fail_silently=True,
        )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_add_existing_member(request: Request, slug: str) -> Response:
    """Owner picks one or more existing users and adds them as members.

    Body:
      - `{user_id: int}` — single add (legacy single-row flow)
      - `{user_ids: [int]}` — bulk add (V2 "Přidat do komunity" multi-select)
      - both can carry `role` ("member" | "admin"); default is member.

    Idempotent per user:
      - missing row → create WorkspaceMember(role=<asked>, status=active)
      - active row with member role + asked admin → promote (member → admin)
      - removed row → reactivate (status=active, joined_at=now)
      - owner row → untouched
    Owner-only.
    """
    from django.utils import timezone

    from accounts.models import User

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    # Accept single or bulk id list. We never silently mix: caller
    # sends one shape or the other.
    raw_single = request.data.get("user_id")
    raw_bulk = request.data.get("user_ids")
    if raw_single is None and not raw_bulk:
        return Response(
            {"user_ids": "Pošli user_id nebo neprázdné user_ids."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    raw_ids = raw_bulk if raw_bulk else [raw_single]
    try:
        user_ids = [int(x) for x in raw_ids]
    except (TypeError, ValueError):
        return Response(
            {"user_ids": "Hodnoty musí být celá čísla."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    requested_role = (request.data.get("role") or "").strip().lower()
    role = (
        WorkspaceMember.ROLE_ADMIN
        if requested_role == WorkspaceMember.ROLE_ADMIN
        else WorkspaceMember.ROLE_MEMBER
    )

    users_by_id = {u.id: u for u in User.objects.filter(id__in=user_ids)}
    not_found = [uid for uid in user_ids if uid not in users_by_id]

    now = timezone.now()
    added: list[int] = []
    reactivated: list[int] = []
    promoted: list[int] = []
    already_active: list[int] = []

    for uid, user in users_by_id.items():
        membership, created = WorkspaceMember.objects.get_or_create(
            workspace=workspace,
            user=user,
            defaults={
                "role": role,
                "status": WorkspaceMember.STATUS_ACTIVE,
                "joined_at": now,
            },
        )
        if created:
            added.append(uid)
            continue
        # Never demote owner via this path.
        if membership.role == WorkspaceMember.ROLE_OWNER:
            already_active.append(uid)
            continue
        changed_fields: list[str] = []
        if membership.status == WorkspaceMember.STATUS_REMOVED:
            membership.status = WorkspaceMember.STATUS_ACTIVE
            membership.joined_at = now
            changed_fields.extend(["status", "joined_at"])
            reactivated.append(uid)
        # Allow upgrade from member → admin (legacy promote-via-add flow).
        if (
            membership.role == WorkspaceMember.ROLE_MEMBER
            and role == WorkspaceMember.ROLE_ADMIN
        ):
            membership.role = WorkspaceMember.ROLE_ADMIN
            changed_fields.append("role")
            promoted.append(uid)
        if changed_fields:
            membership.save(update_fields=changed_fields)
        elif uid not in reactivated:
            already_active.append(uid)

    if added or reactivated:
        _audit_membership_change(
            actor=request.user,
            workspace=workspace,
            action="add",
            added_user_ids=added + reactivated,
        )

    # Legacy single-user shape: keep the original response when the
    # caller used `user_id` so existing frontend code doesn't break.
    if raw_single is not None and raw_bulk is None:
        if not_found:
            return Response(status=status.HTTP_404_NOT_FOUND)
        target_id = user_ids[0]
        membership = WorkspaceMember.objects.get(
            workspace=workspace, user_id=target_id
        )
        return Response(
            {
                "user_id": target_id,
                "role": membership.role,
                "created": target_id in added,
            },
            status=(
                status.HTTP_201_CREATED
                if target_id in added
                else status.HTTP_200_OK
            ),
        )

    return Response(
        {
            "added": added,
            "reactivated": reactivated,
            "promoted": promoted,
            "already_active": already_active,
            "not_found": not_found,
        }
    )


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def workspace_invitations(request: Request, slug: str) -> Response:
    """List pending invitations or create a new one for an e-mail.

    If the e-mail already belongs to a registered user, we skip the
    invitation flow entirely and add them as a member directly — the
    owner doesn't need to wait for the recipient to click an e-mail
    link they could've avoided."""
    from .models import WorkspaceInvitation

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if request.method == "GET":
        qs = WorkspaceInvitation.objects.filter(
            workspace=workspace, status=WorkspaceInvitation.STATUS_PENDING
        ).select_related("invited_by")
        return Response(
            [
                {
                    "id": inv.id,
                    "email": inv.email,
                    "status": inv.status,
                    "invited_by_name": (
                        inv.invited_by.get_full_name() if inv.invited_by else ""
                    ),
                    "created_at": inv.created_at,
                }
                for inv in qs
            ]
        )

    email = (request.data.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return Response(
            {"email": "Zadej platný e-mail."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Caller-chosen role — admin or member. Owner never assignable here.
    requested_role = (request.data.get("role") or "").strip().lower()
    role = (
        WorkspaceMember.ROLE_ADMIN
        if requested_role == WorkspaceMember.ROLE_ADMIN
        else WorkspaceMember.ROLE_MEMBER
    )

    # Short-circuit: if a user with this e-mail already exists, just
    # add them. No invitation needed.
    from accounts.models import User

    existing = User.objects.filter(email__iexact=email).first()
    if existing is not None:
        membership, created = WorkspaceMember.objects.get_or_create(
            workspace=workspace,
            user=existing,
            defaults={"role": role},
        )
        if not created and membership.role == WorkspaceMember.ROLE_MEMBER and role == WorkspaceMember.ROLE_ADMIN:
            membership.role = role
            membership.save(update_fields=["role"])
        return Response(
            {
                "mode": "direct",
                "user_id": existing.id,
                "role": membership.role,
                "created": created,
            },
            status=status.HTTP_201_CREATED,
        )

    # New e-mail → invitation flow. Encode the requested role into the
    # invitation so it sticks when the recipient accepts.
    invitation, created = WorkspaceInvitation.objects.get_or_create(
        workspace=workspace,
        email=email,
        status=WorkspaceInvitation.STATUS_PENDING,
        defaults={"invited_by": request.user, "role": role},
    )
    if created:
        _send_workspace_invitation_email(invitation)
    return Response(
        {
            "mode": "invited",
            "id": invitation.id,
            "email": invitation.email,
            "status": invitation.status,
            "created_at": invitation.created_at,
        },
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_invitations_bulk(request: Request, slug: str) -> Response:
    """Bulk-invite many e-mails in one call.

    Body: { "entries": [{ "email": "...", "role"?: "member|admin" }, ...] }
       or { "emails": "one per line, comma-separated also ok" }
       with optional top-level "role" applied to every row that
       doesn't have its own.

    Each row runs the same logic as the single-invite endpoint:
    existing user → added as member directly; new e-mail →
    invitation row + e-mail. Idempotent — re-uploading the same
    list is a no-op (pending invitation already exists).

    Returns per-row results so the UI can render:
      added: existing users added directly
      invited: new pending invitations
      already_member: noop (already in workspace)
      already_invited: noop (pending invitation already exists)
      invalid: rejected (bad format)
    """
    from accounts.models import User

    from .models import WorkspaceInvitation

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    default_role_raw = (request.data.get("role") or "").strip().lower()
    default_role = (
        WorkspaceMember.ROLE_ADMIN
        if default_role_raw == WorkspaceMember.ROLE_ADMIN
        else WorkspaceMember.ROLE_MEMBER
    )

    raw_entries: list[dict] = []
    if isinstance(request.data.get("entries"), list):
        for row in request.data["entries"]:
            if isinstance(row, dict):
                raw_entries.append(row)
            elif isinstance(row, str):
                raw_entries.append({"email": row})
    elif isinstance(request.data.get("emails"), str):
        # Free-form textarea blob — split on newlines, commas, semicolons.
        import re

        for chunk in re.split(r"[\n,;]+", request.data["emails"]):
            chunk = chunk.strip()
            if chunk:
                raw_entries.append({"email": chunk})

    if not raw_entries:
        return Response(
            {
                "detail": "Body needs 'entries' (list) or 'emails' (string).",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    added: list[dict] = []
    invited: list[dict] = []
    already_member: list[str] = []
    already_invited: list[str] = []
    invalid: list[dict] = []
    seen: set[str] = set()

    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    for entry in raw_entries:
        email = (entry.get("email") or "").strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            invalid.append({"email": email, "reason": "bad-format"})
            continue
        if email in seen:
            # Same e-mail typed twice in one upload — treat the second
            # occurrence as a no-op so counts don't double up.
            continue
        seen.add(email)

        row_role_raw = (entry.get("role") or "").strip().lower()
        role = (
            WorkspaceMember.ROLE_ADMIN
            if row_role_raw == WorkspaceMember.ROLE_ADMIN
            else default_role
        )

        existing = User.objects.filter(email__iexact=email).first()
        if existing is not None:
            membership, created = WorkspaceMember.objects.get_or_create(
                workspace=workspace,
                user=existing,
                defaults={"role": role},
            )
            if created:
                added.append({"email": email, "role": membership.role})
            elif (
                membership.role == WorkspaceMember.ROLE_MEMBER
                and role == WorkspaceMember.ROLE_ADMIN
            ):
                # Bump existing member to admin — useful on re-upload
                # when the role column changed.
                membership.role = role
                membership.save(update_fields=["role"])
                added.append({"email": email, "role": membership.role})
            else:
                already_member.append(email)
            continue

        invitation, created = WorkspaceInvitation.objects.get_or_create(
            workspace=workspace,
            email=email,
            status=WorkspaceInvitation.STATUS_PENDING,
            defaults={"invited_by": request.user, "role": role},
        )
        if created:
            _send_workspace_invitation_email(invitation)
            invited.append({"email": email, "id": invitation.id})
        else:
            already_invited.append(email)

    return Response(
        {
            "added": added,
            "invited": invited,
            "already_member": already_member,
            "already_invited": already_invited,
            "invalid": invalid,
            "total_processed": (
                len(added)
                + len(invited)
                + len(already_member)
                + len(already_invited)
                + len(invalid)
            ),
        },
        status=status.HTTP_200_OK,
    )


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def workspace_invitation_detail(
    request: Request, slug: str, invitation_id: int
) -> Response:
    """Cancel a pending invitation. Owner-only."""
    from .models import WorkspaceInvitation

    try:
        workspace = _get_workspace_or_alias(slug)
        invitation = WorkspaceInvitation.objects.get(
            pk=invitation_id, workspace=workspace
        )
    except (Workspace.DoesNotExist, WorkspaceInvitation.DoesNotExist):
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    if invitation.status == WorkspaceInvitation.STATUS_PENDING:
        invitation.status = WorkspaceInvitation.STATUS_CANCELLED
        invitation.save(update_fields=["status"])
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET", "POST", "DELETE"])
@permission_classes([IsAuthenticated])
def workspace_invite_link(request: Request, slug: str) -> Response:
    """Manage the workspace's public invite link.

    GET → returns current token (empty when disabled).
    POST → generates a fresh token (rotating any previous one).
    DELETE → disables the link (clears the token)."""
    import secrets

    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    base = _frontend_base()

    if request.method == "DELETE":
        workspace.public_invite_token = ""
        workspace.save(update_fields=["public_invite_token"])
        return Response({"public_invite_token": "", "invite_url": ""})

    if request.method == "POST":
        # Generate a fresh url-safe token (rotating any previous).
        workspace.public_invite_token = secrets.token_urlsafe(20)[:32]
        workspace.save(update_fields=["public_invite_token"])

    return Response(
        {
            "public_invite_token": workspace.public_invite_token,
            "invite_url": (
                f"{base}/join/{workspace.public_invite_token}"
                if workspace.public_invite_token
                else ""
            ),
        }
    )


# ---------------------------------------------------------------------------
# Public-facing invitation accept endpoints
# ---------------------------------------------------------------------------


@api_view(["GET"])
@permission_classes([AllowAny])
def invitation_lookup(request: Request, token: str) -> Response:
    """Public lookup of an e-mail invitation by token.

    Returns workspace info + invited e-mail so the accept page can
    render branded copy + check whether the caller's session matches
    the invited e-mail."""
    from .models import WorkspaceInvitation

    try:
        invitation = WorkspaceInvitation.objects.select_related(
            "workspace", "invited_by"
        ).get(token=token)
    except WorkspaceInvitation.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    return Response(
        {
            "email": invitation.email,
            "status": invitation.status,
            "workspace": {
                "slug": invitation.workspace.slug,
                "name": invitation.workspace.name,
                "bio": invitation.workspace.bio,
            },
            "invited_by_name": (
                invitation.invited_by.get_full_name()
                if invitation.invited_by
                else ""
            ),
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def invitation_accept(request: Request, token: str) -> Response:
    """Accept an e-mail invitation. Auth required (sign up first if no
    account). The invitation's e-mail must match the authenticated user
    so an invite link can't be redirected to someone else."""
    from .models import WorkspaceInvitation

    try:
        invitation = WorkspaceInvitation.objects.select_related(
            "workspace"
        ).get(token=token)
    except WorkspaceInvitation.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if invitation.status != WorkspaceInvitation.STATUS_PENDING:
        return Response(
            {"detail": "Pozvánka už není platná."},
            status=status.HTTP_410_GONE,
        )

    if request.user.email.lower() != invitation.email.lower():
        return Response(
            {
                "detail": (
                    "Pozvánka byla zaslána na jiný e-mail. Přihlas se "
                    f"jako {invitation.email}."
                )
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    from django.utils import timezone as _tz

    WorkspaceMember.objects.get_or_create(
        workspace=invitation.workspace,
        user=request.user,
        defaults={"role": invitation.role},
    )
    invitation.status = WorkspaceInvitation.STATUS_ACCEPTED
    invitation.accepted_at = _tz.now()
    invitation.accepted_by = request.user
    invitation.save(
        update_fields=["status", "accepted_at", "accepted_by"]
    )
    return Response({"workspace_slug": invitation.workspace.slug})


@api_view(["GET"])
@permission_classes([AllowAny])
def public_invite_lookup(request: Request, token: str) -> Response:
    """Public lookup by workspace.public_invite_token — used by /join/<token>."""
    try:
        workspace = Workspace.objects.get(public_invite_token=token)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    return Response(
        {
            "workspace": {
                "slug": workspace.slug,
                "name": workspace.name,
                "bio": workspace.bio,
            }
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def public_invite_accept(request: Request, token: str) -> Response:
    """Self-join via a public invite link. No approval step in V1."""
    try:
        workspace = Workspace.objects.get(public_invite_token=token)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    membership, created = WorkspaceMember.objects.get_or_create(
        workspace=workspace,
        user=request.user,
        defaults={"role": WorkspaceMember.ROLE_MEMBER},
    )
    return Response(
        {
            "workspace_slug": workspace.slug,
            "role": membership.role,
            "created": created,
        }
    )


def _serialize_workspace_member(member: WorkspaceMember) -> dict:
    """Minimal workspace member payload — používají workspace_join +
    approve/reject endpointy. `role`, `status`, timestamps, +
    denormalizované jméno / e-mail pro admin cockpit."""
    user = member.user
    return {
        "id": member.pk,
        "user_id": user.pk if user else None,
        "email": user.email if user else None,
        "first_name": user.first_name if user else "",
        "last_name": user.last_name if user else "",
        "role": member.role,
        "status": member.status,
        "joined_at": member.joined_at.isoformat(),
        "decided_at": (
            member.decided_at.isoformat() if member.decided_at else None
        ),
    }


@api_view(["POST"])
@permission_classes([AllowAny])
def workspace_join(request: Request, slug: str) -> Response:
    """Public workspace join request.

    Kdokoli (anon i přihlášený ne-member) může požádat o vstup do
    `visibility=public` workspacu. Vytvoří WorkspaceMember status=pending
    a pošle bell notif všem workspace owners/admins. Owner pak schvaluje
    přes `workspace_member_approve`.

    Anon flow (mirror community_join / rsvp_event):
    - Bez auth headeru musí user poslat `account: {email, first_name,
      last_name, phone?}`. Backend vytvoří guest User (unverified,
      unusable password) a naváže na něj pending WorkspaceMember.
    - Pokud e-mail patří verified účtu, vrací 409 `code=email_has_account`.
      Frontend zobrazí "Přihlas se" dialog místo aby anonyma dostal do
      session vlastníka e-mailu.

    Idempotence:
    - existing active member → 200 `{status: "already_member"}`
    - existing pending → 200 `{status: "already_pending"}`
    - existing removed → přepnout zpět na pending + notif.
    """
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(
            {"detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if workspace.visibility != Workspace.VISIBILITY_PUBLIC:
        # Unlisted i private → self-serve join blokovaný. Unlisted
        # "link-only" znamená share odkaz, ale členství si owner drží
        # pod kontrolou (invite / public_invite_token). Public je jediný
        # self-serve kanál.
        return Response(
            {"detail": "Do této komunity se nelze samostatně přihlásit."},
            status=status.HTTP_403_FORBIDDEN,
        )

    user = request.user if request.user.is_authenticated else None
    if user is None:
        account = request.data.get("account") or {}
        try:
            user = create_light_user(account)
        except ExistingVerifiedUserError:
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
                        "Pro žádost o vstup potřebujeme e-mail, jméno a"
                        " příjmení."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    existing = WorkspaceMember.objects.filter(
        workspace=workspace, user=user
    ).first()
    if existing is not None:
        if existing.status == WorkspaceMember.STATUS_ACTIVE:
            return Response(
                {
                    "status": "already_member",
                    "membership": _serialize_workspace_member(existing),
                }
            )
        if existing.status == WorkspaceMember.STATUS_PENDING:
            return Response(
                {
                    "status": "already_pending",
                    "membership": _serialize_workspace_member(existing),
                }
            )
        # removed → re-request. Přepneme na pending, decided_at nulujeme
        # (nová žádost = nové rozhodnutí čeká).
        existing.status = WorkspaceMember.STATUS_PENDING
        existing.decided_at = None
        existing.save(update_fields=["status", "decided_at"])
        with contextlib.suppress(Exception):
            from .notifications import notify_workspace_join_request

            notify_workspace_join_request(existing)
        return Response(
            {
                "status": "pending",
                "membership": _serialize_workspace_member(existing),
            },
            status=status.HTTP_200_OK,
        )

    member = WorkspaceMember.objects.create(
        workspace=workspace,
        user=user,
        role=WorkspaceMember.ROLE_MEMBER,
        status=WorkspaceMember.STATUS_PENDING,
    )

    with contextlib.suppress(Exception):
        from .notifications import notify_workspace_join_request

        notify_workspace_join_request(member)

    return Response(
        {
            "status": "pending",
            "membership": _serialize_workspace_member(member),
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def workspace_pending_members(request: Request, slug: str) -> Response:
    """List pending workspace membership requests — admin cockpit."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)
    rows = (
        WorkspaceMember.objects.filter(
            workspace=workspace, status=WorkspaceMember.STATUS_PENDING
        )
        .select_related("user")
        .order_by("-joined_at")
    )
    return Response([_serialize_workspace_member(m) for m in rows])


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_member_approve(
    request: Request, slug: str, member_id: int
) -> Response:
    """Approve a pending workspace membership request."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    try:
        member = workspace.members.select_related("user").get(pk=member_id)
    except WorkspaceMember.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if member.status != WorkspaceMember.STATUS_PENDING:
        return Response(
            {"detail": "Členství není ve stavu pending."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    member.status = WorkspaceMember.STATUS_ACTIVE
    member.decided_at = timezone.now()
    member.joined_at = timezone.now()
    member.save(update_fields=["status", "decided_at", "joined_at"])

    with contextlib.suppress(Exception):
        from .notifications import notify_workspace_member_approved

        notify_workspace_member_approved(member)

    from audit.models import AuditLog
    from audit.services import log as audit_log

    applicant_name = (
        member.user.get_full_name() or member.user.email
        if member.user_id
        else "(neznámý)"
    )
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_WORKSPACE_MEMBER_APPROVE,
        workspace=workspace,
        target_type="workspace_member",
        target_id=member.pk,
        summary=(
            f"Schválil žádost {applicant_name} "
            f'o vstup do komunity „{workspace.name}".'
        ),
        payload={
            "workspace_id": workspace.pk,
            "workspace_slug": workspace.slug,
        },
    )

    return Response(_serialize_workspace_member(member))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_member_reject(
    request: Request, slug: str, member_id: int
) -> Response:
    """Reject a pending workspace membership request."""
    try:
        workspace = _get_workspace_or_alias(slug)
    except Workspace.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    if not _is_owner(request.user, workspace):
        return Response(status=status.HTTP_403_FORBIDDEN)

    try:
        member = workspace.members.select_related("user").get(pk=member_id)
    except WorkspaceMember.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if member.status != WorkspaceMember.STATUS_PENDING:
        return Response(
            {"detail": "Členství není ve stavu pending."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    reason = (request.data.get("reason") or "").strip()

    # Reject → status=removed (WorkspaceMember nemá dedicated "declined";
    # removed row zůstává pro re-request idempotence a audit trail).
    member.status = WorkspaceMember.STATUS_REMOVED
    member.decided_at = timezone.now()
    member.save(update_fields=["status", "decided_at"])

    with contextlib.suppress(Exception):
        from .notifications import notify_workspace_member_rejected

        notify_workspace_member_rejected(member, reason=reason)

    from audit.models import AuditLog
    from audit.services import log as audit_log

    applicant_name = (
        member.user.get_full_name() or member.user.email
        if member.user_id
        else "(neznámý)"
    )
    audit_log(
        actor=request.user,
        action=AuditLog.ACTION_WORKSPACE_MEMBER_REJECT,
        workspace=workspace,
        target_type="workspace_member",
        target_id=member.pk,
        summary=(
            f"Zamítl žádost {applicant_name} "
            f'o vstup do komunity „{workspace.name}".'
            + (f" Důvod: {reason}" if reason else "")
        ),
        payload={
            "workspace_id": workspace.pk,
            "workspace_slug": workspace.slug,
            "reason": reason,
        },
    )

    return Response(_serialize_workspace_member(member))


# ---------------------------------------------------------------------------
# Nested community hierarchy — Slice 2 vize „community awareness"
# ---------------------------------------------------------------------------


def _hierarchy_summary(workspace: Workspace) -> dict:
    """Serialize hierarchy stav — parent (pokud je) + children."""
    parent_data = None
    if workspace.parent_community_id:
        parent = workspace.parent_community
        parent_data = {
            "slug": parent.slug,
            "name": parent.name,
            "link_status": workspace.parent_link_status,
        }
    children = workspace.child_communities.all().order_by("name")
    return {
        "workspace_slug": workspace.slug,
        "parent": parent_data,
        "children": [
            {
                "slug": c.slug,
                "name": c.name,
                "link_status": c.parent_link_status,
                "requested_at": (
                    c.parent_requested_at.isoformat()
                    if c.parent_requested_at
                    else None
                ),
            }
            for c in children
        ],
    }


def _would_create_cycle(child: Workspace, proposed_parent: Workspace) -> bool:
    """Bezpečnostní check — proposed parent nesmí být descendant child.
    Prochází parent chain nahoru a hledá child. Max hloubka 20 abychom
    nedostali infinite loop kvůli poškozeným datům."""
    visited = {child.pk}
    current = proposed_parent
    depth = 0
    while current is not None and depth < 20:
        if current.pk in visited:
            return True
        visited.add(current.pk)
        current = current.parent_community
        depth += 1
    return False


@api_view(["GET", "POST", "DELETE"])
@permission_classes([IsAuthenticated])
def workspace_parent(request: Request, slug: str) -> Response:
    """GET  — vrátí current parent info (nebo null) + status.
    POST  — request parent link. Body: {parent_slug}.
           - Když requesting user je owner/admin obou (child i parent) →
             link se aktivuje okamžitě (status=active).
           - Jinak → status=pending, parent admin musí approve.
    DELETE — unlink (owner/admin child community).
    """
    from django.utils import timezone

    workspace = get_object_or_404(Workspace, slug=slug)
    if not _is_owner(request.user, workspace):
        return Response(
            {"detail": "Nemáš oprávnění spravovat hierarchii této komunity."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == "GET":
        return Response(_hierarchy_summary(workspace))

    if request.method == "DELETE":
        if not workspace.parent_community_id:
            return Response(
                {"detail": "Komunita nemá žádného parenta."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        workspace.parent_community = None
        workspace.parent_link_status = ""
        workspace.parent_requested_by = None
        workspace.parent_requested_at = None
        workspace.save(
            update_fields=[
                "parent_community",
                "parent_link_status",
                "parent_requested_by",
                "parent_requested_at",
            ]
        )
        return Response(_hierarchy_summary(workspace))

    # POST
    parent_slug = request.data.get("parent_slug")
    if not parent_slug:
        return Response(
            {"parent_slug": "Chybí `parent_slug` v body."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    parent = Workspace.objects.filter(slug=parent_slug).first()
    if not parent:
        return Response(
            {"detail": f'Parent komunita „{parent_slug}" neexistuje.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if parent.pk == workspace.pk:
        return Response(
            {"detail": "Komunita nemůže být parentem sama sobě."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if _would_create_cycle(workspace, parent):
        return Response(
            {
                "detail": (
                    "Nelze — vytvořilo by to cyklus v hierarchii. "
                    "Proposed parent je descendant této komunity."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Když je requester owner/admin obou stran, aktivuj rovnou.
    is_parent_admin = _is_owner(request.user, parent)
    link_status = (
        Workspace.PARENT_LINK_ACTIVE
        if is_parent_admin
        else Workspace.PARENT_LINK_PENDING
    )
    workspace.parent_community = parent
    workspace.parent_link_status = link_status
    workspace.parent_requested_by = request.user
    workspace.parent_requested_at = timezone.now()
    workspace.save(
        update_fields=[
            "parent_community",
            "parent_link_status",
            "parent_requested_by",
            "parent_requested_at",
        ]
    )
    return Response(_hierarchy_summary(workspace))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_child_approve(
    request: Request, slug: str, child_slug: str
) -> Response:
    """Parent owner/admin schvaluje pending request child komunity.
    Flip status pending → active."""
    parent = get_object_or_404(Workspace, slug=slug)
    if not _is_owner(request.user, parent):
        return Response(
            {"detail": "Nemáš oprávnění spravovat hierarchii této komunity."},
            status=status.HTTP_403_FORBIDDEN,
        )
    child = Workspace.objects.filter(
        slug=child_slug, parent_community=parent
    ).first()
    if not child:
        return Response(
            {"detail": "Neexistuje pending request od této child komunity."},
            status=status.HTTP_404_NOT_FOUND,
        )
    if child.parent_link_status != Workspace.PARENT_LINK_PENDING:
        return Response(
            {
                "detail": (
                    f"Link není v pending stavu (současný: "
                    f"'{child.parent_link_status}')."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    child.parent_link_status = Workspace.PARENT_LINK_ACTIVE
    child.save(update_fields=["parent_link_status"])
    return Response(_hierarchy_summary(parent))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def workspace_child_reject(
    request: Request, slug: str, child_slug: str
) -> Response:
    """Parent owner/admin zamítne pending request. Unlink (parent=null)."""
    parent = get_object_or_404(Workspace, slug=slug)
    if not _is_owner(request.user, parent):
        return Response(
            {"detail": "Nemáš oprávnění spravovat hierarchii této komunity."},
            status=status.HTTP_403_FORBIDDEN,
        )
    child = Workspace.objects.filter(
        slug=child_slug, parent_community=parent
    ).first()
    if not child:
        return Response(
            {"detail": "Neexistuje request od této child komunity."},
            status=status.HTTP_404_NOT_FOUND,
        )
    child.parent_community = None
    child.parent_link_status = ""
    child.parent_requested_by = None
    child.parent_requested_at = None
    child.save(
        update_fields=[
            "parent_community",
            "parent_link_status",
            "parent_requested_by",
            "parent_requested_at",
        ]
    )
    return Response(_hierarchy_summary(parent))
