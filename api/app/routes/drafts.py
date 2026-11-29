"""Generate a run, then read and edit what it produced.

`POST /generate` returns ids immediately and fills the rows in the background;
the client polls `GET /drafts/{id}` until `status` leaves `generating`. The row
is the job record, which is why progress lives on it.
"""

import io
import re
from datetime import datetime, timedelta, timezone
from typing import Literal, get_args

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
)
from PIL import Image
from pydantic import BaseModel, Field
from sqlmodel import Session, col, func, select

from app import auto_draft, generate, media
from app.db import get_session
from app.image import hero, inset
from app.log import logger
from app.models import (
    AutoDraftRun,
    Draft,
    DraftStatus,
    Feed,
    Page,
    PageCompetitor,
    PromptTemplate,
    SourceItem,
    SourceItemBase,
    SourceKind,
)
from app.publish import metricool as publisher
from app.publish import wordpress
from app.settings import Template, layout, settings
from app.sources import web
from app.writer import agent as writer
from app.writer import validators

router = APIRouter(tags=["drafts"])


class GenerateRequest(BaseModel):
    """Source Items **by value**, which is what makes generate the only write.

    The Cart holds items rather than row ids, so nothing is stored until a run
    uses it. `generate.resolve_sources` decides which kinds may be authored by
    the client and which must already exist.
    """

    page_ids: list[int]
    sources: list[SourceItemBase] = []
    topic: str | None = None

    template: str | None = None
    """`card`, `full_overlay`, `photo` or `quote` for the drafts this run produces.
    Null takes the Page's, which is what a run that does not care should send."""

    prompt_template_id: int | None = None
    """The post style this run generates under, from the prompts screen's
    template library. Null writes with the Page's own prompts, unlayered."""

    no_image: bool = False
    """Produce text-only drafts: no hero, no card, nothing to composite.

    The one generate path that costs nothing at all, since `build_image` is
    skipped rather than failing."""

    hero_from_source: bool = False
    """Use each Source Item's own picture as the hero instead of buying one.

    Off by default, so the paid path stays the one you have to ask for - the
    same reasoning as `new_hero` on the rebuild route, in the opposite
    direction.
    """

    find_inset: bool = False
    """Have the AI find a picture for the circular inset. Ignored with `no_image`."""

    inset_source: Literal["google", "unsplash"] | None = None
    """Where that find searches, for this run. Null uses the Page's setting."""

    write_article: bool = False
    """Also write a website article from each source. Only on the
    Page in `WORDPRESS_PAGE_ID`; ignored everywhere else."""


@router.post("/generate", status_code=202)
def start_generate(
    request: GenerateRequest,
    background: BackgroundTasks,
    session: Session = Depends(get_session),
) -> list[int]:
    """202: accepted, not finished. One real draft took ~130s."""
    try:
        draft_ids = generate.start_run(
            session,
            request.page_ids,
            # Never the client's `body`: it is the full article the writer
            # trusts, so the server reads it (`generate.read_full_text`).
            [source.model_copy(update={"body": None}) for source in request.sources],
            request.topic,
            request.hero_from_source,
            request.template,
            request.no_image,
            request.prompt_template_id,
            request.find_inset,
            request.inset_source,
        )
    except generate.GenerateError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    background.add_task(generate.run_drafts, draft_ids, request.write_article)
    return draft_ids


class AutoGenerateRequest(BaseModel):
    """What the scheduled cron sends. See `app/auto_draft.py`.

    How many drafts, and from which sources, is each Page's own setting now.
    An older cron that still sends `target` has it ignored.
    """

    page_ids: list[int] | None = Field(default=None, min_length=1)
    """Narrow the run to these Pages. Null runs every Page with a source on."""

    hero_from_source: bool = False
    """Reuse the source's own picture instead of buying a hero.

    False matches the Generate button. It is the only variable cost in the run,
    so it is a field rather than a constant: the cron can flip it without a
    deploy."""


def _start_pages(
    session: Session,
    pages: list[Page],
    hero_from_source: bool,
    background: BackgroundTasks,
) -> list[int]:
    """Run each Page's switched-on sources and queue the writer once."""
    draft_ids: list[int] = []
    for page in pages:
        draft_ids += auto_draft.run_page(session, page, hero_from_source)

    if draft_ids:
        # No articles: not an official feature yet (client, 2026-10-12).
        background.add_task(generate.run_drafts, draft_ids)
    return draft_ids


@router.post("/generate/auto", status_code=202)
def start_auto_generate(
    request: AutoGenerateRequest,
    background: BackgroundTasks,
    session: Session = Depends(get_session),
) -> list[int]:
    """Run each Page's switched-on sources and queue the drafts. 202, like `/generate`.

    Every Page is resolved before any run starts. Resolving inside the loop
    would leave the Pages before a bad id with committed drafts and no writer
    queued for them, because `start_run` commits per call.

    This is the manual path: it runs the Pages it is given whether or not their
    configured time has come. The hourly cron uses `/generate/auto/due`.
    """
    if request.page_ids is None:
        pages = [
            page
            for page in session.exec(select(Page).order_by(col(Page.id))).all()
            if auto_draft.is_on(page)
        ]
    else:
        pages = []
        for page_id in dict.fromkeys(request.page_ids):
            page = session.get(Page, page_id)
            if page is None:
                raise HTTPException(status_code=404, detail=f"No page {page_id}")
            pages.append(page)

    return _start_pages(session, pages, request.hero_from_source, background)


class AutoGenerateDueRequest(BaseModel):
    """The hourly cron's body. It has no Page ids: the times decide."""

    hero_from_source: bool = False


@router.post("/generate/auto/due", status_code=202)
def start_due_auto_generate(
    request: AutoGenerateDueRequest,
    background: BackgroundTasks,
    session: Session = Depends(get_session),
) -> list[int]:
    """Run only the Pages whose configured time has passed. 202.

    Returns the Page ids that ran, not the draft ids: a due Page that found
    nothing is still evidence the schedule fired, and that is what the cron log
    and the monitor need to tell apart from a stopped workflow.

    A Page with no configured times is skipped. That is the manual-only state,
    not an error - Run now still works.
    """
    pages = auto_draft.due_pages(session)
    _start_pages(session, pages, request.hero_from_source, background)
    return [page.id for page in pages if page.id is not None]


class AutoDraftPage(BaseModel):
    """One Page's automation health, for the monitor screen."""

    page_id: int
    page_name: str
    avatar_url: str | None = None
    avatar_image_path: str | None = None
    """The Page's mark, so the table reads like Review's rather than as a list
    of names. Both fields, because `pageAvatar` picks between them."""

    available: int
    """Unused competitor posts left in the window, as at this read. Zero means
    the next run writes nothing for this Page."""

    assigned_competitors: int
    """Why `available` is zero, when it is. A Page with none ticked can never
    have candidates, and that is a Settings problem rather than a dry spell."""

    competitor_count: int | None = None
    rss_count: int | None = None
    """The Page's two switches, from Settings. Null is that source off."""

    feeds: int = 0
    rss_available: int | None = None
    """Feed items that still fit, as at the last RSS run. Not re-read here: that
    would fetch every feed and ask the model again on each poll."""

    last_run_at: datetime | None = None
    last_run_drafts: int | None = None
    last_run_note: str | None = None
    next_run_at: datetime | None = None
    """The next configured time, in UTC. Null means no automatic run is set."""


class AutoDraftStatus(BaseModel):
    pages: list[AutoDraftPage]
    runs: list[AutoDraftRun]
    """The last `days` of runs, most recent first, across every Page."""
    drafts: list[Draft]
    """What those runs made, so the log can say what became of each one."""


@router.get("/auto-drafts/status")
def auto_draft_status(
    days: int = Query(7, ge=1, le=30, description="How many days of runs to return"),
    session: Session = Depends(get_session),
) -> AutoDraftStatus:
    """What the automation did last, and which Pages are about to run dry.

    Every Page, not the selected one: the question this answers is "is anything
    wrong anywhere", which a per-Page scope cannot ask. Pages nobody automates
    are included deliberately - their `available` is what says whether they
    *could* be switched on in Settings.

    `available` is recomputed here rather than read from the last run's stored
    copy. The two answer different questions: the row records what was left at
    the time, this records what is left now, and the sync moves it in between.
    """
    pages = session.exec(select(Page).order_by(col(Page.name))).all()

    since = datetime.now(timezone.utc) - timedelta(days=days)
    runs = session.exec(
        select(AutoDraftRun)
        .where(col(AutoDraftRun.created_at) >= since)
        .order_by(col(AutoDraftRun.created_at).desc())
    ).all()

    # Read outside the window: a Page quiet for a week has still run before.
    newest = (
        select(func.max(col(AutoDraftRun.id)))
        .group_by(col(AutoDraftRun.page_id), col(AutoDraftRun.source))
    )
    latest: dict[tuple[int, str], AutoDraftRun] = {
        (run.page_id, run.source): run
        for run in session.exec(
            select(AutoDraftRun).where(col(AutoDraftRun.id).in_(newest))
        ).all()
    }

    out = []
    for page in pages:
        if page.id is None:
            continue
        last_competitor = latest.get((page.id, SourceKind.COMPETITOR_POST))
        last_rss = latest.get((page.id, SourceKind.RSS))
        lasts = [run for run in (last_competitor, last_rss) if run is not None]
        last = max(lasts, key=lambda run: run.created_at) if lasts else None
        assigned = session.exec(
            select(func.count(col(PageCompetitor.id))).where(
                PageCompetitor.page_id == page.id
            )
        ).one()
        feeds = session.exec(
            select(func.count(col(Feed.id))).where(Feed.page_id == page.id)
        ).one()
        out.append(
            AutoDraftPage(
                page_id=page.id,
                page_name=page.name,
                avatar_url=page.avatar_url,
                avatar_image_path=page.avatar_image_path,
                available=auto_draft.available(session, page),
                assigned_competitors=assigned,
                competitor_count=page.auto_draft_competitor_count,
                rss_count=page.auto_draft_rss_count,
                feeds=feeds,
                rss_available=last_rss.available if last_rss else None,
                last_run_at=last.created_at if last else None,
                last_run_drafts=sum(run.drafts_created for run in lasts) if last else None,
                last_run_note=last.note if last else None,
                next_run_at=auto_draft.next_run_at(session, page),
            )
        )

    drafts = session.exec(
        select(Draft)
        .where(col(Draft.auto_draft_run_id).in_([run.id for run in runs]))
        .order_by(col(Draft.id))
    ).all()

    return AutoDraftStatus(pages=out, runs=list(runs), drafts=list(drafts))


MAX_HERO_BYTES = 16 * 1024 * 1024
"""Same bound as a fetched feed image, and for the same reason: read into memory."""


@router.post("/drafts/manual", status_code=201)
async def create_manual_draft(
    page_id: int = Form(...),
    hook: str = Form(""),
    caption: str = Form(""),
    first_comment: str = Form(""),
    highlight_phrases: list[str] = Form(
        [], description="Gold phrases, each a verbatim substring of the hook."
    ),
    find_inset: bool = Form(
        False, description="Have the AI find a picture for the inset from this text."
    ),
    inset_source: Literal["google", "unsplash"] | None = Form(
        None, description="Where that find searches. Omitted uses the Page's setting."
    ),
    file: UploadFile | None = File(
        None, description="Optional. Becomes the hero the card is drawn around."
    ),
    template: Template | None = Form(
        None, description="The card form. On `quote` the picture is optional."
    ),
    attribution: str = Form("", description="Quote card only: who said it."),
    quote_marks: bool = Form(True, description="Quote card only: draw the quotation marks."),
    text_size_px: int | None = Form(None, description="Omitted takes the Page's size."),
    session: Session = Depends(get_session),
) -> Draft:
    """A draft the operator wrote. No model call, unless it asks for an inset.

    The old app's second generate mode - "Create a draft for {page} without
    calling Gemini" (`generate-panel.tsx:474`) - restored at the client's
    request. It is the whole of what their Manual page was.

    **Not a generate run.** There is no writer, no `image_prompt`, no retry
    ladder and no background task, so this returns a finished row rather than
    `202` and an id to poll. Nothing here can be slow except the upload.

    The picture becomes the **hero**, not the post. It is stored exactly as a
    generated one would be and `build_image` draws the same card around it -
    the panel, the hook, the watermark, this Page's layout. Publishing an
    upload untouched would bypass the entire card system, which is the thing
    this app is for.

    An image is optional, as it was in the old app. Without one there is no
    composite and the row says so in `warnings`; the operator can still edit the
    text and buy a hero from the review drawer, which is the same position a
    draft whose image generation failed ends up in.

    Rules are **not** enforced here. `validators.check` is the writer correcting
    itself, and a human who types a 70-word hook has decided to; the same
    warnings the review screen already renders are recorded instead, so nothing
    is hidden and nothing is refused.
    """
    page = session.get(Page, page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {page_id}")
    if not (hook.strip() or caption.strip() or first_comment.strip()):
        raise HTTPException(
            status_code=422,
            detail="A manual draft needs at least a hook, a caption or a first comment.",
        )

    draft = Draft(
        page_id=page_id,
        status=DraftStatus.REVIEW,
        hook=hook.strip() or None,
        caption=caption.strip() or None,
        first_comment=first_comment.strip() or None,
        highlight_phrases=[p for p in highlight_phrases if p and p in hook],
        template=template,
        attribution=attribution.strip() or None,
        quote_marks=quote_marks,
        text_size_px=None
        if text_size_px is None
        else min(MAX_TEXT_PX, max(MIN_TEXT_PX, text_size_px)),
        progress_step="written by hand",
        progress_pct=100,
    )
    session.add(draft)
    session.commit()
    session.refresh(draft)

    warnings = validators.check(
        hook.strip(),
        caption.strip(),
        first_comment.strip(),
        validators.Limits.for_page(page),
    )

    quote = generate.is_quote(session, draft)
    if find_inset and not quote:
        # Before the card is drawn, so it composites the circle in one pass.
        # Read from the operator's own text; there is no writer to name a subject.
        warnings += generate.find_inset(draft, source=inset_source or page.inset_source)

    if file is not None and file.filename:
        data = await file.read(MAX_HERO_BYTES + 1)
        if len(data) > MAX_HERO_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"That image is over {MAX_HERO_BYTES // (1024 * 1024)}MB.",
            )
        try:
            picture = Image.open(io.BytesIO(data))
            picture.load()
        except Exception as error:
            raise HTTPException(
                status_code=422,
                detail=f"That file is not an image Pillow can read ({error}).",
            ) from error

        generate.store_image(draft, "hero_image_path", data, "hero")
        # Reuses the generate path wholesale, so a hand-written card and a
        # generated one cannot drift apart in how they are drawn.
        warnings += generate.build_image(session, draft, page)
    elif quote:
        # The whole card is drawn from the hook; a photo is optional.
        warnings += generate.build_image(session, draft, page)
    else:
        warnings.append(
            f"{generate.IMAGE_WARNING}no image was uploaded, so there is no card "
            "to publish yet."
        )

    draft.warnings = warnings
    logger.bind(
        draft_id=draft.id,
        page=page.name,
        source="manual",
        hero="upload" if draft.hero_image_path else "none",
        inset_query=draft.inset_subject if find_inset else None,
        warnings=len(warnings),
    ).info("Created 1 manual post for {} (draft {})", page.name, draft.id)
    return _save(session, draft)


@router.get("/drafts")
def list_drafts(
    status: DraftStatus | None = Query(None),
    page_id: int | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> list[Draft]:
    query = select(Draft)
    if status is not None:
        query = query.where(Draft.status == status)
    if page_id is not None:
        query = query.where(Draft.page_id == page_id)
    # Newest `limit` rows, not every row ever. The queue paginates client-side
    # and re-polls the whole filtered list every 2s while anything is
    # generating, so unbounded meant the poll grew a megabyte at a time,
    # forever - only rejected and failed drafts are ever pruned
    # (`media.prune_drafts`). A hundred is about two weeks of a Page's
    # drafts, and 500 made each read ~1.4MB of Supabase egress (2026-11-29);
    # beyond it the oldest fall off the *queue*, not out of existence:
    # each is still addressable by id, and Metricool holds what it published.
    return list(
        session.exec(query.order_by(Draft.created_at.desc()).limit(limit)).all()
    )  # type: ignore[union-attr]


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail=f"No draft {draft_id}")
    return draft


class DraftEdit(BaseModel):
    """The written fields only. Status moves through its own routes.

    `image_prompt` is here because it is the only lever on a hero the model
    refused - the writer produced it, so the operator has to be able to correct
    it before paying for another generation.
    """

    hook: str | None = None
    caption: str | None = None
    first_comment: str | None = None
    highlight_phrases: list[str] | None = None
    article_title: str | None = None
    article_html: str | None = None
    article_category_id: int | None = None
    article_image_caption: str | None = None
    image_prompt: str | None = None
    hero_x_ratio: float | None = None
    hero_y_ratio: float | None = None
    hero_zoom: float | None = None
    text_size_px: int | None = None
    inset_size_px: int | None = None
    inset_x_ratio: float | None = None
    inset_y_ratio: float | None = None
    inset_border_width_px: int | None = None
    inset_border_color: str | None = None
    template: str | None = None
    quote_marks: bool | None = None
    attribution: str | None = None


# The Settings slider's range (`layout-editor.tsx`).
MIN_TEXT_PX = 20
MAX_TEXT_PX = 72

DRAWN_FIELDS = (
    "hook",
    "highlight_phrases",
    "quote_marks",
    "attribution",
    "hero_x_ratio",
    "hero_y_ratio",
    "hero_zoom",
    "text_size_px",
    "inset_size_px",
    "inset_x_ratio",
    "inset_y_ratio",
    "inset_border_width_px",
    "inset_border_color",
    "template",
)
"""The only edits that change the picture. Caption and body are not on it."""


@router.patch("/drafts/{draft_id}")
def update_draft(
    draft_id: int,
    edit: DraftEdit,
    session: Session = Depends(get_session),
) -> Draft:
    """Save, and redraw the composite if the saved text is on it.

    Recompositing used to be a button the operator pressed after saving, which
    made "the row" and "the picture" two things that could disagree - and they
    disagreed by default, because the obvious thing to do after editing is to
    save and move on. Doing it here means the stored PNG always matches the
    stored text, whatever client did the saving.

    Free, so there is nothing to weigh: the hero is reused and only the panel is
    redrawn. Buying a *new* hero stays an explicit request.

    **A draft already in Metricool may still be edited here**, which is what the
    client asked for (D6): in the old tool they could fix a typo without opening
    the planner, and freezing the row took that away. The edit is pushed to
    Metricool in the same request, so the row and the post never disagree.

    Only the text, though. `DRAWN_FIELDS` are refused while a draft is
    scheduled, because changing one redraws the composite and `build_image`
    deletes the file it supersedes - the picture Metricool is holding a link to.
    Caption and first comment are not on the image, so they are free of that.
    """
    draft = _require(session, draft_id)
    scheduled = _in_metricool(draft)
    if not scheduled:
        _editable(session, draft_id)

    changes = edit.model_dump(exclude_unset=True)
    redraw = any(
        field in changes and changes[field] != getattr(draft, field)
        for field in DRAWN_FIELDS
    )
    if draft.article_url and any(
        field in changes and changes[field] != getattr(draft, field)
        for field in (
            "article_title", "article_html", "article_category_id", "article_image_caption"
        )
    ):
        raise HTTPException(
            status_code=409,
            detail=f"The article is already live at {draft.article_url}. Edit it in WordPress.",
        )
    if scheduled and redraw:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Draft {draft_id} is in Metricool as post {draft.metricool_post_id}. "
                "Its caption and first comment can still be edited, but anything "
                "drawn on the image cannot - remove it from Metricool first."
            ),
        )

    # Clamped where the edit lands, not only where it is drawn: the row is read
    # back into a slider and a drag handle, and a value they would never render
    # is a control that lies about what it is set to.
    if changes.get("template") is not None and changes["template"] not in TEMPLATES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown template {changes['template']!r}. One of: {', '.join(TEMPLATES)}.",
        )
    if "quote_marks" in changes and changes["quote_marks"] is None:
        del changes["quote_marks"]
    if "attribution" in changes:
        changes["attribution"] = (changes["attribution"] or "").strip() or None
    for axis in ("hero_x_ratio", "hero_y_ratio"):
        if axis in changes:
            value = changes[axis]
            changes[axis] = min(1.0, max(0.0, 0.5 if value is None else value))
    if "hero_zoom" in changes:
        value = changes["hero_zoom"]
        changes["hero_zoom"] = min(3.0, max(1.0, 1.0 if value is None else value))
    if changes.get("text_size_px") is not None:
        changes["text_size_px"] = min(MAX_TEXT_PX, max(MIN_TEXT_PX, changes["text_size_px"]))
    if changes.get("inset_size_px") is not None:
        changes["inset_size_px"] = layout.portrait.clamp(
            changes["inset_size_px"], layout.image.width
        )
    # Same reasoning, and the same bounds the old app used
    # (`clampInsetBorderWidthPx`, 0-48). 0 is a legitimate value meaning "no
    # ring" and must survive the clamp - it is null that means "the Page's".
    if changes.get("inset_border_width_px") is not None:
        changes["inset_border_width_px"] = min(
            MAX_INSET_BORDER_PX, max(0, changes["inset_border_width_px"])
        )
    for axis in ("inset_x_ratio", "inset_y_ratio"):
        # 0-1 of the card, as the old app stored it. Off the edge is allowed
        # right up to it: half a disc hanging off the corner is a legitimate
        # crop, and the old editor clamped to exactly this.
        if changes.get(axis) is not None:
            changes[axis] = min(1.0, max(0.0, changes[axis]))

    was_quote = generate.is_quote(session, draft)
    for field, value in changes.items():
        setattr(draft, field, value)

    kept = [w for w in draft.warnings if not w.startswith(generate.IMAGE_WARNING)]
    if redraw and (draft.hero_image_path or generate.is_quote(session, draft)):
        page = session.get(Page, draft.page_id)
        if page is not None:
            draft.warnings = kept + generate.build_image(session, draft, page)
    elif redraw and was_quote and draft.composed_image_path:
        # Off a quote card onto a form that needs a hero this draft never had.
        # The quote card is not its picture any more, so it must not publish.
        session.info.setdefault(generate.SUPERSEDED, []).append(draft.composed_image_path)
        draft.composed_image_path = None
        draft.warnings = kept + [
            f"{generate.IMAGE_WARNING}no hero yet - generate or upload one."
        ]

    saved = _save(session, draft)
    if scheduled:
        # After the row is written, not before: if Metricool refuses, the edit
        # is still here to retry, and a 502 says the post is the stale one.
        _push_to_metricool(session, saved)
    return saved


class RewriteRequest(BaseModel):
    """What to tell the writer for this one rewrite. Every field optional.

    `instruction` is how the operator wants the field changed ("too short"). It
    is not stored on the Draft and not turned into a brand rule: it describes an
    action, not the post. A rule that should hold for every future draft belongs
    in `validators.py`, where the whole Page sees it. Capped because it is pasted
    into the prompt in front of the brief - a whole article in here is a second
    brief, not an instruction.

    `keeping` is what the *other* fields currently say, which for a client with
    an open editor is what is on screen rather than what is in the row. Sent
    rather than read so that a rewrite never has to write first: the screen used
    to save the operator's unsaved edits before asking, purely because the server
    read the kept fields off the row. Absent, the row is used - which is what a
    caller with no editor open should get.
    """

    instruction: str | None = Field(default=None, max_length=500)
    keeping: dict[str, str] | None = None


class RewriteProposal(BaseModel):
    """One field as the writer would write it. **Nothing has been saved.**

    The Draft is not touched by a rewrite: the operator presses Save, exactly as
    they do for text they typed themselves, and Revert throws the proposal away.
    That is the whole of the undo story and it needed no history table - see the
    route below.
    """

    field: str
    text: str
    highlight_phrases: list[str] | None = None
    """Only for the hook, and it travels with it - the phrases are verbatim
    substrings of the hook, so the old ones match nothing in the new one."""


@router.post("/drafts/{draft_id}/regenerate")
def regenerate_field(
    draft_id: int,
    field: str = Query(description="hook, caption or first_comment"),
    body: RewriteRequest | None = None,
    session: Session = Depends(get_session),
) -> RewriteProposal:
    """Ask the writer for one field again, keeping the rest. **Saves nothing.**

    The old app had this per field (`regenerate-field-control.tsx`,
    `draft-regenerate.ts`) and the rewrite lost it, leaving the whole draft or
    nothing - so a good hook with a weak caption meant re-rolling the hook too.

    **The kept fields go to the model**, which is the difference between this
    and running the writer again. A caption written in isolation is a caption
    for a different post: it would not open on the hook that is drawn on the
    picture above it, and the operator would be handed two halves that do not
    meet.

    **A proposal, not a write.** This used to set the field on the row and
    recomposite the card, and that was the source of the worst bug of the round:
    the screen kept the old text, the row held the new, and the Save button that
    appeared wrote the old one back over it. Returning the text instead gives the
    screen one rule - *Rewrite proposes, Save writes* - and makes Revert the
    undo, which no amount of history on the server could have done as well. It
    also means a rewrite the operator rejects costs no row write and no composite
    rebuild.

    Nothing is drawn here either. The card is redrawn by `PATCH` when the
    proposal is saved, because `hook` and `highlight_phrases` are both in
    `DRAWN_FIELDS`; until then the preview draws the text itself.

    Still refuses a published draft. Nothing would be written now, but the
    proposal could not be saved afterwards, so offering the call would be a
    Gemini bill with nowhere to land.

    An `instruction` in the body steers this one rewrite ("too short", "mention
    the year"). Without it the call is the plain re-roll it always was - the
    no-argument press is the common case and stays one click. With it the model
    is told to follow the operator instead of chasing a new angle, because the
    two contradict each other; see `writer.rewrite_prompt`.

    Synchronous, unlike `/generate`: this is one call the operator is waiting on.
    """
    _regeneratable(field)
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")

    source = (
        session.get(SourceItem, draft.source_item_id) if draft.source_item_id else None
    )
    sent = (body.keeping or {}) if body else {}
    on_screen = {
        name: (sent.get(name) if sent.get(name) is not None else getattr(draft, name))
        or ""
        for name in writer.REGENERATABLE
    }
    return _propose(
        page,
        source,
        draft.topic,
        field,
        on_screen,
        (body.instruction or "").strip() if body else "",
        session.get(PromptTemplate, draft.prompt_template_id)
        if draft.prompt_template_id
        else None,
        generate.is_quote(session, draft),
    )


class UnsavedRewriteRequest(RewriteRequest):
    source: str | None = Field(default=None, max_length=100_000)
    """An article pasted on No source, or its link. Optional: what the
    writer works from, the way a draft's own source is on the drawer."""
    quote: bool = False
    """The post on screen is a quote card, so the hook is the quote alone."""


def _pasted_source(pasted: str) -> SourceItem:
    """A link is read the way the Sources Web tab reads one; text is the article.

    Unsaved: it is the brief for one rewrite, not a row. Read again on every
    press, which is a free fetch of a page the operator is waiting on anyway.
    """
    if re.fullmatch(r"https?://\S+", pasted):
        try:
            return SourceItem(**web.lookup(pasted).model_dump())
        except web.WebError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    return SourceItem(kind=SourceKind.WEB, external_id="pasted", text=pasted, body=pasted)


@router.post("/rewrite")
def rewrite_unsaved(
    body: UnsavedRewriteRequest,
    page_id: int = Query(...),
    field: str = Query(description="hook, caption or first_comment"),
    session: Session = Depends(get_session),
) -> RewriteProposal:
    """The same rewrite with no draft behind it. **Saves nothing.**

    For No source > Write it yourself (client, 2026-10-21), where the post is
    still being typed. `keeping` carries all three fields as they are on
    screen, the one being rewritten included; an empty field is written fresh
    from the others. The Page's own default voice, since there is no draft to
    have chosen one. `source` grounds it; without one the fields on screen are
    the whole brief.
    """
    _regeneratable(field)
    page = session.get(Page, page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {page_id}")
    on_screen = {name: (body.keeping or {}).get(name) or "" for name in writer.REGENERATABLE}
    instruction = (body.instruction or "").strip()
    pasted = (body.source or "").strip()
    if not (pasted or instruction or any(value.strip() for value in on_screen.values())):
        raise HTTPException(
            status_code=422,
            detail="Write something first, or say what the post is about.",
        )
    source = _pasted_source(pasted) if pasted else None
    return _propose(page, source, None, field, on_screen, instruction, None, body.quote)


def _regeneratable(field: str) -> None:
    if field not in writer.REGENERATABLE:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot regenerate {field!r}. One of: {', '.join(writer.REGENERATABLE)}.",
        )


def _propose(
    page: Page,
    source: SourceItem | None,
    topic: str | None,
    field: str,
    on_screen: dict[str, str],
    instruction: str,
    template: PromptTemplate | None,
    quote: bool = False,
) -> RewriteProposal:
    """Ask the writer for `field`, keeping the other two as they are on screen."""
    try:
        result = writer.rewrite(
            page,
            source,
            topic,
            field,
            {name: value for name, value in on_screen.items() if name != field},
            instruction or None,
            template=template,
            current=on_screen[field],
            quote=quote,
        )
    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"The writer could not rewrite that ({type(error).__name__}).",
        ) from error

    return RewriteProposal(
        field=field,
        text=getattr(result.output, field),
        highlight_phrases=(
            result.output.highlight_phrases if field == "hook" else None
        ),
    )


class ArticleRequest(BaseModel):
    source_text: str | None = Field(default=None, max_length=100_000)
    """The story, pasted by the operator when the link cannot be read
    (client, 2026-10-14). Replaces whatever full text the source had."""


@router.post("/drafts/{draft_id}/article")
def write_article(
    draft_id: int,
    body: ArticleRequest | None = None,
    session: Session = Depends(get_session),
) -> Draft:
    """Write the website article for a draft made without one.

    The client, 2026-10-12: drafts are generated from headlines, and whether a
    story earns an article is decided after reading the post. Synchronous, like
    Rewrite: one call the operator is waiting on. Saves the article, and drops
    the written first comment the way a run with an article does.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    pasted = (body.source_text or "").strip() if body else ""
    source = (
        session.get(SourceItem, draft.source_item_id) if draft.source_item_id else None
    )
    if source is None and pasted:
        # A hand-made draft has no source (client, 2026-10-18): the pasted
        # story stands in for one. Never saved - nothing else reads it.
        source = SourceItem(kind=SourceKind.WEB, external_id="pasted", text=pasted)
    if page is None or page.id != settings.wordpress_page_id:
        raise HTTPException(
            status_code=422, detail="Only a draft on the website's Page can have an article."
        )
    if source is None:
        raise HTTPException(
            status_code=422, detail="Paste the story the article is written from."
        )
    if draft.article_html is not None:
        raise HTTPException(status_code=409, detail="This draft already has an article.")

    if pasted:
        source.body = pasted
        if source.id is not None:
            session.add(source)
    elif not source.body:
        problem = generate.read_full_text(source)
        if problem:
            raise HTTPException(status_code=422, detail=f"No article: {problem}.")
        session.add(source)
    problem = generate.add_article(
        draft,
        page,
        source,
        session.get(PromptTemplate, draft.prompt_template_id)
        if draft.prompt_template_id
        else None,
    )
    if problem:
        raise HTTPException(status_code=502, detail=f"No article: {problem}.")
    draft.warnings = [
        warning for warning in draft.warnings if not warning.startswith(generate.ARTICLE_WARNING)
    ]
    return _save(session, draft)


@router.post("/drafts/{draft_id}/image")
def rebuild_image(
    draft_id: int,
    new_hero: bool = Query(
        False,
        description="Buy a new hero. Off by default because it is the one paid step.",
    ),
    session: Session = Depends(get_session),
) -> Draft:
    """Buy a new hero, or rebuild a composite that failed.

    `new_hero=true` discards the picture and pays for another. It is the only
    call in the app that spends money on demand, which is why it is a flag
    rather than the default.

    The default - reuse the hero, redraw the panel - is what `PATCH` now does on
    every save that touches the drawn text, so nothing in the UI calls it. It
    stays because a composite can fail on its own (a watermark that will not
    load), and the way back from that must not be to edit something you did not
    want to change.

    Synchronous, unlike `/generate`: re-compositing is milliseconds, and a new
    hero is a single call the operator is waiting on anyway.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")

    if new_hero:
        draft.hero_image_path = None
        # Otherwise `build_image` fetches the feed's photograph again: the same
        # picture, free, with the prompt ignored. A search would run again too.
        draft.hero_from_source = False
        draft.hero_search = False
        # Asking for a picture is a change of mind about text-only, as in
        # `_set_hero`. Left set, `build_image` returns before drawing anything.
        draft.no_image = False

    # Rebound rather than appended: `warnings` is a plain JSON column, so an
    # in-place edit does not mark the row dirty and never persists.
    # The operator's prompt replaces the Page's image prompt here. An empty box
    # falls back to the Page's, drawing from the post text.
    fresh = generate.build_image(session, draft, page, raw_prompt=new_hero)
    kept = [w for w in draft.warnings if not w.startswith(generate.IMAGE_WARNING)]
    draft.warnings = kept + fresh
    return _save(session, draft)


MAX_HERO_BYTES = 8 * 1024 * 1024
"""Same bound as the inset, for the same reason: the body is read into memory."""


@router.post("/drafts/{draft_id}/hero")
async def upload_hero(
    draft_id: int,
    file: UploadFile = File(description="The picture behind the card."),
    session: Session = Depends(get_session),
) -> Draft:
    """Use the operator's own picture as the hero, and redraw the card on it.

    **The way out of a hero the model cannot get right.** Re-rolling costs a
    generation every time and, for some subjects, converges on nothing usable -
    the client's case was exercise photographs, where the model returns a
    plausible body in an impossible pose however the prompt is worded. A prompt
    box makes the next attempt better; this makes the attempts stop.

    The card is still drawn on top. An upload that skipped the composite would
    bypass the panel, the highlight and the watermark - the thing the app is
    for - so this replaces the picture and nothing else, exactly as if the
    generator had returned that image.

    Re-encoded to PNG like the inset, and for the same reasons: a file Pillow
    cannot read is a 422 here rather than a broken composite later, and the
    camera's metadata does not travel to a public bucket.

    `hero_from_source` is cleared because it is a claim about where the picture
    came from, and it no longer holds. The path would win over it either way -
    this stops the row saying "the feed's photograph" about an upload.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")

    data = await file.read(MAX_HERO_BYTES + 1)
    if len(data) > MAX_HERO_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"That image is over {MAX_HERO_BYTES // (1024 * 1024)}MB.",
        )

    try:
        picture = Image.open(io.BytesIO(data))
        picture.load()
    except Exception as error:
        raise HTTPException(
            status_code=422,
            detail=f"That file is not an image Pillow can read ({error}).",
        ) from error

    buffer = io.BytesIO()
    picture.convert("RGB").save(buffer, format="PNG")
    return _set_hero(session, draft, page, buffer.getvalue(), "uploaded")


def _set_hero(session: Session, draft: Draft, page: Page, png: bytes, how: str) -> Draft:
    """Store a picture the operator chose as the hero, and redraw the card on it."""
    generate.store_image(draft, "hero_image_path", png, "hero")
    draft.hero_from_source = False
    draft.hero_search = False
    # A chosen picture is a change of mind about text-only. Left set,
    # `build_image` skips the draft, so the hero is stored and shown and no card
    # is ever drawn - a picture that looks ready and cannot be published.
    was_text_only = draft.no_image
    draft.no_image = False
    logger.info(
        "Hero {} for draft {}{}", how, draft.id, " (text-only cleared)" if was_text_only else ""
    )
    return _redrawn(session, draft, page)


@router.delete("/drafts/{draft_id}/hero")
def remove_hero(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    """Take the photo off a quote card, which then draws on its plain ground.

    Quote cards only: every other form needs a hero to draw at all. The file is
    left on disk, as `remove_inset` leaves its own.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")
    if not generate.is_quote(session, draft):
        raise HTTPException(status_code=409, detail="Only a quote card can drop its picture.")
    draft.hero_image_path = None
    return _redrawn(session, draft, page)


class SearchHero(BaseModel):
    query: str = Field(min_length=1, max_length=100)
    source: Literal["google", "unsplash"]


@router.post("/drafts/{draft_id}/hero/search")
def search_hero(
    draft_id: int, body: SearchHero, session: Session = Depends(get_session)
) -> list[inset.Candidate]:
    """Pictures for a hero, from the same searches the inset uses. Nothing is stored.

    Kept on the screen rather than the row: the hero has no candidates column,
    and a list of search results is not worth a migration. One search.
    """
    _editable(session, draft_id)
    try:
        return inset.candidates(body.query.strip(), source=body.source)
    except inset.InsetError as error:
        raise HTTPException(status_code=502, detail=_sentence(error)) from error


@router.post("/drafts/{draft_id}/hero/place")
def place_hero(
    draft_id: int, candidate: inset.Candidate, session: Session = Depends(get_session)
) -> Draft:
    """Use one search result as the hero. Fetched and checked by `inset.place`."""
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")
    # Same rule as the inset swap: only an Unsplash result carries a download
    # link, and claiming one only narrows the fetch to Unsplash's hosts.
    source = "unsplash" if candidate.download_location else "google"
    try:
        png = inset.place(candidate, source=source)
    except inset.InsetError as error:
        raise HTTPException(status_code=422, detail=_sentence(error)) from error
    return _set_hero(session, draft, page, png, f"placed from {source}")


TEMPLATES = get_args(Template)
"""The card forms the compositor knows. Checked on write as well as at draw time,
because a bad one does not fail in resvg - it renders the wrong card and returns
a perfectly valid PNG."""


MAX_INSET_BORDER_PX = 48
"""The old app's `MAX_INSET_BORDER_WIDTH_PX`. Past this the ring is thicker than
most of the picture it surrounds. Not in `layout.yml`, because it is a bound on
what a draft may choose rather than a value a Page renders with."""


MAX_INSET_BYTES = 8 * 1024 * 1024
"""A phone photograph is 3-5MB. Bounded because the body is read into memory."""


@router.post("/drafts/{draft_id}/inset")
async def upload_inset(
    draft_id: int,
    file: UploadFile = File(description="Any image. Cropped to a circle when drawn."),
    session: Session = Depends(get_session),
) -> Draft:
    """Put a picture in the circle, and redraw the card around it.

    The one image in the app that comes from a person rather than a model, and
    the only reason the inset exists at all: the old app offered Upload beside
    Generate and defaulted to Upload (`circular-inset-dialog.tsx`).

    Re-encoded to PNG rather than stored as sent. The upload decides nothing
    about how it is drawn - the compositor cover-crops it to a disc at the
    draft's size - so keeping the original container buys nothing and keeps
    whatever the camera attached to it. Decoding here also means a file that is
    not an image is a 422 on the upload rather than a broken composite later.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")

    data = await file.read(MAX_INSET_BYTES + 1)
    if len(data) > MAX_INSET_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"That image is over {MAX_INSET_BYTES // (1024 * 1024)}MB.",
        )

    try:
        picture = Image.open(io.BytesIO(data))
        picture.load()
    except Exception as error:
        raise HTTPException(
            status_code=422, detail=f"That file is not an image Pillow can read ({error})."
        ) from error

    generate.store_image(draft, "inset_image_path", data, "inset")
    # The circle is no longer one of the offered photos; the offers stay.
    draft.inset_photo_url = None
    return _redrawn(session, draft, page)


def _sentence(error: Exception) -> str:
    message = str(error)
    return f"{message[:1].upper()}{message[1:]}."


class FindInset(BaseModel):
    candidate: inset.Candidate | None = None
    """Swap to one of the candidates a previous find returned, sent back whole.
    `inset.place` checks its URLs against that candidate's source before
    fetching. Omitted, the AI finds one."""

    source: Literal["google", "unsplash"] | None = None
    """Where the AI searches, chosen beside the drawer's search box. Null uses the
    Page's setting. Ignored on a swap, where the candidate says where it is from."""


@router.post("/drafts/{draft_id}/inset/find")
def find_inset(
    draft_id: int, body: FindInset, session: Session = Depends(get_session)
) -> Draft:
    """Put a photo in the circle, and redraw the card.

    Without `candidate`, the AI finds one - the client's ask (2026-09-14): "Get
    the AI to source and place the appropriate image", as a button below
    Upload. It reads the post **from the row**, so the client saves first; see
    `image.inset` for the three steps. With `candidate`, place one of the
    photos already on the row (`inset_candidates`), which costs no model call.

    404 is "no photo" (nothing to photograph, nothing found, nothing that
    fits), and the message says which - and when nothing fitted, the photos it
    looked at are still kept on the row for the operator to pick from. 502 is
    the model failing to answer at all.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")

    if body.candidate is not None:
        # The candidate's own source, not the Page's: the row may hold an
        # Unsplash search run on a Google Page. Only Unsplash results carry a
        # download link, and claiming one only narrows the fetch - `place` then
        # pins it to Unsplash's hosts - so a browser cannot widen it by lying.
        swap_source = "unsplash" if body.candidate.download_location else "google"
        try:
            data = inset.place(body.candidate, source=swap_source)
        except inset.InsetError as error:
            raise HTTPException(status_code=422, detail=_sentence(error)) from error
        generate.store_image(draft, "inset_image_path", data, "inset")
        draft.inset_photo_url = body.candidate.url
        return _redrawn(session, draft, page)

    post = generate.post_text(draft)
    if not post:
        raise HTTPException(
            status_code=422, detail="Write the post first - the AI reads it to choose."
        )
    try:
        found = inset.find_for_post(post, source=body.source or page.inset_source)
    except inset.InsetError as error:
        if error.candidates:
            # Committed before the 404, or the refresh that follows it would
            # show an empty row.
            draft.inset_candidates = [c.model_dump() for c in error.candidates]
            _save(session, draft)
        raise HTTPException(status_code=404, detail=_sentence(error)) from error
    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"The AI could not choose a picture ({type(error).__name__}).",
        ) from error

    generate.store_inset(draft, found)
    return _redrawn(session, draft, page)


class SearchInset(BaseModel):
    query: str = Field(min_length=1, max_length=100)
    source: Literal["google", "unsplash"] | None = None
    """Where to search, chosen beside the box. Null uses the Page's setting."""


@router.post("/drafts/{draft_id}/inset/search")
def search_inset(
    draft_id: int, body: SearchInset, session: Session = Depends(get_session)
) -> Draft:
    """Images for the operator's own keywords, kept on the row.

    The client's ask (2026-09-15), beside Find with AI: for when the AI's query
    is not the picture they want. No model call and nothing placed - the results
    replace `inset_candidates`, and the operator clicks one, which is the
    `candidate` path of `find_inset`. One search.

    404 is "no results". 502 is the source not answering, refusing the key, a
    spent limit, or no key at all - each says which.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    source = body.source or (page.inset_source if page else "google")
    query = body.query.strip()
    if not query:
        raise HTTPException(status_code=422, detail="Type what to search for.")
    try:
        photos = inset.candidates(query, source=source)
    except inset.InsetError as error:
        raise HTTPException(status_code=502, detail=_sentence(error)) from error
    if not photos:
        raise HTTPException(
            status_code=404,
            detail=f"No {inset.LABEL[source]} images for “{query}”.",
        )

    draft.inset_subject = query
    draft.inset_candidates = [photo.model_dump() for photo in photos]
    return _save(session, draft)


@router.delete("/drafts/{draft_id}/inset")
def remove_inset(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    """Take the circle off. Returns the draft, not 204, because the card changed.

    Size, position and the ring go with it, so the next upload starts on the
    seam at the Page's defaults rather than inheriting styling chosen for a
    picture that is no longer there - a white ring picked for a dark portrait is
    wrong for whatever replaces it. Replacing keeps them, which is the point of
    Replace.

    The file is left on disk: an approved composite may already have been drawn
    with it, and the row that points at that composite has no way to say which
    inset went into it. Deleting the draft still takes it.
    """
    draft = _editable(session, draft_id)
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")

    draft.inset_image_path = None
    # The offered photos stay: removing the circle is not rejecting them.
    draft.inset_photo_url = None
    draft.inset_size_px = None
    draft.inset_x_ratio = None
    draft.inset_y_ratio = None
    draft.inset_border_width_px = None
    draft.inset_border_color = None
    return _redrawn(session, draft, page)


def _redrawn(session: Session, draft: Draft, page: Page) -> Draft:
    """Save, and rebuild the composite around whatever the inset now is.

    Free - the hero is reused and only the panel and the disc are redrawn - so
    there is nothing to weigh and no button to press. Same rule as `PATCH`:
    the stored PNG always matches the stored row.
    """
    if draft.hero_image_path or generate.is_quote(session, draft):
        fresh = generate.build_image(session, draft, page)
        kept = [w for w in draft.warnings if not w.startswith(generate.IMAGE_WARNING)]
        draft.warnings = kept + fresh
    return _save(session, draft)


@router.delete("/drafts/{draft_id}", status_code=204)
def delete_draft(draft_id: int, session: Session = Depends(get_session)) -> None:
    """Gone for good, along with its pictures.

    Distinct from Reject, which is a decision that stays on the record and can
    be undone. This is for a row nobody should have to look at again - a failed
    run, a duplicate, a test.

    The files go too. They are named after the draft and nothing else points at
    them, so keeping them would leave the bucket growing with pictures no row
    can reach. A missing file is not an error here: the row may never have got
    one.

    A scheduled draft cannot be deleted, and that is `_editable` rather than a
    rule about tidiness: Metricool holds a link to this draft's composite and
    Facebook has not fetched it yet. Deleting the row would take the picture
    with it and the post would go out blank.

    `POST /drafts/{id}/unschedule` is the way through - it removes the post from
    the planner first, so there is nothing left pointing at the file. Two steps
    rather than one on purpose: cancelling a scheduled post and destroying the
    work are different intentions, and the client's D6 complaint was about the
    first being impossible, not about the second being slow.
    """
    draft = _editable(session, draft_id)

    for stored in (
        draft.hero_image_path,
        draft.composed_image_path,
        draft.inset_image_path,
    ):
        if stored:
            media.store.delete(stored)

    session.delete(draft)
    session.commit()


class PublishMode(BaseModel):
    """Whether pressing Publish reaches an audience, or only Metricool's planner."""

    rehearsal: bool
    """`METRICOOL_PUBLISH_AS_DRAFT`. True means the post will not go out."""
    article_page_id: int | None = None
    """`WORDPRESS_PAGE_ID`: the one Page whose drafts can also get a website
    article. The cart offers "Write article" only there."""


@router.get("/publish/mode")
def publish_mode() -> PublishMode:
    """Which of the two things Publish is about to do.

    A per-environment constant, not a per-draft one, which is why it is its own
    read rather than a field on the publish response: the operator needs it
    *before* pressing a button that cannot be taken back, and afterwards is too
    late to be worth saying.

    The screen had no way to know this and said "Handed to Metricool" in both
    modes. That is round 2's D5, and the cost of it is on the record: seven posts
    were pushed on 2026-08-12 while production was still in rehearsal, reported
    as scheduled, and are still sitting in the planner as drafts with publication
    dates that have long passed. Nothing told anyone. The client found out by
    noticing their page had gone quiet.

    It reads the setting live rather than caching it at import, because the two
    environments differ and always will: this is `false` on Railway and stays
    `true` locally, where nothing on a laptop should be able to reach an
    audience.
    """
    return PublishMode(
        rehearsal=settings.metricool_publish_as_draft,
        article_page_id=settings.wordpress_page_id,
    )


@router.get("/articles/categories")
def article_categories() -> list[dict]:
    """The website's categories, for the article tab's picker."""
    try:
        return wordpress.categories()
    except wordpress.WordPressError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@router.get("/inset/quota")
def inset_quota() -> dict:
    """SerpAPI searches left this month, for Settings. Each Google inset find spends one.

    Summed over every key, since a search moves on when one is spent. The
    soonest renewal is shown. Server-side because the keys are secret.
    SerpAPI's Account API is not billed as a search.
    """
    accounts = []
    status = 0
    for key in settings.serp_api_keys:
        response = httpx.get(
            "https://serpapi.com/account.json", params={"api_key": key}, timeout=20
        )
        if response.is_error:
            # Not `raise_for_status`: its message carries the URL, and the key with it.
            status = response.status_code
            continue
        accounts.append(response.json())
    if not accounts:
        raise HTTPException(status_code=502, detail=f"SerpAPI answered {status or 'nothing'}")
    return {
        "searches_left": sum(body["total_searches_left"] for body in accounts),
        "searches_per_month": sum(body["searches_per_month"] for body in accounts),
        "renews_on": min(body["plan_renewal_date"] for body in accounts),
    }


class PublishRequest(BaseModel):
    when: datetime | None = None
    """Local time to publish. `None` means as soon as Metricool will take it."""


@router.post("/drafts/{draft_id}/publish")
def publish_draft(
    draft_id: int,
    request: PublishRequest | None = None,
    session: Session = Depends(get_session),
) -> Draft:
    """Hand Metricool the post and the link to its picture, record what it is called.

    Separate from Approve, and it stays separate. Approve is a queue movement
    with an undo - `unapprove` exists and the toast offers it. This is the step
    that cannot be taken back, so it is its own button and its own decision.

    There is no upload step any more, and its disappearance is the whole reason
    the freeze exists. Metricool stores a *link*; Facebook fetches it when the
    post is due, days later. That used to mean the composite had to be copied to
    a name a rebuild could never touch, because the live composite is renamed on
    every edit and the old one is deleted. Freezing a published draft
    (`_editable`) makes the live composite permanent instead, so the copy became
    a second file that only existed to be identical to the first.

    Publishing twice is refused rather than allowed to make a duplicate - the
    id is on the row, and the planner is where a scheduled post is changed
    (ADR-0001).
    """
    draft = _require(session, draft_id)

    if draft.metricool_post_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"That draft is already in Metricool as post "
                f"{draft.metricool_post_id}. Change it there."
            ),
        )
    if draft.status == DraftStatus.FAILED:
        raise HTTPException(
            status_code=409, detail="That draft failed and has nothing to publish."
        )
    if not draft.composed_image_path and not draft.no_image:
        # `no_image` is the difference between "text only, on purpose" and "the
        # picture failed" - identical on the row otherwise, and only one of them
        # may go out.
        raise HTTPException(
            status_code=409,
            detail="That draft has no composed image, so there is nothing to post.",
        )

    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")
    if not page.metricool_blog_id:
        raise HTTPException(
            status_code=409,
            detail=f"{page.name} has no metricool_blog_id to publish against.",
        )

    # The article first, so the link in the first comment is live before
    # Metricool has the post.
    if draft.article_html and not draft.article_url:
        _publish_article(session, draft, page, ", so nothing was scheduled")

    # The composite is already a JPEG in a public bucket, so there is nothing to
    # upload - this is the link to the file `build_image` wrote. It used to be
    # copied to a stable `{draft_id}.jpg` first, on the reasoning that a rebuild
    # would otherwise move the picture out from under a scheduled post. The
    # freeze in `_editable` is what removed the need: a published draft cannot
    # rebuild, so the composite it points at can no longer change or be deleted.
    # A text-only draft skips the normalize call entirely: there is no image to
    # register, and Metricool answers an error rather than a URL for an empty one.
    try:
        draft.metricool_post_id = schedule_draft(
            draft, page.metricool_blog_id, request.when if request else None
        )
    except publisher.PublishError as error:
        # 502: the failure is upstream, and the draft is untouched and still
        # publishable once whatever broke is fixed.
        raise HTTPException(status_code=502, detail=str(error)) from error
    # The swap row's photos: a published draft cannot redraw, so nothing reads them.
    draft.inset_candidates = []

    logger.bind(
        draft_id=draft_id,
        page=page.name,
        metricool_post_id=draft.metricool_post_id,
        rehearsal=settings.metricool_publish_as_draft,
    ).info(
        "Draft {} published as Metricool post {} (page={}, rehearsal={})",
        draft_id,
        draft.metricool_post_id,
        page.name,
        settings.metricool_publish_as_draft,
    )
    return _save(session, draft)


@router.post("/drafts/{draft_id}/article/publish")
def publish_article(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    """Put the article on the website now, without scheduling the post.

    The client, 2026-10-14: check the article is live and right before the
    Facebook post links to it. Publish then schedules the post alone.
    """
    draft = _require(session, draft_id)
    if not draft.article_html:
        raise HTTPException(status_code=409, detail="This draft has no article.")
    if draft.article_url:
        raise HTTPException(
            status_code=409, detail=f"The article is already live at {draft.article_url}."
        )
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")
    _publish_article(session, draft, page)
    return _save(session, draft)


def _publish_article(session: Session, draft: Draft, page: Page, consequence: str = "") -> None:
    """Publish the draft's article and link it from the first comment.

    Committed at once: a Metricool refusal after this must not lose the URL, or
    the retry would publish the article a second time.
    """
    # ponytail: no category is allowed until the feature launches (client's
    # flow must not change before then); WordPress files it as Uncategorized.
    try:
        draft.article_url = wordpress.publish(
            draft.article_title or "",
            draft.article_html or "",
            _article_image(session, draft),
            draft.article_category_id,
            draft.article_image_caption,
        )
    except wordpress.WordPressError as error:
        raise HTTPException(
            status_code=502, detail=f"The article was not published{consequence}. {error}"
        ) from error
    # Written into the row, so the drawer, a later edit and a repost all send
    # what went out.
    draft.first_comment = article_cta(page, draft.article_url, draft.first_comment)
    session.add(draft)
    session.commit()
    logger.bind(draft_id=draft.id, article_url=draft.article_url).info(
        "Draft {} article published at {}", draft.id, draft.article_url
    )


def schedule_draft(draft: Draft, blog_id: str, when: datetime | None) -> str:
    """Hand Metricool the post, and answer with what to record as its id.

    The core of `publish_draft`, shared with `auto_repost`, which publishes a
    repost without a request. Raises `publisher.PublishError`; the caller
    decides what a refusal means. Does not touch the row.
    """
    normalized = None
    if draft.composed_image_path:
        normalized = publisher.normalize_image(
            media.public_url(draft.composed_image_path), blog_id
        )
    post_id = publisher.schedule(
        blog_id, _post_text(draft), draft.first_comment, normalized, when
    )
    return post_id or QUEUED


ARTICLE_CTA = "Read the full story: {link}"


def article_cta(page: Page, url: str, edited: str | None = None) -> str:
    """The first comment of a post with an article: the operator's edit of it
    (client, 2026-10-14), else the Page's call to action.

    An edit counts only with `{link}` in it, or when emptied on purpose: older
    drafts still hold a written comment that was never meant to go out. A call
    to action without `{link}` gets the link after it.
    """
    if edited is not None and (not edited.strip() or "{link}" in edited):
        return edited.strip().replace("{link}", url)
    text = (page.article_cta or "").strip() or ARTICLE_CTA
    return text.replace("{link}", url) if "{link}" in text else f"{text} {url}"


def _article_image(session: Session, draft: Draft) -> bytes | None:
    """The article's featured image. The source's own photo first: news photos
    are landscape, like the theme's banner (client, 2026-10-14). A competitor's
    picture is never reused (`generate.build_image`), so then the hero, without
    the overlay drawn on the card. None if there is neither."""
    source = session.get(SourceItem, draft.source_item_id) if draft.source_item_id else None
    if source and source.image_url and source.kind in (
        SourceKind.RSS, SourceKind.TWEET, SourceKind.WEB
    ):
        try:
            return media.jpeg(hero.from_url(source.image_url))
        except hero.HeroError:
            pass
    if not draft.hero_image_path:
        return None
    try:
        return media.jpeg(media.store.read(draft.hero_image_path))
    except media.MediaError:
        # ponytail: the article goes up without a picture rather than not at all.
        return None


def _post_text(draft: Draft) -> str:
    """The caption, which is what Facebook shows.

    The hook is not here: it is drawn *on the image*, and repeating it as the
    caption prints the same sentence twice on one post. The first comment goes
    to Metricool separately, as `firstCommentText`.

    Hashtags used to be appended here, and this was the only place the feature
    changed what actually went out (feedback E1, reversed 2026-08-12). Drafts
    written before the removal still *hold* tags in `Draft.hashtags`; they are
    deliberately not published, because half-removing a feature by leaving 19
    pending drafts to post tags is not removing it.
    """
    return (draft.caption or "").strip()


@router.post("/drafts/{draft_id}/unapprove")
def unapprove_draft(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    """Back to the queue. The undo behind the Rejected toast.

    Named for the Approve it used to reverse. That route is gone: setting
    `status = approved` was a queue movement with no consequence, sitting in
    front of a publish that never required it. `DraftStatus.APPROVED` stays for
    the rows that already carry it, and this is still how one comes back.
    """
    return _set_status(session, draft_id, DraftStatus.REVIEW)


@router.post("/drafts/{draft_id}/reject")
def reject_draft(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    return _set_status(session, draft_id, DraftStatus.REJECTED)


def _require(session: Session, draft_id: int) -> Draft:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail=f"No draft {draft_id}")
    if draft.status == DraftStatus.GENERATING:
        raise HTTPException(
            status_code=409, detail="That draft is still being written."
        )
    return draft


def _editable(session: Session, draft_id: int) -> Draft:
    """`_require`, plus: a draft that has been pushed to Metricool is frozen.

    ADR-0001 already says the planner is where a scheduled post is changed, but
    nothing enforced it - `metricool_post_id` was read in exactly one place, the
    refusal to publish twice. So editing a published draft was allowed and did
    nothing useful: the row changed here while the post Metricool would send
    stayed as it was.

    It is now also a correctness rule about *storage*, which is why it is a
    helper rather than a note in a docstring. Metricool holds a link to the
    composite and Facebook fetches it when the post is due, days later. Every
    edit that redraws writes a new composite and deletes the one it supersedes
    - so an edit here would delete the picture out from under a scheduled post,
    which then goes out with nothing. Freezing the draft is what makes that
    deletion safe, and is why publishing no longer needs its own copy of the
    file.

    Status routes are deliberately not covered: approve and reject move a row
    through a queue and never touch a picture.
    """
    draft = _require(session, draft_id)
    if draft.metricool_post_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"That draft is in Metricool as post {draft.metricool_post_id}. "
                "Unschedule it first - redrawing the image here would delete the "
                "file the scheduled post is pointing at."
            ),
        )
    return draft


QUEUED = "queued"
"""What `publish` writes when Metricool accepted the post but did not name it.

A marker that something is scheduled, not a handle - nothing can be edited or
cancelled through it, because there is no id to send."""


def _in_metricool(draft: Draft) -> bool:
    return bool(draft.metricool_post_id)


def _metricool_target(session: Session, draft: Draft) -> tuple[Page, str]:
    """The Page and blog id a scheduled draft belongs to, or a 409 saying why not."""
    if draft.metricool_post_id == QUEUED:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Draft {draft.id} was accepted by Metricool without an id, so it "
                "cannot be changed from here. Find it in the planner."
            ),
        )
    page = session.get(Page, draft.page_id)
    if page is None:
        raise HTTPException(status_code=404, detail=f"No page {draft.page_id}")
    if not page.metricool_blog_id:
        raise HTTPException(
            status_code=409,
            detail=f"{page.name} has no metricool_blog_id.",
        )
    return page, page.metricool_blog_id


def _push_to_metricool(
    session: Session, draft: Draft, when: datetime | None = None
) -> Draft:
    """Send this row's text to the post it is scheduled as, and record the new id.

    **The id changes on every edit** - Metricool has no in-place update, and
    `publisher.update` explains what was measured. So this writes the returned
    id back; skipping that is the exact bug the old app has, where a draft goes
    on pointing at a post its own edit deleted.

    `when=None` keeps the post where the operator put it, by reading the time
    off the planner first. It does *not* mean "now", which is what the payload
    builder would otherwise assume - a caption fix would have rescheduled the
    post to two minutes' time.
    """
    _, blog_id = _metricool_target(session, draft)
    post_id = str(draft.metricool_post_id)

    try:
        if when is None:
            current = publisher.get_post(blog_id, post_id)
            if current is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Post {post_id} is no longer in Metricool - it was "
                        "deleted there. Unschedule this draft to edit it here."
                    ),
                )
            when = publisher.scheduled_at(current)

        normalized = None
        if draft.composed_image_path:
            normalized = publisher.normalize_image(
                media.public_url(draft.composed_image_path), blog_id
            )
        new_id = publisher.update(
            blog_id,
            post_id,
            _post_text(draft),
            draft.first_comment,
            normalized,
            when,
        )
    except publisher.PublishError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    # Edit and reschedule both land here, and both replace the post: the old id
    # is gone from the planner, so the pair is what ties the two together.
    logger.bind(
        draft_id=draft.id, metricool_post_id=new_id, replaced=post_id, when=when
    ).info(
        "Draft {} updated in Metricool: post {} replaced by {} at {}",
        draft.id,
        post_id,
        new_id,
        when,
    )
    draft.metricool_post_id = new_id
    return _save(session, draft)


class RescheduleRequest(BaseModel):
    when: datetime
    """Naive local time in the Page's timezone, as everywhere else here."""


@router.post("/drafts/{draft_id}/reschedule")
def reschedule_draft(
    draft_id: int,
    request: RescheduleRequest,
    session: Session = Depends(get_session),
) -> Draft:
    """Move a scheduled post to a different time, without opening the planner.

    Part of D6: the client could do this in the old tool and lost it here. It is
    the same `update` call as an edit, with the time supplied rather than read.
    """
    draft = _require(session, draft_id)
    if not _in_metricool(draft):
        raise HTTPException(
            status_code=409,
            detail=f"Draft {draft_id} is not in Metricool, so there is nothing to move.",
        )
    return _push_to_metricool(session, draft, when=request.when)


@router.post("/drafts/{draft_id}/unschedule")
def unschedule_draft(draft_id: int, session: Session = Depends(get_session)) -> Draft:
    """Take the post out of Metricool and put the draft back in the queue.

    The way back that D6 said did not exist. Deliberately **not** a delete of the
    draft: the work - the text, the picture, the source it came from - is still
    good, and the operator's complaint was that a mistake was unrecoverable, not
    that they wanted to lose the post.

    Clearing `metricool_post_id` is what unfreezes the row, so the composite may
    be redrawn again. That is safe in this order only: the post is gone from the
    planner before anything can delete the file it was pointing at.
    """
    draft = _require(session, draft_id)
    if not _in_metricool(draft):
        raise HTTPException(
            status_code=409,
            detail=f"Draft {draft_id} is not in Metricool.",
        )
    _, blog_id = _metricool_target(session, draft)
    try:
        publisher.delete(blog_id, str(draft.metricool_post_id))
    except publisher.PublishError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    logger.bind(draft_id=draft_id, metricool_post_id=draft.metricool_post_id).info(
        "Draft {} unscheduled: Metricool post {} deleted", draft_id, draft.metricool_post_id
    )

    draft.metricool_post_id = None
    # Back to the queue, not to APPROVED. Nothing writes APPROVED any more -
    # see design.md - and a row that just came back from the planner is work
    # awaiting the operator's next decision, which is exactly what `review`
    # means. APPROVED here put a green "Approved." pill and a stray Return-to-
    # queue step in front of a draft that had just been pulled back to edit.
    draft.status = DraftStatus.REVIEW
    return _save(session, draft)


def _set_status(session: Session, draft_id: int, status: DraftStatus) -> Draft:
    draft = _require(session, draft_id)
    draft.status = status
    return _save(session, draft)


def _save(session: Session, draft: Draft) -> Draft:
    # A failed run the operator finished by hand is a draft like any other
    # (client, 2026-10-14: everything filled in, and no Publish).
    if (
        draft.status == DraftStatus.FAILED
        and (draft.caption or "").strip()
        and (draft.composed_image_path or draft.no_image)
    ):
        draft.status = DraftStatus.REVIEW
        draft.error = None
    draft.updated_at = datetime.now(timezone.utc)
    session.add(draft)
    session.commit()
    session.refresh(draft)
    return draft
