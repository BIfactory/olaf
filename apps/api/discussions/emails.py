"""Email helpers for discussion-wall notifications.

Two cases in V1:
- Comment added → email the topic author (unless they're the commenter).
- New topic on a workspace or event → email everyone who can see it.

Both respect the recipient's `notify_on_discussion_*` opt-out toggles.
"""
from __future__ import annotations

from django.conf import settings

from accounts.models import User
from events.models import RSVP, Event, EventCollaborator
from workspaces.models import Workspace, WorkspaceMember

from .models import Comment, Topic


def _frontend_url(path: str) -> str:
    base = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
    return f"{base}{path}"


def _comment_url(comment: Comment) -> str:
    """Deep-link přímo na konkrétní komentář v threadu — použito v
    e-mail / push / in-app bell notifikacích o nové odpovědi. Frontend
    DiscussionThread renderuje každý komentář s `id="comment-<pk>"`,
    takže browser scrollne přímo tam. User request 2026-09-10."""
    return f"{_topic_url(comment.topic)}#comment-{comment.pk}"


def _topic_url(topic: Topic) -> str:
    # Deep-link do feedu s expanded target topic. Feed rework 2026-09-10
    # sloučil topic detail do wall feedu (inline diskuze v kartě) —
    # `?t=<id>` říká wall komponentě, aby kartu auto-expandla a
    # scrollnula ji do view. Legacy `/nastenka/<topicId>` routes
    # redirectují sem, aby staré e-mail/bookmark linky nespadly do
    # 404.
    if topic.parent_type == Topic.PARENT_WORKSPACE:
        ws = Workspace.objects.filter(pk=topic.parent_id).first()
        if not ws:
            return _frontend_url("/")
        return _frontend_url(
            f"/workspaces/{ws.slug}?tab=nastenka&t={topic.pk}"
        )
    event = Event.objects.select_related("workspace").filter(
        pk=topic.parent_id
    ).first()
    if not event:
        return _frontend_url("/")
    return _frontend_url(
        f"/events/{event.workspace.slug}/{event.slug}?tab=nastenka&t={topic.pk}"
    )


def _parent_label(topic: Topic) -> str:
    if topic.parent_type == Topic.PARENT_WORKSPACE:
        ws = Workspace.objects.filter(pk=topic.parent_id).first()
        return ws.name if ws else "Komunita"
    event = Event.objects.filter(pk=topic.parent_id).first()
    return event.title if event else "Akce"


def _reply_audience(comment: Comment) -> list[tuple[User, bool]]:
    """Users who should get a reply notification for ``comment``.

    Vrací (user, is_mandatory) — ``is_mandatory=True`` obchází
    ``notify_on_discussion_reply`` opt-out. Rezervováno pro event
    creatora + spolutvůrce (parita s ``send_topic_announce`` — když
    „oznámení nové téma" bypassuje opt-out pro organizátory, ať to
    dělá i „odpověď ve vlákně na jejich akci", jinak by o rozjeté
    diskuzi nevěděli).

    Audience:
    - Autor topicu (pokud sám nekomentuje)
    - Všichni předchozí komentátoři threadu, deduplikovaní
    - Event scope: workspace owner + ``EventCollaborator`` (mandatory)

    Commentera vždy z každé skupiny vyloučíme — žádné self-pingy.
    """
    topic = comment.topic
    commenter_id = comment.author_id

    # user_id → is_mandatory. Když se user objeví v víc skupinách,
    # mandatory vyhrává (organizátor je organizátor, i kdyby zároveň
    # ve vlákně jen jednou komentoval).
    audience: dict[int, bool] = {}

    if topic.author_id and topic.author_id != commenter_id:
        audience[topic.author_id] = False

    prior_commenter_ids = (
        Comment.objects.filter(topic_id=topic.pk)
        .exclude(pk=comment.pk)
        .exclude(author_id__isnull=True)
        .exclude(author_id=commenter_id)
        .values_list("author_id", flat=True)
        .distinct()
    )
    for uid in prior_commenter_ids:
        audience.setdefault(uid, False)

    if topic.parent_type == Topic.PARENT_EVENT:
        event = (
            Event.objects.select_related("workspace")
            .filter(pk=topic.parent_id)
            .first()
        )
        if event is not None:
            owner_id = (
                WorkspaceMember.objects.filter(
                    workspace=event.workspace,
                    role=WorkspaceMember.ROLE_OWNER,
                )
                .values_list("user_id", flat=True)
                .first()
            )
            if owner_id and owner_id != commenter_id:
                audience[owner_id] = True
            collab_ids = (
                EventCollaborator.objects.filter(event=event)
                .exclude(user_id=commenter_id)
                .values_list("user_id", flat=True)
            )
            for uid in collab_ids:
                audience[uid] = True

    if not audience:
        return []

    users_by_id = {
        u.id: u for u in User.objects.filter(id__in=list(audience.keys()))
    }
    return [
        (users_by_id[uid], mandatory)
        for uid, mandatory in audience.items()
        if uid in users_by_id
    ]


def send_comment_notification(comment: Comment) -> None:
    """Notifikuj účastníky vlákna (autor + předchozí komentátoři) +
    pro event topic navíc creatora/spolutvůrce, když v threadu
    přistane nová odpověď. Každý adresát dostane e-mail + push + bell.

    - Non-mandatory adresáti respektují ``notify_on_discussion_reply``.
    - Mandatory (event creator/collaborators) opt-out bypassují —
      organizátor potřebuje jistotu, že o dění na své akci ví.
    - Commenter je z audience vždy vyfiltrovaný; žádné self-pingy.
    """
    audience = _reply_audience(comment)
    if not audience:
        return

    topic = comment.topic
    author_name = (
        comment.author.get_full_name()
        if comment.author
        else "[smazaný uživatel]"
    )
    # topic_url vede přímo na komentář (`#comment-<id>` anchor).
    # Klíč v šabloně zůstává `topic_url` — starší templaty ho už
    # očekávají, není důvod přejmenovávat, obsah je stále „kam se má
    # kliknout na e-mail".
    comment_url = _comment_url(comment)
    parent_label = _parent_label(topic)

    from notifications.email_sender import send_branded_email
    from notifications.models import Notification
    from notifications.push import send_push_to_user

    subject = f"Nová odpověď: {topic.title}"
    push_body = f"{author_name}: {(comment.body or '')[:140]}"
    bell_title = f'{author_name} odpověděl na „{topic.title}"'
    bell_body = (comment.body or "")[:280]
    bell_payload = {
        "topic_id": topic.pk,
        "comment_id": comment.pk,
        "parent_type": topic.parent_type,
        "parent_id": topic.parent_id,
    }

    for user, is_mandatory in audience:
        if not is_mandatory and not user.notify_on_discussion_reply:
            continue

        # Oslovení patří adresátovi e-mailu, ne autorovi tématu —
        # audience zahrnuje i předchozí komentátory a organizátory.
        # „do tvého tématu" jen pro autora tématu. User report 2026-12.
        context = {
            "topic": topic,
            "comment": comment,
            "topic_url": comment_url,
            "parent_label": parent_label,
            "author_name": author_name,
            "recipient": user,
            "is_topic_author": user.pk == topic.author_id,
        }
        send_branded_email(
            subject=subject,
            template_base="discussions/comment_added",
            context=context,
            recipient_list=[user.email],
            fail_silently=True,  # jedna špatná adresa nesmí položit zbytek
        )
        # Push je best-effort — když VAPID není nakonfigurovaný nebo
        # se to nepodaří, e-mail + bell už jsou stejně na cestě.
        send_push_to_user(
            user,
            title=subject,
            body=push_body,
            url=comment_url,
            tag=f"comment-{comment.pk}",
        )
        Notification.objects.create(
            recipient=user,
            kind=Notification.KIND_DISCUSSION_REPLY,
            title=bell_title,
            body=bell_body,
            link=comment_url,
            payload=bell_payload,
        )


def _audience_for_topic(topic: Topic) -> list[User]:
    """Who should get an announce email for this topic.

    Workspace topics → all WorkspaceMembers (including the owner).
    Event topics → all users with a non-cancelled RSVP + the workspace owner.
    The author is excluded so they don't get their own announcement.

    **Opt-out asymetrie:**
    - Workspace scope respektuje `notify_on_discussion_announce`
      preference — nová témata v komunitě jsou nice-to-have.
    - Event scope opt-out **obchází** — nové téma na nástěnce akce
      je považováno za nutný organizační kanál (pokyny k platbě,
      změny místa, apod.) a organizátor potřebuje jistotu, že se
      všichni registrovaní dozvědí. User request 2026-08-13:
      „tato notifikace bude povinná a bude chodit všem registrovaným".
    """
    recipients: set[int] = set()
    is_event = topic.parent_type == Topic.PARENT_EVENT

    if not is_event:
        recipients.update(
            WorkspaceMember.objects.filter(
                workspace_id=topic.parent_id, status=WorkspaceMember.STATUS_ACTIVE
            )
            .values_list("user_id", flat=True)
        )
    else:
        event = (
            Event.objects.select_related("workspace")
            .filter(pk=topic.parent_id)
            .first()
        )
        if event is None:
            return []
        recipients.update(
            RSVP.objects.filter(event=event)
            .exclude(status=RSVP.STATUS_CANCELLED)
            .values_list("user_id", flat=True)
        )
        recipients.update(
            WorkspaceMember.objects.filter(
                workspace=event.workspace, status=WorkspaceMember.STATUS_ACTIVE
            )
            .values_list("user_id", flat=True)
        )

    if topic.author_id:
        recipients.discard(topic.author_id)

    user_qs = User.objects.filter(id__in=recipients)
    if not is_event:
        user_qs = user_qs.filter(notify_on_discussion_announce=True)
    return list(user_qs)


def send_topic_announce(topic: Topic) -> None:
    """Broadcast a new topic to its audience. Sends individual emails so
    recipients don't see each other's addresses (no CC/BCC plumbing yet)."""
    audience = _audience_for_topic(topic)
    if not audience:
        return

    parent_label = _parent_label(topic)
    topic_url = _topic_url(topic)
    is_mandatory = topic.parent_type == Topic.PARENT_EVENT

    from notifications.push import send_push_to_user

    author_name = (
        topic.author.get_full_name() if topic.author else "[smazaný uživatel]"
    )
    for user in audience:
        context = {
            "topic": topic,
            "topic_url": topic_url,
            "parent_label": parent_label,
            "recipient": user,
            "author_name": author_name,
            "is_mandatory": is_mandatory,
        }
        from notifications.email_sender import send_branded_email

        send_branded_email(
            subject=f"Nové téma v {parent_label}: {topic.title}",
            template_base="discussions/topic_announced",
            context=context,
            recipient_list=[user.email],
            fail_silently=True,  # one bad address shouldn't drop the rest
        )
        # Mirror to push — same opt-out gate (notify_on_discussion_announce)
        # is already applied upstream via _audience_for_topic.
        send_push_to_user(
            user,
            title=f"Nové téma v {parent_label}",
            body=f"{author_name}: {topic.title}",
            url=topic_url,
            tag=f"topic-{topic.pk}",
        )

        # In-app bell feed entry — fires per recipient so each user's
        # bell lights up independently.
        from notifications.models import Notification

        Notification.objects.create(
            recipient=user,
            kind=Notification.KIND_DISCUSSION_ANNOUNCE,
            title=f"Nové téma v {parent_label}: {topic.title}",
            body=(topic.body or "")[:280],
            link=topic_url,
            payload={
                "topic_id": topic.pk,
                "parent_type": topic.parent_type,
                "parent_id": topic.parent_id,
            },
        )
