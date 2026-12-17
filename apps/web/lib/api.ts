import type { EventBlock, OrganizerLookupEntry } from "./event-blocks";

const API_URL =
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/** Build an absolute URL for an asset served by the API (e.g. /media/xxx). */
export function assetUrl(path: string | null | undefined): string | undefined {
  if (!path) return undefined;
  if (path.startsWith("http://") || path.startsWith("https://")) return path;
  return `${API_URL}${path}`;
}

/** Czech-locale date range pro karty + OG description.
 *  Inputy jsou ISO datumy z eventu (starts_at, ends_at).
 *  Stejný den / měsíc kondenzujeme („4.–5. července 2026"). */
export function formatEventDateRange(starts: string, ends: string): string {
  const s = new Date(starts);
  const e = new Date(ends);
  const fmt: Intl.DateTimeFormatOptions = {
    day: "numeric",
    month: "long",
    year: "numeric",
  };
  const sameMonth =
    s.getFullYear() === e.getFullYear() && s.getMonth() === e.getMonth();
  if (sameMonth) {
    const monthYear = s.toLocaleDateString("cs-CZ", {
      month: "long",
      year: "numeric",
    });
    if (s.getDate() === e.getDate()) {
      return s.toLocaleDateString("cs-CZ", fmt);
    }
    return `${s.getDate()}.–${e.getDate()}. ${monthYear}`;
  }
  return `${s.toLocaleDateString("cs-CZ", fmt)} – ${e.toLocaleDateString(
    "cs-CZ",
    fmt,
  )}`;
}

/**
 * Czech pluralized „X volných míst" formatting.
 *
 * - 1 → „1 volné místo"
 * - 2–4 → „N volná místa"
 * - 5+ (a 0) → „N volných míst"
 *
 * Používá se v hero badge veřejného eventu + status card v „Moje účast".
 * Aby tester viděl, jak se počet volných míst reálně odpočítává, ne
 * jen extrémní stav VYPRODÁNO / POSLEDNÍ.
 */
export function formatSpotsRemaining(remaining: number): string {
  if (remaining === 1) return "1 volné místo";
  if (remaining >= 2 && remaining <= 4) return `${remaining} volná místa`;
  return `${remaining} volných míst`;
}

/** Format an event price for display, or null if the event is free. */
export function formatEventPrice(
  amount: string | null | undefined,
  currency: string | undefined,
): string | null {
  if (!amount) return null;
  const n = Number(amount);
  if (!Number.isFinite(n)) return null;
  // Strip trailing .00 for whole-currency values; keep cents otherwise.
  const isWhole = Math.round(n * 100) === Math.round(n) * 100;
  const body = new Intl.NumberFormat("cs-CZ", {
    minimumFractionDigits: isWhole ? 0 : 2,
    maximumFractionDigits: 2,
  }).format(n);
  return `${body} ${currency || "CZK"}`;
}

export interface User {
  id: number;
  email: string;
  first_name: string;
  last_name: string;
  display_name: string;
  full_name: string;
  phone: string;
  dob: string | null;
  avatar_blob_id: string;
  /** URL aktuálního ImageField avatara — prázdný string když user
   *  fotku nenahrál. Read-only z UserSerializer; upload jede přes
   *  multipart POST na /api/auth/me/avatar/. */
  avatar_url: string;
  /** Focal point + zoom uložené z PhotoEditor komponenty. Frontend
   *  Avatar komponenta rendruje přes object-position + transform:scale.
   *  Defaults 50/50/100 = centrovaná fotka bez zoomu (chová se jako
   *  před přidáním tohoto pole). */
  avatar_focal_x: number;
  avatar_focal_y: number;
  avatar_zoom: number;
  /** Toggles viditelnosti polí na public profile `/u/<id>`. Vlastní
   *  profil vidí user pořád kompletně, organizátor svých participantů
   *  taky (bypass v UserPublicProfileSerializer). */
  profile_show_email: boolean;
  profile_show_phone: boolean;
  profile_show_address: boolean;
  profile_show_avatar: boolean;
  /** Public URL identifier — `/u/<profile_slug>`. Auto-fill při
   *  save() z jména; read-only pro frontend. */
  profile_slug: string;
  address: string;
  // Structured address (Slice 4 — for invoices)
  address_street: string;
  address_city: string;
  address_zip: string;
  address_country: string;
  has_billing_address: boolean;
  billing_name: string;
  billing_ico: string;
  billing_dic: string;
  billing_street: string;
  billing_city: string;
  billing_zip: string;
  billing_country: string;
  // Activity & performance
  fitness_level: "" | "beginner" | "intermediate" | "advanced";
  fitness_note: string;
  pace_10k: string;
  weekly_km: number | null;
  longest_run: string;
  sport_tags: string[];
  bio: string;
  // Diet
  diet: "" | "omnivore" | "vegetarian" | "vegan" | "other";
  diet_note: string;
  // Apparel
  tshirt_size: string;
  // Emergency
  emergency_contact_name: string;
  emergency_contact_phone: string;
  emergency_contact_relationship: string;
  // Notification preferences
  notify_on_discussion_reply: boolean;
  notify_on_discussion_announce: boolean;
  notify_on_discussion_mention: boolean;
  notify_on_event_update: boolean;
  notify_on_rsvp_status: boolean;
  // Gear affiliate partners
  affiliate_partners: { domain: string; params: Record<string, string> }[];
  // System
  email_verified: boolean;
  date_joined: string;
  /** Server-computed: whether the user has filled the V1 minimum
   *  (name + phone + address). Drives the "!" badge on the avatar
   *  and the warning row inside the user menu. */
  profile_completion: {
    is_complete: boolean;
    missing: { key: string; label: string }[];
  };
}

export interface APITokenInfo {
  id: number;
  label: string;
  prefix: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  is_active: boolean;
}

export interface APITokenCreated extends APITokenInfo {
  /** Plaintext token. Returned exactly once on creation; subsequent
   *  GETs never include this field. */
  key: string;
}

export interface BillingProfile {
  id: number;
  label: string;
  legal_name: string;
  ico: string;
  dic: string;
  address_street: string;
  address_city: string;
  address_zip: string;
  address_country: string;
  iban: string;
  bank_name: string;
  is_default: boolean;
  created_at: string;
  updated_at: string;
}

export interface BillingProfileWritePayload {
  label: string;
  legal_name: string;
  ico?: string;
  dic?: string;
  address_street?: string;
  address_city?: string;
  address_zip?: string;
  address_country?: string;
  iban?: string;
  bank_name?: string;
  is_default?: boolean;
}

export type QuestionnaireSection =
  | "tshirt_size"
  | "diet"
  | "fitness"
  | "health_notes"
  | "emergency_contact"
  | "photo_consent";

export const QUESTIONNAIRE_SECTION_ORDER: QuestionnaireSection[] = [
  "fitness",
  "diet",
  "health_notes",
  "emergency_contact",
  "photo_consent",
  "tshirt_size",
];

export const QUESTIONNAIRE_SECTION_LABELS: Record<QuestionnaireSection, string> = {
  tshirt_size: "Velikost trika",
  diet: "Strava a alergie",
  fitness: "Kondice a výkonnost",
  health_notes: "Zdravotní poznámky",
  emergency_contact: "Emergency kontakt",
  photo_consent: "Souhlas s fotkami",
};

export const QUESTIONNAIRE_SECTION_HINTS: Record<QuestionnaireSection, string> = {
  tshirt_size: "Pro akce, kde rozdáváš tričko.",
  diet: "Strava a alergie z profilu + per-event poznámka.",
  fitness: "Fitness level, 10K time, týdenní km, nejdelší běh — pro řízení tempa.",
  health_notes: "Citlivé info — uchováno 90 dní po akci.",
  emergency_contact: "Důležité pro outdoor akce.",
  photo_consent: "GDPR best practice.",
};

export interface Workspace {
  slug: string;
  name: string;
  bio: string;
  location: string;
  social_links: Record<string, string>;
  /** Backend signál, že komunita má vyplněný `social_links.email` a
   *  na public stránce má proto smysl ukázat „Napsat komunitě" CTA.
   *  Adresu samotnou backend v public response nevrací (anti-spam). */
  has_contact_form?: boolean;
  accent_color: string;
  logo_url: string | null;
  /** Autoset backendem podle Pillow alpha detekce při uploadu. Když je
   *  true, hero rendruje logo bez bílého kruh/rám containeru (transparent
   *  logo splyne s hero pozadím). Když false (default) použije se
   *  původní bílý rounded-2xl container jako mask pro plné loga. */
  logo_transparent?: boolean;
  cover_url: string | null;
  /** Notion-style focal point + zoom pro cover. Public stránka `/<slug>`
   *  renderuje cover přes <img> s object-position + transform:scale,
   *  aby seděl výřez, co user nastavil v editoru. Reset po každém
   *  uploadu (backend, `_handle_workspace_image`). */
  cover_focal_x: number;
  cover_focal_y: number;
  cover_zoom: number;
  visibility: "public" | "unlisted" | "private";
  default_tz: string;
  payment_iban: string;
  payment_bank_name: string;
  payment_due_days: number;
  created_at: string;
  /** Present on /workspaces/mine/ + /workspaces/{slug}/detail/ for auth'd members. */
  my_role?: "owner" | "admin" | "member" | null;
  /** Present on /workspaces/{slug}/detail/. */
  member_count?: number;
  /** Per-komunita policy: kdo smí sdílet eventy do téhle komunity.
   *  `admin_only` = jen owner/admin · `members` = i běžní členové. */
  event_sharing_policy?: "admin_only" | "members";
  /** Computed (na `/mine/`): true iff user smí do téhle komunity sdílet
   *  eventy. Owner/admin = vždy, member jen pokud `policy=members`. */
  can_share_events?: boolean;
  /** Viewerův vztah k workspace — `null` pro anon i pro cizí auth
   *  usery. Public join CTA na landing to používá k rozhodnutí, zda
   *  ukázat formulář / „čekáš na schválení" / „jsi člen". */
  my_membership?: {
    status: "active" | "pending" | "removed";
    role: "owner" | "admin" | "member";
  } | null;
  /** „Kdo vede komunitu" — první owner-role active member. Public
   *  landing má sekci s Avatar + jménem + linkem na /u/<slug> (kde
   *  jsou i kontakty podle jeho profile toggles). Bez emailu/telefonu
   *  přímo tady — public profile page má vlastní gate. */
  owner?: {
    id: number;
    profile_slug: string;
    first_name: string;
    last_name: string;
    display_name: string;
    full_name: string;
    bio: string;
    avatar_url: string | null;
    avatar_focal_x: number;
    avatar_focal_y: number;
    avatar_zoom: number;
  } | null;
}

export type WorkspaceJoinStatus =
  | "pending"
  | "already_pending"
  | "already_member";

export interface WorkspaceMemberRecord {
  id: number;
  user_id: number | null;
  email: string | null;
  first_name: string;
  last_name: string;
  role: "owner" | "admin" | "member";
  status: "active" | "pending" | "removed";
  joined_at: string;
  decided_at: string | null;
}

export interface WorkspaceJoinResult {
  status: WorkspaceJoinStatus;
  membership: WorkspaceMemberRecord;
}

export interface EventSummary {
  /** Krátký share hash — canonical URL je `/e/<public_id>`
   *  (2026-09-11). Historické `/{workspace}/e/{slug}` fungují jako
   *  alias s 308 redirectem. */
  public_id: string;
  slug: string;
  title: string;
  starts_at: string;
  ends_at: string;
  tz: string;
  location_text: string;
  cover_url: string | null;
  capacity: number | null;
  status:
    | "draft"
    | "published"
    | "closed"
    | "cancelled"
    | "completed";
  visibility: "public" | "invite_only";
  workspace_slug: string;
  confirmed_count: number;
  waitlist_count: number;
  pending_approval_count: number;
  price_amount: string | null;
  price_currency: string;
  price_note: string;
  deleted_at: string | null;
  /** Status RSVP aktuálně přihlášeného usera. Null když viewer není
   *  autentikovaný nebo na tuhle akci nemá RSVP. Frontend to používá
   *  ke správnému směrování kliknutí na event card (moje účast vs
   *  public landing). */
  my_rsvp_status: MyRSVP["status"] | null;
}

export interface EventImage {
  id: number;
  url: string | null;
  alt_text: string;
  sort_order: number;
}

export interface Event extends EventSummary {
  description: string;
  meeting_point_text: string;
  location_url: string;
  waitlist_enabled: boolean;
  requires_approval: boolean;
  /** Per-event toggle pro povinnost telefonu při registraci. Default
   *  True kvůli emergencies; owner si u casual akcí (komunita, BBQ)
   *  odznačí. */
  require_phone_on_rsvp: boolean;
  /** 2026-09-11: pole pro veřejné API v2 (externí konzumenty jako
   *  olafadventures.cz web). Prázdné = nezveřejněno. */
  difficulty: "" | "light" | "moderate" | "hard" | "extreme";
  /** ISO 8601. Null = registrace otevřená hned po publish. */
  registration_opens_at: string | null;
  /** ISO 8601. Null = otevřená až do začátku akce. */
  registration_closes_at: string | null;
  blocks: EventBlock[];
  /** Inline payload for every `gear` block on this event's landing.
   *  Map of slug → PublicGearList. Private lists are omitted. */
  gear_lists_by_slug?: Record<string, PublicGearList>;
  /** Inline payload for every `organizers` block. Map of user_id (as
   *  string) → slim user with display_name, bio, avatar_url. Missing
   *  users (deleted collaborator) are dropped server-side. */
  organizers_by_user_id?: Record<string, OrganizerLookupEntry>;
  /** Slim payload for the event's recommended gear checklist — set
   *  via Event.recommended_gear_list. Strips URLs/weights/notes; just
   *  what a packing checklist needs. */
  recommended_gear_list: RecommendedGearList | null;
  enabled_questionnaire_sections: QuestionnaireSection[];
  community_slugs: string[];
  shared_workspace_slugs: string[];
  images: EventImage[];
  workspace_name: string;
  workspace_logo_url: string | null;
  workspace_accent_color: string;
  is_open_for_rsvp: boolean;
  is_at_capacity: boolean;
  remaining_capacity: number | null;
  cancellation_reason: string;
  price_amount: string | null;
  price_currency: string;
  price_note: string;
  payment_in_cash: boolean;
  billing_profile: number | null;
  required_documents: RequiredDocumentSpec[];
  /** Owner-internal risk checklist (weather / route / equipment / etc).
   *  Backend returns [] to non-managers; full list to owners. */
  risk_checklist: RiskChecklistItem[];
  my_rsvp?: MyRSVP | null;
  i_am_owner?: boolean;
  /** Source pointer for ingest pipelines. `notion:<page_id>` when the
   *  event was ingested from a Notion page (and can be re-synced via
   *  the "Aktualizovat z Notion" button). Empty for hand-created
   *  events. */
  external_ref: string;
  /** Zveřejněné reference (zpětné vazby s `is_public=True`). Landing
   *  page proběhlé akce ukazuje tuto sekci; ostatní akce mají prázdné
   *  pole. Backend limituje na 20 nejnovějších — víc není třeba. */
  public_references: PublicReference[];
  public_references_summary: { count: number; average_rating: number | null } | null;
}

export interface PublicReference {
  id: number;
  rating: number;
  went_well: string;
  /** Zkráceně jméno: "Jana H." bez consentu, plné jméno s consentem,
   *  "Anonymní účastník" bez jména. Backend computed přes
   *  `EventFeedback.public_display_name()`. */
  display_name: string;
  created_at: string;
}

/** Owner surface — plný feedback payload včetně `is_public` toggle
 *  a odkazu na akci. Používá to `/tvurce/akce/<ws>/<slug>/zpetne-vazby/`
 *  + `/tvurce/reference/`. */
export interface EventFeedback {
  id: number;
  email: string;
  name: string;
  rating: number;
  went_well: string;
  could_improve: string;
  is_public: boolean;
  consented_to_publish: boolean;
  public_display_name: string;
  created_at: string;
  updated_at: string;
  event_title: string;
  event_slug: string;
  event_public_id: string;
  workspace_slug: string;
}

export interface RiskChecklistItem {
  key: string;
  label: string;
  category: string;
  status: "open" | "done" | "na";
  notes: string;
}

export interface EventDraftPreview {
  is_draft_preview: true;
  title: string;
  workspace_name: string;
  workspace_slug: string;
  workspace_logo_url: string | null;
}

/** Output of the Notion+Claude ingest pipeline. Slim subset of Event
 *  fields — unknown values come back null. Frontend maps this into an
 *  EventForm `initial` after fixing up null → "" / undefined as
 *  EventForm expects. */
export interface EventDraftFromSource {
  title: string | null;
  description: string | null;
  starts_at: string | null;
  ends_at: string | null;
  location_text: string | null;
  meeting_point_text: string | null;
  location_url: string | null;
  capacity: number | null;
  price_amount: string | null;
  price_currency: string | null;
  price_note: string | null;
  notes: string[] | null;
  source_url: string;
  /** 32-hex Notion page id extracted from the URL. Stamp on the
   *  resulting Event as `external_ref = "notion:<page_id>"` so a
   *  second ingest of the same page hits the upsert path. */
  notion_page_id: string;
  /** Claude-extracted landing-page blocks. Empty list when the
   *  source page didn't have rich structured content. Sanitized
   *  server-side — unknown block types get dropped, but the rest
   *  may still fail strict blocks.py validation at save time. */
  blocks: EventBlock[];
  /** When set, this Notion page already produced an event in one of
   *  the caller's workspaces — frontend offers an "update existing"
   *  toggle alongside the default "create new". */
  existing_event: {
    id: number;
    slug: string;
    title: string;
    status: string;
    workspace_slug: string;
  } | null;
  /** Optional ingest diagnostics — how much we managed to extract from
   *  the Notion page before handing it to Claude. Lets the operator see
   *  whether an empty `blocks` came from a thin source page vs Claude
   *  being conservative. */
  _diagnostics?: {
    blocks_seen: number;
    blocks_with_text: number;
    body_chars: number;
    properties_chars: number;
    blocks_returned: number;
    block_type_counts: Record<string, number>;
    /** First ~1500 chars of the exact text we handed to Claude
     *  (properties + body). Diagnostic only — never persisted. */
    combined_preview?: string;
  };
}

export interface RequiredDocumentSpec {
  key: string;
  label: string;
  required: boolean;
}

export interface RSVPDocument {
  id: number;
  key: string;
  url: string | null;
  original_name: string;
  uploaded_at: string;
  verified_at: string | null;
}

export interface RSVPDocumentsBundle {
  required: RequiredDocumentSpec[];
  uploaded: RSVPDocument[];
}

export interface ChecklistAutoItem {
  key: string;
  title: string;
  description: string;
  done: boolean;
  category: string;
  action_href: string;
}

export type ChecklistRemindAudience = "creator" | "participants" | "assignee";

export interface ChecklistManualItem {
  id: number;
  title: string;
  description: string;
  category: string;
  done: boolean;
  done_at: string | null;
  sort_order: number;
  assignee: number | null;
  assignee_name: string;
  assignee_email: string;
  due_at: string | null;
  remind_at: string | null;
  remind_audience: ChecklistRemindAudience;
  remind_sent_at: string | null;
  created_at: string;
  updated_at: string;
}

/** Rozšířená verze pro dashboard „Mé úkoly" — nese i navigační
 *  info o akci, aby dashboard mohl vykreslit řádek s odkazem. */
export interface ChecklistItemRow extends ChecklistManualItem {
  event_title: string;
  event_slug: string;
  workspace_slug: string;
}

export interface CostItemRow {
  id: number;
  name: string;
  kind: "fixed" | "per_person";
  planned_amount: string | null;
  actual_amount: string | null;
  sort_order: number;
  notes: string;
  created_at: string;
  updated_at: string;
}

export interface CostingMeta {
  enabled: boolean;
  expected_paying_count: number | null;
  margin_pct: string | null;
  notes: string;
  updated_at: string;
}

export interface CostingSummary {
  currency: string;
  expected_paying_count: number;
  confirmed_count: number;
  paid_count: number;
  plan_total: string | null;
  actual_total: string | null;
  break_even_per_person_plan: string | null;
  break_even_per_person_actual: string | null;
  current_price: string | null;
  suggested_price: string | null;
  expected_revenue: string | null;
  actual_revenue: string;
  profit_plan: string | null;
  profit_actual: string | null;
}

export interface CostingResponse {
  meta: CostingMeta;
  items: CostItemRow[];
  summary: CostingSummary;
}

export interface ChecklistPreset {
  key: string;
  title: string;
  description: string;
  category: string;
}

export interface EventChecklist {
  auto: ChecklistAutoItem[];
  manual: ChecklistManualItem[];
  presets: ChecklistPreset[];
}

/** Avatar snapshot inline v Topic/Comment/... payloadech, aby frontend
 *  Avatar komponenta mohla renderovat bez zvláštního user fetch.
 *  `url: ""` = user avatar nemá → fallback na iniciály.
 *  `slug` (2026-09-11) = `User.profile_slug` — Avatar link vede na
 *  `/u/<slug>` místo numerického `/u/<id>`. Prázdný string = user
 *  nemá slug (neměl by nastat po data migraci, ale be safe). */
export interface AuthorAvatar {
  url: string;
  focal_x: number;
  focal_y: number;
  zoom: number;
  slug: string;
}

export interface DiscussionTopic {
  id: number;
  parent_type: "workspace" | "event";
  parent_id: number;
  title: string;
  body: string;
  pinned: boolean;
  locked: boolean;
  author_id: number | null;
  author_name: string;
  author_avatar: AuthorAvatar;
  comment_count: number;
  like_count: number;
  i_liked: boolean;
  /** Preview 2 posledních top-level komentářů pro feed layout —
   *  frontend expand button dohledává zbytek přes topic detail
   *  endpoint. Chronologicky (starší -> novější). */
  recent_comments: DiscussionComment[];
  last_activity_at: string;
  created_at: string;
  updated_at: string;
}

export interface TopicLikeResponse {
  topic_id: number;
  like_count: number;
  i_liked: boolean;
}

export interface DiscussionComment {
  id: number;
  topic: number;
  /** Single-level threading: null for top-level, otherwise the id of
   *  the parent comment this one replies to. */
  parent: number | null;
  body: string;
  /** URL to the attached file (image or arbitrary file). null when no
   *  attachment is present. Use attachment_name for the human-friendly
   *  filename label on non-image downloads. */
  attachment_url: string | null;
  attachment_name: string;
  author_id: number | null;
  author_name: string;
  author_email: string;
  author_avatar: AuthorAvatar;
  like_count: number;
  i_liked: boolean;
  /** Počet přímých replies (backend normalizuje na jeden level).
   *  Pro top-level komentář = počet odpovědí; pro reply vždy 0.
   *  Preview feed použije, aby ukázal „↳ N odpovědí" tam, kde se
   *  reply skrývá pod „Zobrazit další komentáře" (2026-09-11). */
  reply_count: number;
  created_at: string;
  updated_at: string;
}

export interface CommentLikeResponse {
  comment_id: number;
  like_count: number;
  i_liked: boolean;
}

export interface DiscussionTopicDetail extends DiscussionTopic {
  comments: DiscussionComment[];
}

export interface TopicWritePayload {
  title: string;
  body?: string;
  pinned?: boolean;
}

export type TodoItem =
  | {
      kind: "payment";
      rsvp_id: number;
      workspace_slug: string;
      workspace_name: string;
      event_slug: string;
      event_title: string;
      event_starts_at: string;
      amount: string;
      currency: string;
      variable_symbol: string;
      iban: string;
    }
  | {
      kind: "document";
      rsvp_id: number;
      workspace_slug: string;
      workspace_name: string;
      event_slug: string;
      event_title: string;
      event_starts_at: string;
      doc_key: string;
      doc_label: string;
    };

export interface InvoiceItem {
  label: string;
  qty: number;
  unit_price: string;
  subtotal: string;
}

export interface Invoice {
  id: number;
  number: string;
  status: "draft" | "issued" | "paid" | "void";
  supplier_name: string;
  supplier_address: string;
  supplier_ico: string;
  supplier_dic: string;
  supplier_iban: string;
  customer_name: string;
  customer_address: string;
  customer_ico: string;
  customer_dic: string;
  customer_email: string;
  items: InvoiceItem[];
  subtotal: string;
  vat_rate: string;
  vat_amount: string;
  total: string;
  currency: string;
  variable_symbol: string;
  issued_at: string;
  due_at: string | null;
  notes: string;
  has_qr: boolean;
  user_email: string;
  user_full_name: string;
  event_title: string;
  created_at: string;
  updated_at: string;
}

export interface RSVPAnswers {
  // Tshirt section
  tshirt_size?: "XS" | "S" | "M" | "L" | "XL" | "XXL";
  // Diet section
  diet?: "omnivore" | "vegetarian" | "vegan" | "other";
  diet_note?: string;
  // Fitness section (expanded)
  fitness_level?: "beginner" | "intermediate" | "advanced";
  fitness_note?: string;
  pace_10k?: string;
  weekly_km?: number | null;
  longest_run?: string;
  // Health section
  health_notes?: string;
  // Emergency
  emergency_contact_name?: string;
  emergency_contact_phone?: string;
  // Photo
  photo_consent?: boolean;
}

export interface RSVPAccount {
  email: string;
  first_name: string;
  last_name: string;
  phone?: string;
}

export interface MyRSVP {
  id: number;
  status:
    | "yes"
    | "maybe"
    | "no"
    | "waitlist"
    | "pending_approval"
    | "cancelled";
  questionnaire_answers: RSVPAnswers | Record<string, never>;
  waitlist_position: number | null;
  // Payment (Slice 5). Null/empty fields for free events.
  payment_status: "pending" | "paid" | "refunded" | "waived";
  payment_due_amount: string | null;
  payment_currency: string;
  variable_symbol: string;
  paid_at: string | null;
  /** Packing-checklist state: keys = stringified RecommendedGearListEntry
   *  ids, values = ISO timestamp the box was ticked. Unchecked items are
   *  simply absent from the dict. */
  gear_checklist: Record<string, string>;
  created_at: string;
}

export interface RSVPPaymentInstructions {
  /** `cash_on_site` = platba probíhá offline na místě (owner nastavil
   *  „platba v hotovosti"). Panel místo IBAN/QR ukáže friendly
   *  message. `bank_transfer` = klasický QR Platba + IBAN flow. */
  payment_type: "bank_transfer" | "cash_on_site";
  status: "pending" | "paid" | "refunded" | "waived";
  amount: string;
  currency: string;
  variable_symbol: string;
  iban: string;
  bank_name: string;
  due_days: number;
  qr_png_url: string | null;
  message: string;
  paid_at: string | null;
}

export interface RSVPRecord extends MyRSVP {
  user_id: number;
  user_profile_slug: string;
  user_email: string;
  user_full_name: string;
  user_phone: string;
  /** Avatar autora inline v RSVP payloadu — pro klikatelný avatar
   *  v rosteru vedoucí na `/u/<user_id>`. Prázdný `url` = fallback
   *  na iniciály. */
  user_avatar: AuthorAvatar;
  attended: boolean | null;
  uploaded_doc_keys: string[];
  verified_doc_keys: string[];
  invoice_id: number | null;
  /** Marks this RSVP as an organizer — exempt from capacity / payment /
   *  required-document expectations. Independent of EventCollaborator
   *  (edit rights). */
  is_organizer: boolean;
  /** Soft duplicate detection — populated when this RSVP shares a
   *  normalized phone or name with another non-cancelled RSVP on the
   *  same event. Used to render the "⚠ Možný duplikát" badge. */
  duplicate_hints: ("same_phone" | "same_name")[];
  /** Pro cancelled rows — kdo zrušil. `""` = aktivní RSVP nebo legacy
   *  bez záznamu. Owner v rosteru tím vidí kontext na cancelled buňce
   *  ("Sám zrušil" / "Mailem" / "Zrušil pořadatel"). */
  cancellation_reason: "" | "self" | "by_token" | "owner";
  cancelled_at: string | null;
  /** Backend signal pro skrytí popelnice u řádků, kde remove nemá
   *  smysl: viewer sám sebe (k tomu cancel_my_rsvp), super-admin
   *  workspacu (chráněn), už cancelled. Backend kontroluje při POST
   *  znovu — tohle je jen UI hint. */
  can_be_removed: boolean;
  /** Backend signal pro skrytí "Označit/Odebrat organizátora" toggle —
   *  zakladatel workspace musí zůstat organizátorem akce, nelze ho
   *  demote-nout na běžného účastníka. */
  can_toggle_organizer: boolean;
  /** Smlouva — populována pokud event má `EventContract` config.
   *  `status="not_sent"` = ještě nebyla vytvořena RSVPContract
   *  pro tento RSVP; jinak status z RSVPContract (pending/sent/
   *  signed/rejected/expired). */
  contract: {
    configured: true;
    template_name: string;
    rsvp_contract_id: number | null;
    status: "not_sent" | "pending" | "sent" | "signed" | "rejected" | "expired";
    signing_url: string;
    signed_at: string | null;
    sent_at: string | null;
  } | null;
  updated_at: string;
}

export interface PersonSummary {
  user_id: number;
  profile_slug: string;
  full_name: string;
  email: string;
  phone: string;
  event_count: number;
  last_rsvp_at: string | null;
  /** Avatar payload inline pro klikatelný avatar v Lidé CRM. Prázdný
   *  `url` = fallback na iniciály. */
  avatar: AuthorAvatar;
}

export interface PersonEventEntry {
  workspace_slug: string;
  event_slug: string;
  event_title: string;
  event_starts_at: string;
  rsvp_status: string;
  rsvp_created_at: string;
}

export interface PersonDetail {
  user_id: number;
  profile_slug: string;
  first_name: string;
  last_name: string;
  full_name: string;
  email: string;
  phone: string;
  address: {
    street: string;
    city: string;
    zip: string;
    country: string;
    legacy: string;
  };
  emergency_contact: {
    name: string;
    phone: string;
    relationship: string;
  };
  events: PersonEventEntry[];
  /** V2 — per-workspace membership tied to the caller's owned
   *  workspaces. UI in Lidé dialog shows a row per workspace with
   *  remove + role badges. */
  memberships?: PersonMembershipEntry[];
}

export interface PersonMembershipEntry {
  workspace_slug: string;
  workspace_name: string;
  role: WorkspaceRole;
  status: "active" | "removed";
  joined_at: string | null;
}

/** Slim payload pro "Skrytí lidé (N)" sekci. Plný profil přes
 *  events.person(userId). */
export interface HiddenPersonSummary {
  user_id: number;
  full_name: string;
  email: string;
  hidden_at: string | null;
}

export interface ContractTemplate {
  id: number;
  workspace_slug: string;
  name: string;
  description: string;
  body_html: string;
  notion_url: string;
  last_synced_at: string | null;
  created_by_name: string;
  created_at: string;
  updated_at: string;
}

export interface EventContractConfig {
  id: number;
  template: number;
  template_name: string;
  auto_send_after_rsvp: boolean;
  require_before_payment: boolean;
  created_at: string;
  updated_at: string;
  configured?: boolean;
}

export interface RSVPContract {
  id: number;
  rsvp: number;
  user_full_name: string;
  user_email: string;
  status: "pending" | "sent" | "signed" | "rejected" | "expired";
  generated_pdf_url: string;
  signed_pdf_url: string;
  signing_url: string;
  signy_document_id: string;
  sent_at: string | null;
  signed_at: string | null;
  rejected_at: string | null;
  expired_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface EventDocument {
  id: number;
  rsvp_id: number;
  user_id: number;
  user_full_name: string;
  user_email: string;
  key: string;
  label: string;
  original_name: string;
  url: string;
  uploaded_at: string;
  verified_at: string | null;
  verified_by_name: string;
  rejected_at: string | null;
  rejected_by_name: string;
  reject_reason: string;
  status: "pending" | "verified" | "rejected";
}

export interface EventCollaborator {
  id: number;
  user_id: number;
  email: string;
  full_name: string;
  created_at: string;
}

/** Kompaktní karta uživatele pro global picker (`auth.searchUsers`).
 *  Vrací se ze `/api/auth/users/search/`. */
export interface UserSearchResult {
  id: number;
  profile_slug: string;
  email: string;
  first_name: string;
  last_name: string;
  full_name: string;
  display_name: string;
  /** Null když user má `profile_show_avatar=False` a se searchujícím
   *  nesdílíme workspace (respekt privacy toggle). */
  avatar: AuthorAvatar | null;
  /** Workspaces, kde jsme oba aktivní členové — badge pro rychlé
   *  poznání „jo, tohohle znám ze své komunity". */
  shared_workspaces: {
    slug: string;
    name: string;
    role: "owner" | "admin" | "member";
  }[];
}

export interface UserPublicProfile {
  id: number;
  profile_slug: string;
  first_name: string;
  last_name: string;
  display_name: string;
  full_name: string;
  bio: string;
  /** Prázdný string = user schoval avatar toggle, nebo nemá fotku
   *  vůbec — UI má fallback iniciály. */
  avatar_url: string;
  avatar_focal_x: number;
  avatar_focal_y: number;
  avatar_zoom: number;
  /** Prázdné = user pole schoval. UI ukazuje jen neprázdná. */
  email: string;
  phone: string;
  address_street: string;
  address_city: string;
  address_zip: string;
  address_country: string;
  /** True = viewer je organizátor akce s targetem přihlášeným. Backend
   *  vyplnil vše bez ohledu na target toggles. UI ukazuje badge. */
  organizer_bypass: boolean;
}

export interface OrganizerPoolEntry {
  user_id: number;
  profile_slug: string;
  display_name: string;
  full_name: string;
  email: string;
  bio: string;
  avatar_url: string;
  avatar_focal_x: number;
  avatar_focal_y: number;
  avatar_zoom: number;
  role: "owner" | "admin" | "collaborator";
}

export interface ParticipantProfile {
  rsvp_id: number;
  user_id: number;
  profile_slug: string;
  first_name: string;
  last_name: string;
  full_name: string;
  email: string;
  phone: string;
  address: {
    street: string;
    city: string;
    zip: string;
    country: string;
    legacy: string;
  };
  emergency_contact: {
    name: string;
    phone: string;
    relationship: string;
  };
  /** RSVP-scoped data — status akce + platba + odpovědi z dotazníku,
   *  které organizátorovi umožňují vidět „celou přihlášku" bez
   *  přepínání do jiné části aplikace. */
  rsvp: {
    status: MyRSVP["status"];
    is_organizer: boolean;
    waitlist_position: number | null;
    payment_status: MyRSVP["payment_status"];
    payment_due_amount: string | null;
    payment_currency: string;
    created_at: string;
    questionnaire_answers: RSVPAnswers | Record<string, never>;
    /** Které sekce dotazníku byly u akce zapnuté v době vyplnění.
     *  Dialog dle toho ví, co má vůbec zobrazit (skryjeme sekce,
     *  na které se neptali). */
    enabled_questionnaire_sections: string[];
  };
}

function findFirstError(value: unknown, path: string): string | null {
  // Skip `detail` na top-level — to už je v `err.message`.
  if (value === null || value === undefined) return null;
  if (typeof value === "string" && value) {
    return path ? `${path}: ${value}` : value;
  }
  if (Array.isArray(value)) {
    for (const item of value) {
      const r = findFirstError(item, path);
      if (r) return r;
    }
    return null;
  }
  if (typeof value === "object") {
    for (const key of Object.keys(value as Record<string, unknown>)) {
      if (!path && key === "detail") continue;
      const sub = (value as Record<string, unknown>)[key];
      const nextPath = path ? `${path}.${key}` : key;
      const r = findFirstError(sub, nextPath);
      if (r) return r;
    }
  }
  return null;
}

export class ApiError extends Error {
  status: number;
  data: Record<string, unknown>;

  constructor(status: number, data: Record<string, unknown>) {
    super(
      typeof data?.detail === "string"
        ? data.detail
        : `Request failed with status ${status}`,
    );
    this.status = status;
    this.data = data;
  }

  /** Convenience for showing the first per-field error in a form.
   *
   * Handles DRF's serializer error shapes:
   *   - top-level array of messages: `{field: ["msg"]}`
   *   - top-level string: `{field: "msg"}` (our ad-hoc responses)
   *   - nested serializer errors: `{answers: {emergency_contact_phone:
   *     ["This field may not be blank."]}}` — předtím vracelo null
   *     a user viděl jen "Request failed with status 400".
   *
   * Skips the generic `detail` key — that's already exposed as
   * `err.message`. */
  firstFieldError(): string | null {
    return findFirstError(this.data, "");
  }
}

function getCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(
    new RegExp("(?:^|; )" + name + "=([^;]+)"),
  );
  return match ? decodeURIComponent(match[1]) : null;
}

async function ensureCsrfToken(): Promise<void> {
  if (getCookie("csrftoken")) return;
  await fetch(`${API_URL}/api/auth/csrf/`, {
    credentials: "include",
  });
}

export async function apiFetch<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const isWrite = method !== "GET" && method !== "HEAD";
  if (isWrite) {
    await ensureCsrfToken();
  }
  const isFormData =
    typeof FormData !== "undefined" && init.body instanceof FormData;

  const send = (token: string | null): Promise<Response> => {
    const headers: Record<string, string> = {
      Accept: "application/json",
      ...(init.body && !isFormData
        ? { "Content-Type": "application/json" }
        : {}),
      ...(init.headers as Record<string, string> | undefined),
    };
    if (token) headers["X-CSRFToken"] = token;
    return fetch(`${API_URL}${path}`, {
      ...init,
      headers,
      credentials: "include",
      // Bypass the browser's HTTP cache for every API call. The
      // backend also sends `Cache-Control: no-store` on /api/*, but
      // that header only governs FUTURE caching — existing cache
      // entries (e.g. iOS Safari served a /me/ response yesterday
      // before the no-store header was deployed) stay valid for
      // their heuristic TTL. `cache: "no-store"` here is the
      // belt-and-braces fix that ignores those stale entries.
      cache: "no-store",
    });
  };

  let res = await send(getCookie("csrftoken"));

  // Auto-retry once when the server rejects our CSRF token. Django
  // rotates the token at login, so after a fresh session the cached
  // cookie is stale; ensureCsrfToken re-fetches a new one and the
  // request succeeds on retry without surfacing the error to the
  // user.
  if (isWrite && res.status === 403) {
    const cloned = res.clone();
    let body: Record<string, unknown> = {};
    try {
      body = (await cloned.json()) as Record<string, unknown>;
    } catch {
      /* ignore */
    }
    const detail = typeof body?.detail === "string" ? body.detail : "";
    if (detail.toLowerCase().includes("csrf")) {
      await fetch(`${API_URL}/api/auth/csrf/`, { credentials: "include" });
      res = await send(getCookie("csrftoken"));
    }
  }

  let data: Record<string, unknown> = {};
  try {
    data = (await res.json()) as Record<string, unknown>;
  } catch {
    // empty body is fine
  }

  if (!res.ok) throw new ApiError(res.status, data);
  return data as unknown as T;
}

export interface WorkspaceWritePayload {
  name?: string;
  bio?: string;
  location?: string;
  social_links?: Record<string, string>;
  accent_color?: string;
  visibility?: "public" | "unlisted" | "private";
  default_tz?: string;
  payment_iban?: string;
  payment_bank_name?: string;
  payment_due_days?: number;
  event_sharing_policy?: "admin_only" | "members";
  cover_focal_x?: number;
  cover_focal_y?: number;
  cover_zoom?: number;
}

export interface WorkspaceCreatePayload {
  slug: string;
  name: string;
  bio?: string;
  location?: string;
  visibility?: "public" | "unlisted" | "private";
  default_tz?: string;
}

export type WorkspaceRole = "owner" | "admin" | "member" | null;

export interface WorkspaceMemberSummary {
  id: number;
  profile_slug: string;
  email: string;
  first_name: string;
  last_name: string;
  full_name: string;
  phone: string;
  /** Avatar inline pro klikatelný avatar v members list. */
  avatar: AuthorAvatar;
  total_rsvps: number;
  upcoming_rsvps: number;
  past_rsvps: number;
  last_rsvp_at: string | null;
  role: WorkspaceRole;
  /** V2 — když byla osoba přidána do komunity. Null pro starší rows
   *  (po backfill = created_at). */
  joined_at?: string | null;
  /** CRM annotations — empty when no profile row exists yet. */
  note?: string;
  tag_ids?: number[];
  /** Jen v souhrnu `include_children=1`: true = aktivní člen této
   *  komunity (ne jen podřízené). */
  is_direct_member?: boolean;
  /** Jen v souhrnu `include_children=1`: komunity, odkud osoba je. */
  source_workspaces?: CrmSourceWorkspace[];
}

/** Zdrojová komunita osoby v souhrnném CRM nadřazené komunity. */
export interface CrmSourceWorkspace {
  slug: string;
  name: string;
}

/** V2 — RSVPer, který NENÍ aktivní member komunity. Slim shape pro
 *  "Účastníci (kandidáti na členství)" sub-view. */
export interface WorkspaceParticipantSummary {
  id: number;
  email: string;
  full_name: string;
  phone: string;
  total_rsvps: number;
  upcoming_rsvps: number;
  last_rsvp_at: string | null;
  /** Jen v souhrnu `include_children=1`. */
  source_workspaces?: CrmSourceWorkspace[];
}

/** V2 — explicitně odebraný člen. Pro "Odebraní členové" sbalovací
 *  sekci s undo button. */
export interface WorkspaceRemovedMemberSummary {
  id: number;
  email: string;
  full_name: string;
  removed_at: string | null;
}

export interface PersonTag {
  id: number;
  name: string;
  /** Optional hex/token; empty falls back to brand color. */
  color: string;
  sort_order: number;
}

export interface WorkspaceInvitationSummary {
  id: number;
  email: string;
  status: string;
  invited_by_name: string;
  created_at: string;
}

export interface WorkspaceMemberRSVP {
  id: number;
  event_slug: string;
  event_title: string;
  event_starts_at: string;
  event_workspace_slug: string;
  status: MyRSVP["status"];
  payment_status: MyRSVP["payment_status"];
  created_at: string;
}

export interface WorkspaceMemberDetail {
  id: number;
  email: string;
  first_name: string;
  last_name: string;
  full_name: string;
  phone: string;
  bio: string;
  fitness_level: User["fitness_level"];
  diet: User["diet"];
  tshirt_size: string;
  rsvps: WorkspaceMemberRSVP[];
}

export const contracts = {
  listTemplates: (workspaceSlug: string) =>
    apiFetch<ContractTemplate[]>(
      `/api/contracts/${workspaceSlug}/templates/`,
    ),
  createTemplate: (
    workspaceSlug: string,
    payload: { name: string; description?: string; notion_url?: string; body_html?: string },
  ) =>
    apiFetch<ContractTemplate>(
      `/api/contracts/${workspaceSlug}/templates/`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  templateDetail: (workspaceSlug: string, templateId: number) =>
    apiFetch<ContractTemplate>(
      `/api/contracts/${workspaceSlug}/templates/${templateId}/`,
    ),
  updateTemplate: (
    workspaceSlug: string,
    templateId: number,
    payload: Partial<{
      name: string;
      description: string;
      body_html: string;
      notion_url: string;
    }>,
  ) =>
    apiFetch<ContractTemplate>(
      `/api/contracts/${workspaceSlug}/templates/${templateId}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  deleteTemplate: (workspaceSlug: string, templateId: number) =>
    apiFetch<void>(
      `/api/contracts/${workspaceSlug}/templates/${templateId}/`,
      { method: "DELETE" },
    ),
  syncTemplateFromNotion: (workspaceSlug: string, templateId: number) =>
    apiFetch<ContractTemplate>(
      `/api/contracts/${workspaceSlug}/templates/${templateId}/sync-notion/`,
      { method: "POST" },
    ),
  getEventContract: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<EventContractConfig>(
      `/api/contracts/${workspaceSlug}/events/${eventSlug}/contract/`,
    ),
  setEventContract: (
    workspaceSlug: string,
    eventSlug: string,
    payload: {
      template: number;
      auto_send_after_rsvp: boolean;
      require_before_payment: boolean;
    },
  ) =>
    apiFetch<EventContractConfig>(
      `/api/contracts/${workspaceSlug}/events/${eventSlug}/contract/`,
      { method: "PUT", body: JSON.stringify(payload) },
    ),
  removeEventContract: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<void>(
      `/api/contracts/${workspaceSlug}/events/${eventSlug}/contract/`,
      { method: "DELETE" },
    ),
  listRsvpContracts: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<RSVPContract[]>(
      `/api/contracts/${workspaceSlug}/events/${eventSlug}/rsvp-contracts/`,
    ),
  sendRsvpContract: (
    workspaceSlug: string,
    eventSlug: string,
    rsvpId: number,
  ) =>
    apiFetch<RSVPContract>(
      `/api/contracts/${workspaceSlug}/events/${eventSlug}/rsvp-contracts/${rsvpId}/send/`,
      { method: "POST" },
    ),
};

export const workspaces = {
  byPublicSlug: (slug: string) =>
    apiFetch<Workspace>(`/api/workspaces/${slug}/`),
  detail: (slug: string) =>
    apiFetch<Workspace>(`/api/workspaces/${slug}/detail/`),
  eventsFor: (slug: string) =>
    apiFetch<EventSummary[]>(`/api/workspaces/${slug}/events/`),
  sendContactMessage: (
    slug: string,
    payload: { name: string; email: string; message: string },
  ) =>
    apiFetch<{ sent: true }>(`/api/workspaces/${slug}/contact/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  members: (slug: string) =>
    apiFetch<WorkspaceMemberSummary[]>(`/api/workspaces/${slug}/members/`),
  /** Souhrnný CRM nadřazené komunity vč. všech aktivně připojených
   *  podřízených komunit (jen owner/admin; jen čtení). */
  membersWithChildren: (slug: string) =>
    apiFetch<WorkspaceMemberSummary[]>(
      `/api/workspaces/${slug}/members/?include_children=1`,
    ),
  participantsWithChildren: (slug: string) =>
    apiFetch<WorkspaceParticipantSummary[]>(
      `/api/workspaces/${slug}/participants/?include_children=1`,
    ),
  memberDetail: (slug: string, userId: number) =>
    apiFetch<WorkspaceMemberDetail>(
      `/api/workspaces/${slug}/members/${userId}/`,
    ),
  promoteMember: (slug: string, userId: number) =>
    apiFetch<{ user_id: number; role: WorkspaceRole }>(
      `/api/workspaces/${slug}/members/${userId}/promote/`,
      { method: "POST" },
    ),
  demoteMember: (slug: string, userId: number) =>
    apiFetch<{ user_id: number; role: WorkspaceRole }>(
      `/api/workspaces/${slug}/members/${userId}/demote/`,
      { method: "POST" },
    ),
  handoverOwnership: (slug: string, userId: number) =>
    apiFetch<{
      new_owner_id: number;
      old_owner_id: number;
      old_owner_role: WorkspaceRole;
    }>(`/api/workspaces/${slug}/members/${userId}/handover/`, {
      method: "POST",
    }),
  listTags: (slug: string) =>
    apiFetch<PersonTag[]>(`/api/workspaces/${slug}/tags/`),
  createTag: (slug: string, payload: { name: string; color?: string }) =>
    apiFetch<PersonTag>(`/api/workspaces/${slug}/tags/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateTag: (
    slug: string,
    tagId: number,
    payload: { name?: string; color?: string; sort_order?: number },
  ) =>
    apiFetch<PersonTag>(`/api/workspaces/${slug}/tags/${tagId}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteTag: (slug: string, tagId: number) =>
    apiFetch<void>(`/api/workspaces/${slug}/tags/${tagId}/`, {
      method: "DELETE",
    }),
  setMemberNote: (slug: string, userId: number, note: string) =>
    apiFetch<{ note: string }>(
      `/api/workspaces/${slug}/members/${userId}/note/`,
      { method: "PATCH", body: JSON.stringify({ note }) },
    ),
  attachMemberTag: (slug: string, userId: number, tagId: number) =>
    apiFetch<{ tag_ids: number[] }>(
      `/api/workspaces/${slug}/members/${userId}/tags/${tagId}/`,
      { method: "POST" },
    ),
  detachMemberTag: (slug: string, userId: number, tagId: number) =>
    apiFetch<{ tag_ids: number[] }>(
      `/api/workspaces/${slug}/members/${userId}/tags/${tagId}/`,
      { method: "DELETE" },
    ),
  membersCsvUrl: (slug: string) =>
    `${API_URL}/api/workspaces/${slug}/members.csv`,
  addExistingMember: (
    slug: string,
    userId: number,
    role: "member" | "admin" = "member",
  ) =>
    apiFetch<{ user_id: number; role: WorkspaceRole; created: boolean }>(
      `/api/workspaces/${slug}/members/add/`,
      {
        method: "POST",
        body: JSON.stringify({ user_id: userId, role }),
      },
    ),
  /** V2 — bulk add participants as members. Used by "Přidat do komunity"
   *  multi-select. Server is idempotent: already-active rows are no-op,
   *  removed rows get reactivated. */
  addMembers: (
    slug: string,
    userIds: number[],
    role: "member" | "admin" = "member",
  ) =>
    apiFetch<{
      added: number[];
      reactivated: number[];
      promoted: number[];
      already_active: number[];
      not_found: number[];
    }>(`/api/workspaces/${slug}/members/add/`, {
      method: "POST",
      body: JSON.stringify({ user_ids: userIds, role }),
    }),
  /** V2 — flip member.status to removed. Member row stays for audit;
   *  RSVPs are unaffected. Owner / admin must be demoted to member
   *  before they can be removed. */
  removeMember: (slug: string, userId: number) =>
    apiFetch<void>(
      `/api/workspaces/${slug}/members/${userId}/remove/`,
      { method: "POST" },
    ),
  /** V2 — list RSVPers who are NOT active members. UI "Účastníci"
   *  sub-section uses this; multi-select + addMembers promotes them.
   *  Removed members are NOT included (they're in /removed-members/). */
  participants: (slug: string) =>
    apiFetch<WorkspaceParticipantSummary[]>(
      `/api/workspaces/${slug}/participants/`,
    ),
  /** V2 — list explicit removed members. UI "Odebraní členové"
   *  collapsible section uses this for undo (re-add via addMembers). */
  removedMembers: (slug: string) =>
    apiFetch<WorkspaceRemovedMemberSummary[]>(
      `/api/workspaces/${slug}/removed-members/`,
    ),
  listInvitations: (slug: string) =>
    apiFetch<WorkspaceInvitationSummary[]>(
      `/api/workspaces/${slug}/invitations/`,
    ),
  createInvitation: (
    slug: string,
    email: string,
    role: "member" | "admin" = "member",
  ) =>
    apiFetch<
      | {
          mode: "direct";
          user_id: number;
          role: WorkspaceRole;
          created: boolean;
        }
      | {
          mode: "invited";
          id: number;
          email: string;
          status: string;
          created_at: string;
        }
    >(`/api/workspaces/${slug}/invitations/`, {
      method: "POST",
      body: JSON.stringify({ email, role }),
    }),
  cancelInvitation: (slug: string, invitationId: number) =>
    apiFetch<void>(`/api/workspaces/${slug}/invitations/${invitationId}/`, {
      method: "DELETE",
    }),
  bulkInvite: (
    slug: string,
    emails: string,
    role: "member" | "admin" = "member",
  ) =>
    apiFetch<{
      added: { email: string; role: WorkspaceRole }[];
      invited: { email: string; id: number }[];
      already_member: string[];
      already_invited: string[];
      invalid: { email: string; reason: string }[];
      total_processed: number;
    }>(`/api/workspaces/${slug}/invitations/bulk/`, {
      method: "POST",
      body: JSON.stringify({ emails, role }),
    }),
  getInviteLink: (slug: string) =>
    apiFetch<{ public_invite_token: string; invite_url: string }>(
      `/api/workspaces/${slug}/invite-link/`,
    ),
  generateInviteLink: (slug: string) =>
    apiFetch<{ public_invite_token: string; invite_url: string }>(
      `/api/workspaces/${slug}/invite-link/`,
      { method: "POST" },
    ),
  revokeInviteLink: (slug: string) =>
    apiFetch<{ public_invite_token: string; invite_url: string }>(
      `/api/workspaces/${slug}/invite-link/`,
      { method: "DELETE" },
    ),
  lookupInvitation: (token: string) =>
    apiFetch<{
      email: string;
      status: string;
      workspace: { slug: string; name: string; bio: string };
      invited_by_name: string;
    }>(`/api/workspaces/_/invitations/${token}/`),
  acceptInvitation: (token: string) =>
    apiFetch<{ workspace_slug: string }>(
      `/api/workspaces/_/invitations/${token}/accept/`,
      { method: "POST" },
    ),
  lookupPublicInvite: (token: string) =>
    apiFetch<{ workspace: { slug: string; name: string; bio: string } }>(
      `/api/workspaces/_/join/${token}/`,
    ),
  acceptPublicInvite: (token: string) =>
    apiFetch<{ workspace_slug: string; role: WorkspaceRole; created: boolean }>(
      `/api/workspaces/_/join/${token}/accept/`,
      { method: "POST" },
    ),
  bulkEmailMembers: (
    slug: string,
    payload: { user_ids: number[]; subject: string; body: string },
  ) =>
    apiFetch<{ sent: number; skipped: number }>(
      `/api/workspaces/${slug}/members/bulk-email/`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  reconcilePayments: async (slug: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return apiFetch<{
      total_rows: number;
      credits: number;
      matched: Array<{
        tx: {
          date: string | null;
          amount: string;
          variable_symbol: string;
          message: string;
          counterparty: string;
        };
        rsvp_id: number;
        event_title: string;
        user_full_name: string;
        user_email: string;
        amount_mismatch: boolean;
      }>;
      unmatched: Array<{
        date: string | null;
        amount: string;
        variable_symbol: string;
        message: string;
        counterparty: string;
      }>;
      already_paid: Array<{
        date: string | null;
        amount: string;
        variable_symbol: string;
        message: string;
        counterparty: string;
      }>;
    }>(`/api/workspaces/${slug}/payments/reconcile/`, {
      method: "POST",
      body: form,
    });
  },
  mine: () => apiFetch<Workspace[]>("/api/workspaces/mine/"),
  personal: () => apiFetch<Workspace>("/api/workspaces/personal/"),
  create: (payload: WorkspaceCreatePayload) =>
    apiFetch<Workspace>("/api/workspaces/", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  update: (slug: string, payload: WorkspaceWritePayload) =>
    apiFetch<Workspace>(`/api/workspaces/${slug}/detail/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  uploadLogo: (slug: string, file: File) => {
    const fd = new FormData();
    fd.append("logo", file);
    return apiFetch<Workspace>(`/api/workspaces/${slug}/logo/`, {
      method: "POST",
      body: fd,
    });
  },
  deleteLogo: (slug: string) =>
    apiFetch<Workspace>(`/api/workspaces/${slug}/logo/`, { method: "DELETE" }),
  uploadCover: (slug: string, file: File) => {
    const fd = new FormData();
    fd.append("cover", file);
    return apiFetch<Workspace>(`/api/workspaces/${slug}/cover/`, {
      method: "POST",
      body: fd,
    });
  },
  deleteCover: (slug: string) =>
    apiFetch<Workspace>(`/api/workspaces/${slug}/cover/`, { method: "DELETE" }),
  join: (
    slug: string,
    account?: {
      email: string;
      first_name: string;
      last_name: string;
      phone?: string;
    },
  ) =>
    apiFetch<WorkspaceJoinResult>(`/api/workspaces/${slug}/join/`, {
      method: "POST",
      body: account ? JSON.stringify({ account }) : undefined,
    }),
  pendingMembers: (slug: string) =>
    apiFetch<WorkspaceMemberRecord[]>(
      `/api/workspaces/${slug}/pending-members/`,
    ),
  approveMember: (slug: string, memberId: number) =>
    apiFetch<WorkspaceMemberRecord>(
      `/api/workspaces/${slug}/members/${memberId}/approve/`,
      { method: "POST" },
    ),
  rejectMember: (slug: string, memberId: number, reason?: string) =>
    apiFetch<WorkspaceMemberRecord>(
      `/api/workspaces/${slug}/members/${memberId}/reject/`,
      {
        method: "POST",
        body: JSON.stringify(reason ? { reason } : {}),
      },
    ),
  // Nested community hierarchy (Slice 2 vize „community awareness")
  hierarchy: (slug: string) =>
    apiFetch<WorkspaceHierarchy>(`/api/workspaces/${slug}/parent/`),
  setParent: (slug: string, parentSlug: string) =>
    apiFetch<WorkspaceHierarchy>(`/api/workspaces/${slug}/parent/`, {
      method: "POST",
      body: JSON.stringify({ parent_slug: parentSlug }),
    }),
  unlinkParent: (slug: string) =>
    apiFetch<WorkspaceHierarchy>(`/api/workspaces/${slug}/parent/`, {
      method: "DELETE",
    }),
  approveChild: (parentSlug: string, childSlug: string) =>
    apiFetch<WorkspaceHierarchy>(
      `/api/workspaces/${parentSlug}/children/${childSlug}/approve/`,
      { method: "POST" },
    ),
  rejectChild: (parentSlug: string, childSlug: string) =>
    apiFetch<WorkspaceHierarchy>(
      `/api/workspaces/${parentSlug}/children/${childSlug}/reject/`,
      { method: "POST" },
    ),
};

// -------- Personal calendar sources (Slice 5) ----------
export interface CalendarSource {
  id: number;
  name: string;
  ical_url: string;
  enabled: boolean;
  color: string;
  last_synced_at: string | null;
  last_error: string;
  block_count: number;
  created_at: string;
}

export const personalCalendar = {
  listSources: () =>
    apiFetch<{ sources: CalendarSource[] }>(
      "/api/personal-calendar/sources/",
    ),
  addSource: (payload: {
    name: string;
    ical_url: string;
    color?: string;
  }) =>
    apiFetch<CalendarSource>("/api/personal-calendar/sources/", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateSource: (
    id: number,
    payload: Partial<Pick<CalendarSource, "name" | "enabled" | "color">>,
  ) =>
    apiFetch<CalendarSource>(`/api/personal-calendar/sources/${id}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteSource: (id: number) =>
    apiFetch<{ deleted: boolean }>(
      `/api/personal-calendar/sources/${id}/`,
      { method: "DELETE" },
    ),
  syncSource: (id: number) =>
    apiFetch<CalendarSource & { sync_ok: boolean; sync_message: string }>(
      `/api/personal-calendar/sources/${id}/sync/`,
      { method: "POST" },
    ),
  busyDays: (from: string, to: string) =>
    apiFetch<{ from: string; to: string; busy_days: string[] }>(
      `/api/personal-calendar/busy-days/?from=${from}&to=${to}`,
    ),
};

export interface WorkspaceHierarchyParent {
  slug: string;
  name: string;
  link_status: "pending" | "active";
}

export interface WorkspaceHierarchyChild {
  slug: string;
  name: string;
  link_status: "pending" | "active" | "";
  requested_at: string | null;
}

export interface WorkspaceHierarchy {
  workspace_slug: string;
  parent: WorkspaceHierarchyParent | null;
  children: WorkspaceHierarchyChild[];
}

export type CommunityMemberStatus =
  | "pending"
  | "member"
  | "declined"
  | "removed";

export type CommunityMemberRole = "admin" | "member";

export interface Community {
  id: number;
  slug: string;
  name: string;
  description: string;
  cover_url: string | null;
  visibility: "private" | "unlisted" | "public";
  membership_policy: "approval" | "invite_only";
  workspace_slug: string;
  workspace_name: string;
  member_count: number;
  my_membership: {
    status: CommunityMemberStatus;
    role: CommunityMemberRole;
  } | null;
  created_at: string;
}

export interface CommunityMemberRecord {
  id: number;
  status: CommunityMemberStatus;
  role: CommunityMemberRole;
  joined_at: string;
  decided_at: string | null;
  user_email: string;
  user_full_name: string;
}

export type CommunityJoinStatus =
  | "pending"
  | "already_pending"
  | "already_member";

export interface CommunityJoinResult {
  status: CommunityJoinStatus;
  membership: CommunityMemberRecord;
}

export interface CommunityWritePayload {
  slug: string;
  name: string;
  description?: string;
  visibility?: Community["visibility"];
  membership_policy?: Community["membership_policy"];
}

export interface CommunityInviteResult {
  added: CommunityMemberRecord[];
  skipped_already_member: string[];
  no_account_yet: string[];
}

export const communities = {
  forWorkspace: (workspaceSlug: string) =>
    apiFetch<Community[]>(`/api/communities/workspaces/${workspaceSlug}/`),
  create: (workspaceSlug: string, payload: CommunityWritePayload) =>
    apiFetch<Community>(`/api/communities/workspaces/${workspaceSlug}/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  detail: (workspaceSlug: string, communitySlug: string) =>
    apiFetch<Community>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/`,
    ),
  update: (
    workspaceSlug: string,
    communitySlug: string,
    payload: Partial<CommunityWritePayload>,
  ) =>
    apiFetch<Community>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  remove: (workspaceSlug: string, communitySlug: string) =>
    apiFetch<void>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/`,
      { method: "DELETE" },
    ),
  members: (workspaceSlug: string, communitySlug: string) =>
    apiFetch<CommunityMemberRecord[]>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/members/`,
    ),
  invite: (workspaceSlug: string, communitySlug: string, emails: string) =>
    apiFetch<CommunityInviteResult>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/members/`,
      { method: "POST", body: JSON.stringify({ emails }) },
    ),
  removeMember: (
    workspaceSlug: string,
    communitySlug: string,
    memberId: number,
  ) =>
    apiFetch<void>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/members/${memberId}/`,
      { method: "DELETE" },
    ),
  setMemberRole: (
    workspaceSlug: string,
    communitySlug: string,
    memberId: number,
    role: CommunityMemberRole,
  ) =>
    apiFetch<CommunityMemberRecord>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/members/${memberId}/role/`,
      { method: "POST", body: JSON.stringify({ role }) },
    ),
  join: (
    workspaceSlug: string,
    communitySlug: string,
    account?: {
      email: string;
      first_name: string;
      last_name: string;
      phone?: string;
    },
  ) =>
    apiFetch<CommunityJoinResult>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/join/`,
      {
        method: "POST",
        body: account ? JSON.stringify({ account }) : undefined,
      },
    ),
  approveMember: (
    workspaceSlug: string,
    communitySlug: string,
    memberId: number,
  ) =>
    apiFetch<CommunityMemberRecord>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/members/${memberId}/approve/`,
      { method: "POST" },
    ),
  rejectMember: (
    workspaceSlug: string,
    communitySlug: string,
    memberId: number,
    reason?: string,
  ) =>
    apiFetch<CommunityMemberRecord>(
      `/api/communities/workspaces/${workspaceSlug}/${communitySlug}/members/${memberId}/reject/`,
      {
        method: "POST",
        body: JSON.stringify(reason ? { reason } : {}),
      },
    ),
};

export interface EventWritePayload {
  slug: string;
  title: string;
  description?: string;
  community_slugs?: string[];
  starts_at: string;
  ends_at: string;
  tz?: string;
  location_text?: string;
  meeting_point_text?: string;
  location_url?: string;
  capacity?: number | null;
  waitlist_enabled?: boolean;
  require_phone_on_rsvp?: boolean;
  visibility?: "public" | "invite_only";
  status?: "draft" | "published" | "closed" | "cancelled" | "completed";
  requires_approval?: boolean;
  /** Náročnost — používá veřejné API pro externí konzumenty. */
  difficulty?: "" | "light" | "moderate" | "hard" | "extreme";
  /** ISO 8601 nebo null. */
  registration_opens_at?: string | null;
  /** ISO 8601 nebo null. */
  registration_closes_at?: string | null;
  blocks?: EventBlock[];
  enabled_questionnaire_sections?: QuestionnaireSection[];
  cancellation_reason?: string;
  price_amount?: string | null;
  price_currency?: string;
  price_note?: string;
  payment_in_cash?: boolean;
  billing_profile?: number | null;
  shared_workspace_slugs?: string[];
  required_documents?: RequiredDocumentSpec[];
  /** FK id of a GearList owned by the event creator; null clears it. */
  recommended_gear_list?: number | null;
  risk_checklist?: RiskChecklistItem[];
}

export const events = {
  publicEvent: async (workspaceSlug: string, eventSlug: string) => {
    // Non-owners viewing a draft event get a slim "is_draft_preview"
    // payload (200, not 404) so the public landing page can render a
    // friendly placeholder. For everywhere else that expects a full
    // Event (admin cockpit, participant zone, RSVP form), convert that
    // to a 404 so callers' existing redirect logic kicks in.
    const data = await apiFetch<Event & { is_draft_preview?: boolean }>(
      `/api/events/${workspaceSlug}/${eventSlug}/`,
    );
    if ((data as { is_draft_preview?: boolean }).is_draft_preview) {
      throw new ApiError(404, { detail: "Event not found." });
    }
    return data as Event;
  },
  /** Canonical share URL fetch — `/api/events/e/<public_id>/`. Used
   *  by the `/e/[publicId]` route (2026-09-11). Draft-preview handling
   *  same as `publicEvent`. */
  publicEventByHash: async (publicId: string) => {
    const data = await apiFetch<Event & { is_draft_preview?: boolean }>(
      `/api/events/e/${publicId}/`,
    );
    if ((data as { is_draft_preview?: boolean }).is_draft_preview) {
      throw new ApiError(404, { detail: "Event not found." });
    }
    return data as Event;
  },
  rsvp: (
    workspaceSlug: string,
    eventSlug: string,
    payload: { answers: RSVPAnswers; account?: RSVPAccount },
  ) =>
    apiFetch<MyRSVP>(`/api/events/${workspaceSlug}/${eventSlug}/rsvp/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelMyRsvp: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<MyRSVP>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/cancel/`,
      { method: "POST" },
    ),
  /** Magic-link cancel pro guest RSVP. Endpoint je nezávislý na
   *  workspace/event slug — token sám identifikuje RSVP, anon user
   *  nepotřebuje session. */
  rsvpCancelInfoByToken: (token: string) =>
    apiFetch<{
      event_title: string;
      event_starts_at: string;
      workspace_name: string;
      status: string;
      user_name: string;
    }>(`/api/events/rsvp/cancel-by-token/?token=${encodeURIComponent(token)}`),
  rsvpCancelByToken: (token: string) =>
    apiFetch<{ status: string }>(
      `/api/events/rsvp/cancel-by-token/`,
      { method: "POST", body: JSON.stringify({ token }) },
    ),
  /** Public post-event feedback flow. Token = RSVP.feedback_token
   *  (UUID). GET vrátí kontext akce + případnou už uloženou odpověď;
   *  POST je upsert, druhý submit přepíše první. Bez auth. */
  feedbackInfoByToken: (token: string) =>
    apiFetch<{
      event_title: string;
      event_starts_at: string;
      event_ends_at: string;
      event_location: string;
      existing: {
        rating: number;
        went_well: string;
        could_improve: string;
        consented_to_publish: boolean;
        updated_at: string;
      } | null;
    }>(`/api/events/feedback/${encodeURIComponent(token)}/`),
  submitFeedbackByToken: (
    token: string,
    payload: {
      rating: number;
      went_well: string;
      could_improve: string;
      consented_to_publish: boolean;
    },
  ) =>
    apiFetch<{
      rating: number;
      went_well: string;
      could_improve: string;
      consented_to_publish: boolean;
      updated_at: string;
    }>(`/api/events/feedback/${encodeURIComponent(token)}/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  /** Owner surface — vrátí list submitted feedback pro akci. */
  listFeedback: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<EventFeedback[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/feedback/`,
    ),
  /** Owner-triggered fan-out — mail všem YES non-organizer RSVP. */
  sendFeedbackRequest: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<{ sent: number }>(
      `/api/events/${workspaceSlug}/${eventSlug}/feedback/`,
      { method: "POST" },
    ),
  /** Owner toggle — zveřejnit nebo skrýt jednotlivou zpětnou vazbu
   *  jako referenci. Frontend používá landing sekce „Reference"
   *  + admin overview `/tvurce/reference`. */
  publishFeedback: (
    workspaceSlug: string,
    eventSlug: string,
    feedbackId: number,
    isPublic: boolean,
  ) =>
    apiFetch<EventFeedback>(
      `/api/events/${workspaceSlug}/${eventSlug}/feedback/${feedbackId}/publish/`,
      {
        method: "PATCH",
        body: JSON.stringify({ is_public: isPublic }),
      },
    ),
  /** Owner přehled všech zpětných vazeb napříč akcemi workspacu. */
  workspaceReferences: (workspaceSlug: string) =>
    apiFetch<EventFeedback[]>(
      `/api/events/${workspaceSlug}/references/`,
    ),
  /** Externí odkazy k akci (Google Sheet, Notion, mapa, ...). GET
   *  vrátí anonu jen `is_public=True`, owner/co-creator všechno. */
  listLinks: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<
      Array<{
        id: number;
        title: string;
        url: string;
        is_public: boolean;
        sort_order: number;
        created_at: string;
        updated_at: string;
      }>
    >(`/api/events/${workspaceSlug}/${eventSlug}/links/`),
  createLink: (
    workspaceSlug: string,
    eventSlug: string,
    payload: { title: string; url: string; is_public: boolean; sort_order?: number },
  ) =>
    apiFetch<{
      id: number;
      title: string;
      url: string;
      is_public: boolean;
      sort_order: number;
      created_at: string;
      updated_at: string;
    }>(`/api/events/${workspaceSlug}/${eventSlug}/links/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateLink: (
    workspaceSlug: string,
    eventSlug: string,
    linkId: number,
    payload: Partial<{ title: string; url: string; is_public: boolean; sort_order: number }>,
  ) =>
    apiFetch<{
      id: number;
      title: string;
      url: string;
      is_public: boolean;
      sort_order: number;
      created_at: string;
      updated_at: string;
    }>(`/api/events/${workspaceSlug}/${eventSlug}/links/${linkId}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteLink: (workspaceSlug: string, eventSlug: string, linkId: number) =>
    apiFetch<void>(
      `/api/events/${workspaceSlug}/${eventSlug}/links/${linkId}/`,
      { method: "DELETE" },
    ),
  /** Event costing (kalkulace) — meta, řádky, spočítaný P&L summary.
   *  Owner-only. Opt-in per akci (`meta.enabled`). */
  getCosting: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<CostingResponse>(
      `/api/events/${workspaceSlug}/${eventSlug}/costing/`,
    ),
  updateCostingMeta: (
    workspaceSlug: string,
    eventSlug: string,
    payload: Partial<{
      enabled: boolean;
      expected_paying_count: number | null;
      margin_pct: string | null;
      notes: string;
    }>,
  ) =>
    apiFetch<CostingResponse>(
      `/api/events/${workspaceSlug}/${eventSlug}/costing/`,
      { method: "PUT", body: JSON.stringify(payload) },
    ),
  createCostItem: (
    workspaceSlug: string,
    eventSlug: string,
    payload: {
      name: string;
      kind: "fixed" | "per_person";
      planned_amount?: string | null;
      actual_amount?: string | null;
      sort_order?: number;
      notes?: string;
    },
  ) =>
    apiFetch<CostItemRow>(
      `/api/events/${workspaceSlug}/${eventSlug}/costing/items/`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  updateCostItem: (
    workspaceSlug: string,
    eventSlug: string,
    itemId: number,
    payload: Partial<{
      name: string;
      kind: "fixed" | "per_person";
      planned_amount: string | null;
      actual_amount: string | null;
      sort_order: number;
      notes: string;
    }>,
  ) =>
    apiFetch<CostItemRow>(
      `/api/events/${workspaceSlug}/${eventSlug}/costing/items/${itemId}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  deleteCostItem: (
    workspaceSlug: string,
    eventSlug: string,
    itemId: number,
  ) =>
    apiFetch<void>(
      `/api/events/${workspaceSlug}/${eventSlug}/costing/items/${itemId}/`,
      { method: "DELETE" },
    ),
  /** „Mé úkoly" dashboard — přiřazené mně napříč všemi akcemi +
   *  úkoly na akcích, kde jsem owner/co-creator, přiřazené někomu
   *  jinému. Vše non-done, řazeno podle due_at ASC (NULLS LAST). */
  myTasks: () =>
    apiFetch<{
      assigned_to_me: ChecklistItemRow[];
      on_events_i_manage: ChecklistItemRow[];
    }>("/api/events/my-tasks/"),
  mine: () => apiFetch<EventSummary[]>("/api/events/mine/"),
  owner: () => apiFetch<EventSummary[]>("/api/events/owner/"),
  rsvpList: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<RSVPRecord[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/`,
    ),
  create: (workspaceSlug: string, payload: EventWritePayload) =>
    apiFetch<Event>(`/api/events/${workspaceSlug}/create/`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  /** V2.1 — extract a draft Event payload from a Notion URL.
   *  Returns a slim object (subset of Event fields) the create form
   *  can mount as `initial`. Does NOT persist. */
  ingestFromSource: (url: string) =>
    apiFetch<EventDraftFromSource>("/api/events/from-source/", {
      method: "POST",
      body: JSON.stringify({ url }),
    }),
  /** Re-read the Notion page bound to this event (via external_ref =
   *  "notion:<page_id>") and apply the new content. Only callable when
   *  the event already has a notion: ref — fresh ingests still go
   *  through ingestFromSource. */
  syncFromSource: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<{
      event_id: number;
      event_slug: string;
      workspace_slug: string;
      fields_updated: string[];
      notes: string[];
    }>(
      `/api/events/${workspaceSlug}/${eventSlug}/sync-from-source/`,
      { method: "POST" },
    ),
  /** Bind a manually-created event to a Notion page so the standard
   *  sync flow can take over. After this, the edit page exposes
   *  syncFromSource via the existing "Aktualizovat z Notion" section.
   *
   *  Pass `replace: true` to swap the link on an already-bound event
   *  (e.g. the Notion source moved to a new page). */
  linkNotion: (
    workspaceSlug: string,
    eventSlug: string,
    url: string,
    options?: { replace?: boolean },
  ) =>
    apiFetch<Event>(
      `/api/events/${workspaceSlug}/${eventSlug}/link-notion/`,
      {
        method: "POST",
        body: JSON.stringify({
          url,
          ...(options?.replace ? { replace: true } : {}),
        }),
      },
    ),
  update: (
    workspaceSlug: string,
    eventSlug: string,
    payload: Partial<EventWritePayload>,
  ) =>
    apiFetch<Event>(`/api/events/${workspaceSlug}/${eventSlug}/update/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  cancel: (workspaceSlug: string, eventSlug: string, reason: string) =>
    apiFetch<Event>(`/api/events/${workspaceSlug}/${eventSlug}/cancel/`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  trashList: () => apiFetch<EventSummary[]>("/api/events/trash/"),
  softDelete: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<Event>(`/api/events/${workspaceSlug}/${eventSlug}/delete/`, {
      method: "POST",
    }),
  restore: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<Event>(`/api/events/${workspaceSlug}/${eventSlug}/restore/`, {
      method: "POST",
    }),
  purge: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<void>(`/api/events/${workspaceSlug}/${eventSlug}/purge/`, {
      method: "POST",
    }),
  uploadCover: (workspaceSlug: string, eventSlug: string, file: File) => {
    const fd = new FormData();
    fd.append("cover", file);
    return apiFetch<Event>(
      `/api/events/${workspaceSlug}/${eventSlug}/cover/`,
      { method: "POST", body: fd },
    );
  },
  deleteCover: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<Event>(`/api/events/${workspaceSlug}/${eventSlug}/cover/`, {
      method: "DELETE",
    }),
  duplicate: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<Event>(
      `/api/events/${workspaceSlug}/${eventSlug}/duplicate/`,
      { method: "POST" },
    ),
  listImages: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<EventImage[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/images/`,
    ),
  uploadImage: (workspaceSlug: string, eventSlug: string, file: File) => {
    const fd = new FormData();
    fd.append("image", file);
    return apiFetch<EventImage>(
      `/api/events/${workspaceSlug}/${eventSlug}/images/`,
      { method: "POST", body: fd },
    );
  },
  deleteImage: (workspaceSlug: string, eventSlug: string, imageId: number) =>
    apiFetch<void>(
      `/api/events/${workspaceSlug}/${eventSlug}/images/${imageId}/`,
      { method: "DELETE" },
    ),
  reorderImages: (
    workspaceSlug: string,
    eventSlug: string,
    order: number[],
  ) =>
    apiFetch<EventImage[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/images/reorder/`,
      { method: "POST", body: JSON.stringify({ order }) },
    ),
  uploadBlockImage: (workspaceSlug: string, eventSlug: string, file: File) => {
    const fd = new FormData();
    fd.append("image", file);
    return apiFetch<{ url: string }>(
      `/api/events/${workspaceSlug}/${eventSlug}/block-images/`,
      { method: "POST", body: fd },
    );
  },
  approveRsvp: (workspaceSlug: string, eventSlug: string, rsvpId: number) =>
    apiFetch<RSVPRecord>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/approve/`,
      { method: "POST" },
    ),
  participantProfile: (
    workspaceSlug: string,
    eventSlug: string,
    rsvpId: number,
  ) =>
    apiFetch<ParticipantProfile>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/profile/`,
    ),
  people: () => apiFetch<PersonSummary[]>("/api/auth/me/people/"),
  /** Aggregate — všechny zpětné vazby napříč akcemi vlastněných
   *  workspaces. Pro `/tvurce/reference` overview. */
  allReferences: () =>
    apiFetch<EventFeedback[]>("/api/auth/me/references/"),
  person: (userId: number) =>
    apiFetch<PersonDetail>(`/api/auth/me/people/${userId}/`),
  /** V2 Lidé — hide a person from caller's roster. Their account +
   *  RSVPs are untouched, but creator_people filters them out. Undo
   *  via unhidePerson. */
  hidePerson: (userId: number) =>
    apiFetch<void>(`/api/auth/me/people/${userId}/hide/`, {
      method: "POST",
    }),
  unhidePerson: (userId: number) =>
    apiFetch<void>(`/api/auth/me/people/${userId}/hide/`, {
      method: "DELETE",
    }),
  /** V2 Lidé — list of users this creator has hidden, for the
   *  collapsible "Skrytí lidé" section with restore button. */
  hiddenPeople: () =>
    apiFetch<HiddenPersonSummary[]>("/api/auth/me/people/hidden/"),
  /** V2 Lidé — heavy purge. Cancels caller-owned RSVPs by this user,
   *  removes PersonProfile (notes/tags), removes WorkspaceMember rows
   *  in caller's workspaces (non-admin), removes the hidden marker.
   *  Target user account itself stays intact. */
  purgePerson: (userId: number) =>
    apiFetch<void>(`/api/auth/me/people/${userId}/purge/`, {
      method: "POST",
    }),
  listCollaborators: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<EventCollaborator[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/collaborators/`,
    ),
  /** Picker pool pro Organizers landing block — vrátí union {workspace
   *  owner + admins} ∪ {EventCollaborators}, dedup-nutý podle user_id,
   *  s bio + avatar_url + role tagem. Workspace owner se objevuje vždy
   *  (i bez explicit collaborator řádky). Owner-only. */
  listOrganizerPool: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<OrganizerPoolEntry[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/organizer-pool/`,
    ),
  addCollaborator: (
    workspaceSlug: string,
    eventSlug: string,
    email: string,
  ) =>
    apiFetch<EventCollaborator>(
      `/api/events/${workspaceSlug}/${eventSlug}/collaborators/`,
      { method: "POST", body: JSON.stringify({ email }) },
    ),
  removeCollaborator: (
    workspaceSlug: string,
    eventSlug: string,
    userId: number,
  ) =>
    apiFetch<void>(
      `/api/events/${workspaceSlug}/${eventSlug}/collaborators/${userId}/`,
      { method: "DELETE" },
    ),
  rejectRsvp: (workspaceSlug: string, eventSlug: string, rsvpId: number) =>
    apiFetch<RSVPRecord>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/reject/`,
      { method: "POST" },
    ),
  /** Owner-side hard-remove libovolného RSVP. Smaže RSVP + případný
   *  EventCollaborator záznam, takže re-přihlášení projde standardním
   *  schvalováním. `rejectRsvp` umí jen `pending_approval`; tohle je
   *  univerzální (duplikáty, organizátoři, odhlášení účastníci). */
  listEventDocuments: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<{
      required_documents: { key: string; label: string; required: boolean }[];
      documents: EventDocument[];
    }>(`/api/events/${workspaceSlug}/${eventSlug}/documents/`),
  verifyDocument: (
    workspaceSlug: string,
    eventSlug: string,
    documentId: number,
  ) =>
    apiFetch<EventDocument>(
      `/api/events/${workspaceSlug}/${eventSlug}/documents/${documentId}/verify/`,
      { method: "POST" },
    ),
  unverifyDocument: (
    workspaceSlug: string,
    eventSlug: string,
    documentId: number,
  ) =>
    apiFetch<EventDocument>(
      `/api/events/${workspaceSlug}/${eventSlug}/documents/${documentId}/unverify/`,
      { method: "POST" },
    ),
  rejectDocument: (
    workspaceSlug: string,
    eventSlug: string,
    documentId: number,
    reason: string,
  ) =>
    apiFetch<EventDocument>(
      `/api/events/${workspaceSlug}/${eventSlug}/documents/${documentId}/reject/`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  moveEventToWorkspace: (
    workspaceSlug: string,
    eventSlug: string,
    targetWorkspaceSlug: string,
  ) =>
    apiFetch<{
      ok: true;
      new_workspace_slug: string;
      event_slug: string;
    }>(`/api/events/${workspaceSlug}/${eventSlug}/move-workspace/`, {
      method: "POST",
      body: JSON.stringify({ target_workspace_slug: targetWorkspaceSlug }),
    }),
  removeRsvp: (workspaceSlug: string, eventSlug: string, rsvpId: number) =>
    apiFetch<{ removed: true; rsvp_id: number }>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/remove/`,
      { method: "POST" },
    ),
  /** Skryje "Možný duplikát" badge na konkrétním RSVP — owner explicitně
   *  potvrdil "není to duplikát" (otec a syn). Per-event, idempotentní. */
  dismissDuplicateHint: (
    workspaceSlug: string,
    eventSlug: string,
    rsvpId: number,
  ) =>
    apiFetch<RSVPRecord>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/duplicate-dismiss/`,
      { method: "POST" },
    ),
  paymentInstructions: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<RSVPPaymentInstructions>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/payment/`,
    ),
  markRsvpPaid: (workspaceSlug: string, eventSlug: string, rsvpId: number) =>
    apiFetch<RSVPRecord>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/mark-paid/`,
      { method: "POST" },
    ),
  toggleRsvpOrganizer: (
    workspaceSlug: string,
    eventSlug: string,
    rsvpId: number,
    isOrganizer: boolean,
  ) =>
    apiFetch<RSVPRecord>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvps/${rsvpId}/organizer/`,
      {
        method: "POST",
        body: JSON.stringify({ is_organizer: isOrganizer }),
      },
    ),
  toggleGearChecklistItem: (
    workspaceSlug: string,
    eventSlug: string,
    itemId: number,
    isChecked: boolean,
  ) =>
    apiFetch<{ gear_checklist: Record<string, string> }>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/gear-checklist/`,
      {
        method: "PATCH",
        body: JSON.stringify({ item_id: itemId, is_checked: isChecked }),
      },
    ),
  myDocuments: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<RSVPDocumentsBundle>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/documents/`,
    ),
  uploadDocument: (
    workspaceSlug: string,
    eventSlug: string,
    key: string,
    file: File,
  ) => {
    const fd = new FormData();
    fd.append("key", key);
    fd.append("file", file);
    return apiFetch<RSVPDocument>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/documents/`,
      { method: "POST", body: fd },
    );
  },
  deleteDocument: (
    workspaceSlug: string,
    eventSlug: string,
    documentId: number,
  ) =>
    apiFetch<void>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/documents/${documentId}/`,
      { method: "DELETE" },
    ),
  invoices: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<Invoice[]>(
      `/api/events/${workspaceSlug}/${eventSlug}/invoices/`,
    ),
  invoiceDetail: (
    workspaceSlug: string,
    eventSlug: string,
    invoiceId: number,
  ) =>
    apiFetch<Invoice>(
      `/api/events/${workspaceSlug}/${eventSlug}/invoices/${invoiceId}/`,
    ),
  updateInvoice: (
    workspaceSlug: string,
    eventSlug: string,
    invoiceId: number,
    patch: Partial<Invoice>,
  ) =>
    apiFetch<Invoice>(
      `/api/events/${workspaceSlug}/${eventSlug}/invoices/${invoiceId}/`,
      { method: "PATCH", body: JSON.stringify(patch) },
    ),
  myInvoice: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<Invoice>(
      `/api/events/${workspaceSlug}/${eventSlug}/rsvp/invoice/`,
    ),
  checklist: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<EventChecklist>(
      `/api/events/${workspaceSlug}/${eventSlug}/checklist/`,
    ),
  addChecklistItem: (
    workspaceSlug: string,
    eventSlug: string,
    payload: {
      title: string;
      description?: string;
      category?: string;
      assignee?: number | null;
      due_at?: string | null;
    },
  ) =>
    apiFetch<ChecklistManualItem>(
      `/api/events/${workspaceSlug}/${eventSlug}/checklist/items/`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  updateChecklistItem: (
    workspaceSlug: string,
    eventSlug: string,
    itemId: number,
    payload: Partial<{
      title: string;
      description: string;
      category: string;
      done: boolean;
      sort_order: number;
      remind_at: string | null;
      remind_audience: ChecklistRemindAudience;
      assignee: number | null;
      due_at: string | null;
    }>,
  ) =>
    apiFetch<ChecklistManualItem>(
      `/api/events/${workspaceSlug}/${eventSlug}/checklist/items/${itemId}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  sendChecklistReminderNow: (
    workspaceSlug: string,
    eventSlug: string,
    itemId: number,
  ) =>
    apiFetch<ChecklistManualItem>(
      `/api/events/${workspaceSlug}/${eventSlug}/checklist/items/${itemId}/send-now/`,
      { method: "POST" },
    ),
  deleteChecklistItem: (
    workspaceSlug: string,
    eventSlug: string,
    itemId: number,
  ) =>
    apiFetch<void>(
      `/api/events/${workspaceSlug}/${eventSlug}/checklist/items/${itemId}/`,
      { method: "DELETE" },
    ),
  addChecklistFromPreset: (
    workspaceSlug: string,
    eventSlug: string,
    key: string,
  ) =>
    apiFetch<ChecklistManualItem>(
      `/api/events/${workspaceSlug}/${eventSlug}/checklist/from-preset/`,
      { method: "POST", body: JSON.stringify({ key }) },
    ),
};

/** Discussion wall API — works against either a workspace or an event.
 *  Two URL families share the same shape; pass the parent in `scope`. */
export const discussions = {
  listWorkspace: (slug: string) =>
    apiFetch<DiscussionTopic[]>(`/api/discussions/workspace/${slug}/topics/`),
  createWorkspaceTopic: (slug: string, payload: TopicWritePayload) =>
    apiFetch<DiscussionTopicDetail>(
      `/api/discussions/workspace/${slug}/topics/`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  workspaceTopic: (slug: string, topicId: number) =>
    apiFetch<DiscussionTopicDetail>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/`,
    ),
  updateWorkspaceTopic: (
    slug: string,
    topicId: number,
    payload: Partial<TopicWritePayload> & { locked?: boolean },
  ) =>
    apiFetch<DiscussionTopicDetail>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  deleteWorkspaceTopic: (slug: string, topicId: number) =>
    apiFetch<void>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/`,
      { method: "DELETE" },
    ),
  addWorkspaceComment: (
    slug: string,
    topicId: number,
    body: string,
    parent: number | null = null,
    attachment: File | null = null,
  ) => {
    if (attachment) {
      const fd = new FormData();
      fd.append("body", body);
      if (parent != null) fd.append("parent", String(parent));
      fd.append("attachment", attachment);
      return apiFetch<DiscussionComment>(
        `/api/discussions/workspace/${slug}/topics/${topicId}/comments/`,
        { method: "POST", body: fd },
      );
    }
    return apiFetch<DiscussionComment>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/comments/`,
      { method: "POST", body: JSON.stringify({ body, parent }) },
    );
  },
  deleteWorkspaceComment: (
    slug: string,
    topicId: number,
    commentId: number,
  ) =>
    apiFetch<void>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/comments/${commentId}/`,
      { method: "DELETE" },
    ),
  listEvent: (workspaceSlug: string, eventSlug: string) =>
    apiFetch<DiscussionTopic[]>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/`,
    ),
  createEventTopic: (
    workspaceSlug: string,
    eventSlug: string,
    payload: TopicWritePayload,
  ) =>
    apiFetch<DiscussionTopicDetail>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  eventTopic: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
  ) =>
    apiFetch<DiscussionTopicDetail>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/`,
    ),
  updateEventTopic: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
    payload: Partial<TopicWritePayload> & { locked?: boolean },
  ) =>
    apiFetch<DiscussionTopicDetail>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  deleteEventTopic: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
  ) =>
    apiFetch<void>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/`,
      { method: "DELETE" },
    ),
  addEventComment: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
    body: string,
    parent: number | null = null,
    attachment: File | null = null,
  ) => {
    if (attachment) {
      const fd = new FormData();
      fd.append("body", body);
      if (parent != null) fd.append("parent", String(parent));
      fd.append("attachment", attachment);
      return apiFetch<DiscussionComment>(
        `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/comments/`,
        { method: "POST", body: fd },
      );
    }
    return apiFetch<DiscussionComment>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/comments/`,
      { method: "POST", body: JSON.stringify({ body, parent }) },
    );
  },
  deleteEventComment: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
    commentId: number,
  ) =>
    apiFetch<void>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/comments/${commentId}/`,
      { method: "DELETE" },
    ),
  toggleWorkspaceLike: (slug: string, topicId: number, liked: boolean) =>
    apiFetch<TopicLikeResponse>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/like/`,
      { method: liked ? "POST" : "DELETE" },
    ),
  toggleEventLike: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
    liked: boolean,
  ) =>
    apiFetch<TopicLikeResponse>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/like/`,
      { method: liked ? "POST" : "DELETE" },
    ),
  toggleWorkspaceCommentLike: (
    slug: string,
    topicId: number,
    commentId: number,
    liked: boolean,
  ) =>
    apiFetch<CommentLikeResponse>(
      `/api/discussions/workspace/${slug}/topics/${topicId}/comments/${commentId}/like/`,
      { method: liked ? "POST" : "DELETE" },
    ),
  toggleEventCommentLike: (
    workspaceSlug: string,
    eventSlug: string,
    topicId: number,
    commentId: number,
    liked: boolean,
  ) =>
    apiFetch<CommentLikeResponse>(
      `/api/discussions/event/${workspaceSlug}/${eventSlug}/topics/${topicId}/comments/${commentId}/like/`,
      { method: liked ? "POST" : "DELETE" },
    ),
};

export const auth = {
  signup: (payload: {
    email: string;
    password: string;
    first_name: string;
    last_name: string;
    phone?: string;
  }) =>
    // Backend rozlišuje `code: "takeover"` (existující unverified user
    // z anon RSVP dostává heslo) vs `code: "created"` (nový účet).
    // Frontend použije `code` na správnou hlášku, `email` jako
    // fallback zobrazovaný adresátovi.
    apiFetch<{ detail: string; code: "takeover" | "created"; email: string }>(
      "/api/auth/signup/",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    ),
  verifyEmail: (token: string) =>
    // Backend teď po úspěšném verify uděla auto-login a vrátí User
    // payload (session cookie je set jako side effect). Frontend
    // /verify-email/[token] page pak přesměruje do dashboardu.
    apiFetch<User>("/api/auth/verify/", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  resendVerification: (email: string) =>
    apiFetch<{ detail: string }>("/api/auth/verify/resend/", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  login: (payload: { email: string; password: string }) =>
    apiFetch<User>("/api/auth/login/", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  logout: () =>
    apiFetch<{ detail: string }>("/api/auth/logout/", {
      method: "POST",
    }),
  me: () => apiFetch<User>("/api/auth/me/"),
  todo: () => apiFetch<TodoItem[]>("/api/auth/me/todo/"),
  getNotionIntegration: () =>
    apiFetch<{ connected: boolean }>(
      "/api/auth/me/integrations/notion/",
    ),
  setNotionIntegration: (token: string) =>
    apiFetch<{ connected: boolean }>(
      "/api/auth/me/integrations/notion/",
      { method: "PUT", body: JSON.stringify({ token }) },
    ),
  removeNotionIntegration: () =>
    apiFetch<{ connected: boolean }>(
      "/api/auth/me/integrations/notion/",
      { method: "DELETE" },
    ),
  getAnthropicIntegration: () =>
    apiFetch<{ connected: boolean }>(
      "/api/auth/me/integrations/anthropic/",
    ),
  setAnthropicIntegration: (token: string) =>
    apiFetch<{ connected: boolean }>(
      "/api/auth/me/integrations/anthropic/",
      { method: "PUT", body: JSON.stringify({ token }) },
    ),
  removeAnthropicIntegration: () =>
    apiFetch<{ connected: boolean }>(
      "/api/auth/me/integrations/anthropic/",
      { method: "DELETE" },
    ),
  listApiTokens: () =>
    apiFetch<APITokenInfo[]>("/api/auth/me/api-tokens/"),
  createApiToken: (label: string) =>
    apiFetch<APITokenCreated>("/api/auth/me/api-tokens/", {
      method: "POST",
      body: JSON.stringify({ label }),
    }),
  revokeApiToken: (id: number) =>
    apiFetch<void>(`/api/auth/me/api-tokens/${id}/`, { method: "DELETE" }),
  billingProfiles: () =>
    apiFetch<BillingProfile[]>("/api/auth/me/billing-profiles/"),
  createBillingProfile: (payload: BillingProfileWritePayload) =>
    apiFetch<BillingProfile>("/api/auth/me/billing-profiles/", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateBillingProfile: (
    id: number,
    payload: Partial<BillingProfileWritePayload>,
  ) =>
    apiFetch<BillingProfile>(`/api/auth/me/billing-profiles/${id}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteBillingProfile: (id: number) =>
    apiFetch<void>(`/api/auth/me/billing-profiles/${id}/`, {
      method: "DELETE",
    }),
  updateMe: (patch: Partial<User>) =>
    apiFetch<User>("/api/auth/me/", {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  uploadAvatar: async (file: File) => {
    const fd = new FormData();
    fd.append("avatar", file);
    return apiFetch<User>("/api/auth/me/avatar/", {
      method: "POST",
      body: fd,
    });
  },
  deleteAvatar: () =>
    apiFetch<User>("/api/auth/me/avatar/", { method: "DELETE" }),
  userProfile: (userKey: string | number) =>
    apiFetch<UserPublicProfile>(`/api/auth/users/${userKey}/profile/`),
  /** Global user picker — hledá napříč všemi olaf uživateli. Min 2
   *  chars, auth-only, rate-limited na 60/min. Order: exact-email
   *  match → shared-workspace people → ostatní. */
  searchUsers: (q: string) => {
    const encoded = encodeURIComponent(q);
    return apiFetch<UserSearchResult[]>(
      `/api/auth/users/search/?q=${encoded}`,
    );
  },
  requestPasswordReset: (email: string) =>
    apiFetch<{ detail: string }>("/api/auth/password/reset/request/", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  confirmPasswordReset: (token: string, password: string) =>
    apiFetch<{ detail: string }>("/api/auth/password/reset/confirm/", {
      method: "POST",
      body: JSON.stringify({ token, password }),
    }),
};

// ===========================================================================
// Gear lists
// ===========================================================================

export interface GearItem {
  id: number;
  name: string;
  weight_g: number | null;
  url: string;
  /** URL with the user's affiliate params applied for matching domains.
   *  Fall back to `url` when no partner matches. Always use this for
   *  outbound clicks. */
  display_url: string;
  /** Category as a name (resolved from FK with legacy-string fallback). */
  category: string;
  /** Canonical FK to GearCategory. Null when the item is uncategorised. */
  category_id: number | null;
  note: string;
  created_at: string;
  updated_at: string;
}

export interface AffiliatePartner {
  domain: string;
  params: Record<string, string>;
}

export interface GearListEntry {
  id: number;
  item: GearItem;
  quantity: number;
  sort_order: number;
  note: string;
  /** Outbound click count — owner-only, 0 on public payloads. */
  click_count?: number;
}

export type GearListVisibility = "private" | "unlisted" | "public";

export interface GearList {
  id: number;
  name: string;
  description: string;
  entries: GearListEntry[];
  item_count: number;
  total_weight_g: number;
  slug: string;
  visibility: GearListVisibility;
  created_at: string;
  updated_at: string;
}

export interface PublicGearList {
  name: string;
  description: string;
  slug: string;
  entries: GearListEntry[];
  item_count: number;
  total_weight_g: number;
  owner_name: string;
  created_at: string;
  updated_at: string;
}

export interface RecommendedGearListEntry {
  id: number;
  name: string;
  category: string;
  quantity: number;
}

export interface RecommendedGearList {
  id: number;
  name: string;
  slug: string;
  entries: RecommendedGearListEntry[];
}

export interface GearItemWritePayload {
  name?: string;
  weight_g?: number | null;
  url?: string;
  /** Preferred: FK id of a GearCategory owned by the caller. */
  category_id?: number | null;
  /** Legacy free-text fallback; backend auto-creates the category. */
  category?: string;
  note?: string;
}

export interface GearCategory {
  id: number;
  name: string;
  sort_order: number;
  created_at: string;
}

export const gear = {
  listItems: () => apiFetch<GearItem[]>("/api/gear/items/"),
  createItem: (payload: GearItemWritePayload) =>
    apiFetch<GearItem>("/api/gear/items/", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateItem: (id: number, payload: GearItemWritePayload) =>
    apiFetch<GearItem>(`/api/gear/items/${id}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteItem: (id: number) =>
    apiFetch<void>(`/api/gear/items/${id}/`, { method: "DELETE" }),

  listLists: () => apiFetch<GearList[]>("/api/gear/lists/"),
  createList: (name: string, description?: string) =>
    apiFetch<GearList>("/api/gear/lists/", {
      method: "POST",
      body: JSON.stringify({ name, description: description ?? "" }),
    }),
  updateList: (
    id: number,
    payload: {
      name?: string;
      description?: string;
      visibility?: GearListVisibility;
    },
  ) =>
    apiFetch<GearList>(`/api/gear/lists/${id}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteList: (id: number) =>
    apiFetch<void>(`/api/gear/lists/${id}/`, { method: "DELETE" }),
  getList: (id: number) => apiFetch<GearList>(`/api/gear/lists/${id}/`),
  addItemToList: (listId: number, itemId: number, quantity = 1) =>
    apiFetch<GearListEntry>(`/api/gear/lists/${listId}/items/`, {
      method: "POST",
      body: JSON.stringify({ item_id: itemId, quantity }),
    }),
  updateListEntry: (
    listId: number,
    entryId: number,
    payload: { quantity?: number; note?: string; sort_order?: number },
  ) =>
    apiFetch<GearListEntry>(
      `/api/gear/lists/${listId}/items/${entryId}/`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  removeListEntry: (listId: number, entryId: number) =>
    apiFetch<void>(`/api/gear/lists/${listId}/items/${entryId}/`, {
      method: "DELETE",
    }),
  listCategories: () =>
    apiFetch<GearCategory[]>("/api/gear/categories/"),
  createCategory: (name: string) =>
    apiFetch<GearCategory>("/api/gear/categories/", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),
  updateCategory: (
    id: number,
    payload: { name?: string; sort_order?: number },
  ) =>
    apiFetch<GearCategory>(`/api/gear/categories/${id}/`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteCategory: (id: number) =>
    apiFetch<void>(`/api/gear/categories/${id}/`, { method: "DELETE" }),
  importCsv: async (file: File): Promise<GearImportResult> => {
    const form = new FormData();
    form.append("file", file);
    return apiFetch<GearImportResult>("/api/gear/import_csv/", {
      method: "POST",
      // Let the browser set the multipart boundary header.
      body: form,
    });
  },
};

export interface GearImportResult {
  rows: number;
  items_created: number;
  items_backfilled: number;
  lists_total: number;
  edges_created: number;
}

// ---------------------------------------------------------------------------
// Notifications (bell feed)
// ---------------------------------------------------------------------------

export interface NotificationItem {
  id: number;
  kind: string;
  title: string;
  body: string;
  link: string;
  payload: Record<string, unknown>;
  read_at: string | null;
  is_read: boolean;
  created_at: string;
}

export const notifications = {
  list: (params: { unreadOnly?: boolean; limit?: number } = {}) => {
    const qs = new URLSearchParams();
    if (params.unreadOnly) qs.set("unread_only", "1");
    if (params.limit) qs.set("limit", String(params.limit));
    const suffix = qs.toString() ? `?${qs}` : "";
    return apiFetch<NotificationItem[]>(`/api/notifications/${suffix}`);
  },
  count: () =>
    apiFetch<{ unread: number }>("/api/notifications/count/"),
  markRead: (id: number) =>
    apiFetch<NotificationItem>(`/api/notifications/${id}/read/`, {
      method: "POST",
    }),
  markAllRead: () =>
    apiFetch<{ flipped: number }>("/api/notifications/read-all/", {
      method: "POST",
    }),
};

export interface AuditEntry {
  id: number;
  action: string;
  summary: string;
  target_type: string;
  target_id: string;
  payload: Record<string, unknown>;
  created_at: string;
  actor: { id: number; full_name: string; email: string } | null;
}

export interface AuditListResponse {
  total: number;
  page: number;
  page_size: number;
  results: AuditEntry[];
}

export const audit = {
  list: (params: {
    workspace: string;
    action?: string;
    target_type?: string;
    target_id?: string;
    after?: string;
    before?: string;
    q?: string;
    page?: number;
    page_size?: number;
  }) => {
    const qs = new URLSearchParams();
    qs.set("workspace", params.workspace);
    if (params.action) qs.set("action", params.action);
    if (params.target_type) qs.set("target_type", params.target_type);
    if (params.target_id) qs.set("target_id", params.target_id);
    if (params.after) qs.set("after", params.after);
    if (params.before) qs.set("before", params.before);
    if (params.q) qs.set("q", params.q);
    if (params.page) qs.set("page", String(params.page));
    if (params.page_size) qs.set("page_size", String(params.page_size));
    return apiFetch<AuditListResponse>(`/api/audit/?${qs}`);
  },
};
