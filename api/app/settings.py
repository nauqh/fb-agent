"""Five tiers of configuration, deliberately kept apart.

  config/layout.yml   how the image looks - identical for every Page, never
                      per-page
  config/sources.yml  how wide a window material is drawn from
  prompts/*.txt       what the model is told - the product, edited constantly
  .env                secrets and model ids, which get retired upstream
  page rows           identity and publishing policy
  feed rows           which feeds a Page draws from - the one list an operator
                      edits from a screen rather than from a diff

Both yml files are parsed at import, so a bad value fails the boot rather than
the render. Prompts are read per call, so editing one needs no restart.

Neither yml file has a per-page section, and for different reasons. `layout.yml`
must never grow one: every Page renders the same Composed Image form.
`sources.yml` lost the one it had - the per-page thing in it was the feed list,
and that is `feed` rows now, because the beats do not overlap (the old system's
four brands were history, general facts, scripture and hot tubs, and hot tub
news is noise on a history grid) *and* because it is the one list that has to
change without a deploy.

What stays in code rather than moving here: vendor base URLs, query-parameter
sets, the User-Agent, and the fetch limits that bound a window. Changing any of
those means changing the code that parses the response, so exposing them would
offer an edit that cannot safely be made. The test is whether an operator could
change the value without touching code.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

API_DIR = Path(__file__).resolve().parent.parent
LAYOUT_PATH = API_DIR / "config" / "layout.yml"
SOURCES_PATH = API_DIR / "config" / "sources.yml"


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ImageLayout(Frozen):
    width: int
    height: int
    edge_margin_ratio: float


class PanelLayout(Frozen):
    ratio: float
    """Minimum share of image height. The panel grows to fit, up to max_ratio."""
    max_ratio: float
    color: str
    opacity: float
    fade_ratio: float = 0.2
    """Full overlay only: × image height → the fade from clear to the panel above it."""


class PaddingLayout(Frozen):
    left_px: int
    right_px: int
    top_px: int
    bottom_px: int


Align = Literal["left", "center", "right"]
"""The three SVG `text-anchor` positions have, and nothing else does.

Typed here rather than on `LayoutPatch`, because this model is the one thing
both a `layout.yml` edit and a PATCH pass through. As a bare `str` the route
stored `text_align: "sideways"` and answered 200: the write is validated by
building the `Layout` it would produce, so anything this model accepts is a
value the compositor is later handed.
"""


class TextLayout(Frozen):
    font_size_px: int
    line_height_ratio: float
    align: Align
    color: str
    uppercase: bool = False
    """Draw the panel in capitals. Applied by `image.text.cased`, at draw time.

    The one field here with a default, because it is the one that was added
    after there were callers: `layout.yml` always supplies it, but a test that
    builds a `TextLayout` by hand should not have to name it to keep meaning
    what it meant.
    """
    padding: PaddingLayout


Template = Literal["card", "full_overlay", "full_overlay_2", "photo", "quote"]
"""Which card form a Page draws.

`card` is the original: hero on top, panel below it, the two dividing the height
between them. `full_overlay` is the old app's Template 2 - the photograph fills
the card and the panel is laid over its bottom, which only reads as one picture
if the panel is translucent (`panel.opacity`). `photo` is a plain Facebook post
(client, 2026-10-03): the picture at its own shape and the logo, no panel even
when the draft has a hook - the form decides, so a stray hook cannot bring the
panel back. `quote` is the hook set as type on a dark ground, with no picture at
all (client, 2026-10-22) - see `image/quote.py`. `full_overlay_2` draws exactly
as `full_overlay` does; it exists so a Page can keep two tunings of it, each
with its own `page_layout` row (client, 2026-10-25).

Closed. `photo` adds no fields; a form that needed its own copy of the panel
settings would be a `template` table rather than a value, which is what the old
system had: `facebook_post_templates`, a row per page, every field doubled with
a `_full_overlay` twin. `quote` has a block of its own because it shares no
geometry with the panel: nothing in it is a second copy of a panel setting.
"""


class QuoteFont(Frozen):
    """One face for the quote card, in the three cuts it draws."""

    font_family: str
    font_path: str
    italic_path: str
    """Italic, for the attribution."""
    emphasis_path: str
    """Bold italic, for the highlight phrases. Same family as `font_path`, so
    resvg picks each cut by weight and style rather than by name."""


class QuoteLayout(QuoteFont):
    """The `quote` card. A Page overrides only its font (`page_layout.font`)."""

    background: str
    color: str
    """The quote, the rules, the marks, the attribution and the Page's name."""
    margin_ratio: float
    """× width → the left and right margin, and the floor above and below."""
    photo_margin_ratio: float
    """× width → the left and right margin when there is a photo."""
    photo_bottom_ratio: float
    """× width → the gap under the closing mark when there is a photo."""
    body_px: int
    line_height_ratio: float
    attribution_px: int
    name_px: int
    rule_px: int
    """The two horizontal rules' thickness."""
    mark_px: int
    """The quotation marks' type size. Their ink is about a third of it."""


QUOTE_FONTS: dict[str, QuoteFont] = {
    family: QuoteFont(
        font_family=family,
        font_path=f"assets/fonts/{file}-Regular.ttf",
        italic_path=f"assets/fonts/{file}-Italic.ttf",
        emphasis_path=f"assets/fonts/{file}-BoldItalic.ttf",
    )
    for family, file in (
        ("Nunito", "Nunito"),
        ("Tinos", "Tinos"),
        ("Lora", "Lora"),
        ("Playfair Display", "PlayfairDisplay"),
        ("Montserrat", "Montserrat"),
    )
}
"""The faces a quote card may pick. Text faces, unlike `FONTS`, which are all
bold display cuts. Nunito and Montserrat come from fontsource as instances cut
from a variable font, named "Nunito ExtraLight" and "Montserrat Thin"; their
name tables were rewritten to the plain family so resvg matches them."""


class BadgeLayout(Frozen):
    """The headline chip, bottom-left of a `full_overlay` card.

    Never drawn on a `card` - the old app made it a Template 2 feature and it is
    one: on a card the panel already starts where the badge would sit.

    Its *label* is not here. Style is layout, and the word is the Page's
    (`page.badge_text`), because "NEWS" on a history page is wrong in a way no
    layout value can be.
    """

    color: str
    text_color: str
    font_size_px: int
    radius_px: int
    padding_x_px: int
    padding_y_px: int
    gap_ratio: float
    """× image height → the gap between the badge and the top of the panel."""


class HighlightLayout(Frozen):
    color: str


class WatermarkLayout(Frozen):
    max_px: int
    top_ratio: float


class PortraitLayout(Frozen):
    size_px: int
    min_px: int
    max_width_ratio: float
    ring_pad_px: int
    border_width_px: int
    border_color: str

    def clamp(self, size_px: int | None, image_width: int) -> int:
        """The diameter actually drawn. `None` means the default.

        Both ends matter: below `min_px` the disc is a smudge, and above
        `max_width_ratio` it stops being an inset and starts being the picture.
        Applied on write *and* on draw, because a row can predate a change to
        either bound.
        """
        return round(
            min(
                image_width * self.max_width_ratio,
                max(self.min_px, self.size_px if size_px is None else size_px),
            )
        )

    def ring_pad(self, border_width_px: int | None = None) -> int:
        """Canvas padding on each side of the disc, in px.

        The ring is a stroke *centred on the circle edge*, so exactly half of it
        falls outside the disc and the canvas has to be that much larger or the
        outer half is clipped away.

        `ring_pad_px` alone was enough only while the border was the file's 2px:
        1px of overhang against 3px of pad. The border is a setting now - per
        Page, and per draft over that, up to the old app's 48px - and at that
        width the overhang is 24px, so a constant pad would silently shave the
        ring down to a thin arc. Derived, so no combination of the two can
        produce a clipped ring.

        `ring_pad_px` stays as the floor rather than being replaced by the
        derivation: it is also what keeps the antialiased edge of a *border-less*
        disc off the canvas boundary.
        """
        border = self.border_width_px if border_width_px is None else border_width_px
        return max(self.ring_pad_px, -(-border // 2))

    def ring_size(
        self, size_px: int | None, image_width: int, border_width_px: int | None = None
    ) -> int:
        """The drawn size: disc plus the padding the stroke needs on each side."""
        return self.clamp(size_px, image_width) + self.ring_pad(border_width_px) * 2


class FontLayout(Frozen):
    family: str
    weight: str
    """`family` must match the TTF's name table, not the file name. resvg
    substitutes a serif face silently when it does not - "Arial Bold" renders,
    it just does not render Arial. The file is family "Arial", subfamily "Bold",
    so it is selected as family + weight."""

    path: str


FONTS: dict[str, FontLayout] = {
    font.family: font
    for font in (
        FontLayout(family="Arial", weight="bold", path="assets/fonts/Arial-Bold.ttf"),
        FontLayout(family="Montserrat", weight="800", path="assets/fonts/Montserrat-ExtraBold.ttf"),
        FontLayout(family="Poppins", weight="bold", path="assets/fonts/Poppins-Bold.ttf"),
        FontLayout(family="Oswald", weight="bold", path="assets/fonts/Oswald-Bold.ttf"),
        FontLayout(family="Anton", weight="normal", path="assets/fonts/Anton-Regular.ttf"),
        FontLayout(
            family="Playfair Display", weight="bold", path="assets/fonts/PlayfairDisplay-Bold.ttf"
        ),
    )
}
"""The faces a Page may pick, keyed by family - the value `page_layout.font` holds.

Static TTFs only. An instance cut from a variable font keeps the variable
font's name ("Montserrat Thin" for the ExtraBold), and resvg matches on it.
"""


class Layout(Frozen):
    template: Template
    image: ImageLayout
    panel: PanelLayout
    text: TextLayout
    highlight: HighlightLayout
    watermark: WatermarkLayout
    badge: BadgeLayout
    portrait: PortraitLayout
    font: FontLayout
    quote: QuoteLayout

    @property
    def font_file(self) -> Path:
        return API_DIR / self.font.path


@lru_cache(maxsize=1)
def get_layout() -> Layout:
    with LAYOUT_PATH.open(encoding="utf-8") as handle:
        return Layout.model_validate(yaml.safe_load(handle))


class RssConfig(Frozen):
    since_days: int


class CompetitorsConfig(Frozen):
    lookback_days: int
    grid_limit: int
    stale_after_hours: int


class Sources(Frozen):
    """The two windows a grid is built inside. Both global, neither per-page.

    `feeds` used to be the third field here, a `dict[str, list[Feed]]` keyed by
    `page.name`, and it is a `feed` table now - see models.py. It moved because
    it is the one part of this file an operator has to be able to change without
    a deploy, and this API runs from a container image: a write to
    `config/sources.yml` lasts until the next deploy and disagrees with the
    committed copy until then.

    The windows stayed. They are not per-page (sources.yml records the
    measurement that settled it) and nothing about them wants a form, so they
    are still config in the sense this module means: an operator could change
    the value without touching code, and it is edited where a diff can be read.
    """

    rss: RssConfig
    competitors: CompetitorsConfig


@lru_cache(maxsize=1)
def get_sources() -> Sources:
    with SOURCES_PATH.open(encoding="utf-8") as handle:
        return Sources.model_validate(yaml.safe_load(handle))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # `.env` first, then `.env.local` over it - a later file wins, and a
        # variable set in the shell still outranks both. `.env.local` is the
        # local-database switch (README, "A local database"): gitignored,
        # absent on Railway, and never read by `scripts/seed_local.py`, whose
        # source has to stay the real database in `.env`.
        env_file=(API_DIR.parent / ".env", API_DIR.parent / ".env.local"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = ""
    """SQLAlchemy URL. Supabase Postgres - there is no local file any more.

    Required, with no default, and that is the point: `database_path` used to
    default to `api/fb_agent.db`, so a misconfigured deploy came up *working*
    against an empty database it had just created, seeded nothing, and showed
    empty screens with no error. A blank value now fails the same way a missing
    API key does, by name, on `/health`.

    Use the **session** pooler, port 5432:

        postgresql+psycopg://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres

    Not the transaction pooler on 6543 - it does not support prepared
    statements, which psycopg uses by default, and the failure is intermittent
    rather than immediate. Not the direct `db.<ref>.supabase.co` host either:
    Supabase serves that over IPv6 only on projects of this age, and Railway
    egress is IPv4, so it fails to resolve from where this actually runs.
    """

    sql_echo: bool = False
    timezone: str = "Asia/Ho_Chi_Minh"
    log_level: str = "INFO"
    """Loguru verbosity. DEBUG turns on SQL echo and module trace spans."""

    generate_concurrency: int = 3
    """Drafts written in parallel inside one run.

    Each draft is wall time spent waiting on the writer and image models, and
    waiting overlaps. The bound is the vendors' rate limits, not the CPU: three
    concurrent Gemini call chains is what the account comfortably allows - raise
    via GENERATE_CONCURRENCY only if a run of 429s says otherwise. One worker
    equals the old sequential behaviour.
    """

    @property
    def database_summary(self) -> str:
        """Host and database name, never the password.

        `/health` reported `database_path` verbatim, which was harmless while it
        was a filename. A URL with credentials in it is not, and the endpoint is
        unauthenticated.
        """
        if not self.database_url:
            return ""
        _, _, tail = self.database_url.rpartition("@")
        return tail or "(malformed)"

    gemini_api_key: str = ""
    gemini_text_model: str = "gemini-3.5-flash"
    """Verified against the key before being set, which is the only way to know.

    `gemini-2.5-flash` was the default here for exactly one session and answered
    404 *"no longer available to new users"* - the third pinned id to rot in this
    repo, after `gemini-2.0-flash` and a retired image model. It was still listed
    by `models.list()` while 404ing on use, so the catalogue is not evidence; a
    real call is.

    This is a pinned version and will rot the same way eventually. When it does,
    `gemini-flash-latest` is the alias to fall back to - Google repoints it, so
    it cannot expire on somebody else's schedule.
    """
    gemini_text_fallback_models: str = "gemini-3.6-flash"
    """Comma-separated, tried in order when the configured model answers 503/429.

    Was empty, so a 503 on `gemini-3.5-flash` - Google's *"currently experiencing
    high demand"* - ended the run with nothing left to try, and the operator got
    a failed Rewrite on a button that had worked all week.

    Measured with real calls on 2026-08-14, not `models.list()`:
    `gemini-3.6-flash` completed a full structured rewrite; `gemini-3.5-flash`
    and `gemini-3.7-flash` were 503; `gemini-2.5-flash`/`-pro` were 404. The
    alias `gemini-flash-latest` answered a ping and then 503'd on a real rewrite
    in the same minute - it points at a busy model, so it is no answer to a 503.
    """
    gemini_image_model: str = "gemini-3.1-flash-image"
    gemini_image_fallback_models: str = ""
    """Comma-separated, tried in order after the configured model. Empty disables.

    Env rather than code because these **will** rot, and unlike the text chain
    there is no alias to hide behind. The writer can end on `gemini-flash-latest`,
    which Google repoints; there is no `-latest` for an image model, so every
    link here is a pinned version that expires on somebody else's schedule. The
    old repo already shipped `fix(gemini): replace retired image fallback model`
    once - see design.md on why model ids are deployment config.

    `gemini-3.1-flash-image` since 2026-10-05, at the client's request. It
    replaced `gemini-2.5-flash-image`, which the brand's heroes shipped on
    until then. Verified with a real hero call, not the model list.
    """

    api_key: str = ""
    """The shared secret every request must carry in `X-API-Key`. See main.py.

    Blank denies everything except `/health` rather than allowing everything.
    That direction is the entire point: the API sat on a public Railway domain
    with no authentication at all, and a misconfigured deploy that comes up
    *open* looks exactly like a working one until someone finds it.

    Not user login. One operator (ADR-0002), and the browser never holds this -
    `next.config.ts` proxies `/api/*` on the Next server, so the key lives in
    that server's environment and is added on the way through.
    """

    metricool_api_token: str = ""
    metricool_user_id: str = ""

    metricool_publish_as_draft: bool = True
    """Push to Metricool's planner as a draft rather than a queued post.

    On by default, and it should stay on until a real push has been watched
    through end to end. The difference between the two values is the difference
    between a row in a planner and a post on a page with an audience - there is
    no dry run for the second one, and no undo that happens before people see it.
    """

    wordpress_page_id: int | None = None
    """The one Page whose RSS auto-drafts also write a website article.

    An id rather than a Page column: version 1 is one Page and one site, and a
    setting nobody edits from a screen does not need one (website articles PRD).
    """

    @field_validator("wordpress_page_id", mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        # `WORDPRESS_PAGE_ID=` as `.env.example` ships it, not a crash at boot.
        return None if value == "" else value

    wordpress_url: str = ""
    """The site root, e.g. https://thehouseofcommonsense.co.uk."""
    wordpress_user: str = ""
    wordpress_app_password: str = ""
    """A WordPress Application Password, not the admin login. WordPress offers
    one only once the site is on HTTPS."""

    supabase_url: str = ""
    supabase_service_key: str = ""
    supabase_bucket: str = "fb-agent-media"
    """Where a composite goes so that Metricool can fetch it.

    **Not a MediaStore.** Heroes, insets and working composites stay on local
    disk; exactly one JPEG per publish is uploaded here, because that is the only
    file anything outside this machine ever needs to read. Measured before
    choosing: a composite is 1.21MB as PNG and 0.27MB as JPEG, so publishing
    twice a day costs ~16MB a month against a 1GB free tier.

    The bucket must be **public**. A signed URL would expire, and Metricool does
    not take its own copy - verified against the live API, which echoed both a
    JPEG and a PNG back unchanged rather than re-hosting them, contradicting
    their own documentation. Facebook fetches the URL when the post goes out, so
    it has to still resolve then.
    """
    supabase_youtube_bucket: str = "youtube-media"
    """Where processed videos and uploaded CTA clips go. Its own bucket, and
    public for the same reason `supabase_bucket` is - Metricool stores the
    *URL* and YouTube/Instagram fetch the file when the post is due, so a
    signed URL would expire first (the old app's images died exactly that way).
    Must accept `video/mp4`; see `supabase/buckets.sql`."""

    youtube_api_key: str = ""
    """Switches the channel Shorts picker from yt-dlp to the official Data API.
    Unset, the picker lists via yt-dlp flat-playlist (no key, no quota, no
    thumbnails). Set, it resolves handles and filters ≤180s properly."""
    ytdlp_cookies_file: str = ""
    """A Netscape browser export on disk. Obligatory on a server: datacenter
    IPs hit YouTube's bot-check without it. The worker never writes this file
    (the old tool's work-copy discipline becomes moot when you do not hand
    yt-dlp a file to overwrite)."""
    ytdlp_cookies_b64: str = ""
    """The same export, base64-encoded, for hosts with no persistent disk.

    Railway's filesystem is rebuilt on every deploy, so a cookies file copied
    into the container once is gone the next time it ships - which is how
    production ended up downloading anonymously from a datacenter IP and
    reporting it as an expired session. A variable survives the deploy; the
    file it decodes to does not have to.

    `ytdlp_cookies_file` still wins when it points at a file that exists, so a
    laptop keeps using its own export and nothing here changes locally."""
    ytdlp_proxy_url: str = ""
    """Residential egress, when the datacenter IP is blocked even with cookies.
    An opt-in env var, exactly as the old VPS ran it."""
    ytdlp_pot_server_url: str = ""
    """Where the bgutil PO token server answers, e.g. http://127.0.0.1:4416
    when it runs beside the API in the same container.

    A PO token is YouTube's proof of origin for a player client; the mweb /
    android / ios clients of the rotation now skip every GVS format without
    one, so those fallbacks are armed but hollow. The bgutil-ytdlp-pot-provider
    plugin (in pyproject) fetches tokens from this server automatically -
    no rotation code consults it directly.

    The token is bound to the IP it was generated from. The plugin forwards
    `ytdlp_proxy_url` to the server for token generation, so behind a proxy the
    two egresses agree; without one the server must share the API's own IP,
    which is why it belongs on the same host. Unreachable server degrades to a
    tokenless download with a warning - the same behavior as unset."""
    ffmpeg_path: str = ""
    """Explicit ffmpeg binary location. Normally found on PATH; this exists so
    a winget install that a fresh shell has not seen on PATH is available
    without editing the environment."""
    youtube_enabled: bool = True
    """The production image disables the entire Shorts tool, including routes."""

    youtube_worker_enabled: bool = True
    """Off in tests (conftest autouse fixture sets it false) so the worker
    thread never runs against the throwaway database. On in production - a
    single Railway replica is the deploy shape the single-writer code assumes."""

    media_purge_enabled: bool = True
    """Off in tests (same conftest fixture as the youtube worker) so the purge
    thread never deletes anything while the suite runs. On in production: it
    cuts the bucket to the current month and one before, so egress stops
    accruing on months nobody serves anymore."""


    unsplash_access_key: str = ""
    """Unsplash, for the Pages whose inset search is set to it (`image.inset`).
    The Access Key only: the Secret Key is for acting as an Unsplash user over
    OAuth, which this app never does. Blank makes Find with AI on those Pages
    answer that it is not configured - not in `missing_secrets`, like the key
    below, because a Page set to Google never needs it."""

    serp_api_key: str = ""
    """Google Images for the circular inset, through SerpAPI (`image.inset`).
    Comma-separated for more than one account: a search moves to the next key
    when one is spent. Blank makes Find with AI answer that it is not
    configured - deliberately not in `missing_secrets`, which /health reports."""

    x_bearer_token: str = ""

    @property
    def serp_api_keys(self) -> list[str]:
        return [key.strip() for key in self.serp_api_key.split(",") if key.strip()]

    @property
    def image_fallback_chain(self) -> tuple[str, ...]:
        """The configured model first, then the fallbacks. Never empty."""
        rest = (
            name.strip()
            for name in self.gemini_image_fallback_models.split(",")
            if name.strip() and name.strip() != self.gemini_image_model
        )
        return (self.gemini_image_model, *rest)

    @property
    def text_fallback_chain(self) -> tuple[str, ...]:
        """Same shape as `image_fallback_chain`, for the writer."""
        rest = (
            name.strip()
            for name in self.gemini_text_fallback_models.split(",")
            if name.strip() and name.strip() != self.gemini_text_model
        )
        return (self.gemini_text_model, *rest)

    def missing_secrets(self) -> list[str]:
        """Named, never valued. Reported by /health so a blank .env is obvious."""
        required = {
            "API_KEY": self.api_key,
            "DATABASE_URL": self.database_url,
            "GEMINI_API_KEY": self.gemini_api_key,
            "METRICOOL_API_TOKEN": self.metricool_api_token,
            "METRICOOL_USER_ID": self.metricool_user_id,
            "X_BEARER_TOKEN": self.x_bearer_token,
            "SUPABASE_URL": self.supabase_url,
            "SUPABASE_SERVICE_KEY": self.supabase_service_key,
        }
        return sorted(name for name, value in required.items() if not value)


settings = Settings()
layout = get_layout()
sources = get_sources()
