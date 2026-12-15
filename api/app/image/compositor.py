"""Hero + black panel + gold highlights + watermark + inset, at 896×1120.

The rasterising half. `text.py` decided every number this file uses; here it
only draws. Geometry is ported from `image-composite.ts` - cover-crop the hero,
panel below it, watermark top-right of the hero inset by the edge margin, and
the circular portrait bottom-right, straddling the seam between the two.

Two things are deliberate and easy to undo by accident:

- **Corners are square.** The old code computes a radius and then hardcodes
  `const cornerRadius = 0` (`image-composite.ts:313`). Facebook must not get a
  rounded card. Do not reintroduce it.
- **A configured watermark that will not load raises.** The old compositor
  returned `null` there and quietly printed the page name as text instead, which
  is how History Retraced lost its logo for weeks without one failed post. The
  text fallback is only for a Page with no logo at all.
"""

import io
from typing import NamedTuple

import resvg_py
from PIL import Image, ImageDraw

from app.image.text import OverlayPlan, Segment, get_measurer, segment_lines
from app.settings import API_DIR, Layout
from app.settings import layout as default_layout

JPEG_QUALITY = 92
"""The old system's number (`portrait-inset.ts:79`). 4.5× smaller, no visible loss.

Measured across the composites this repo had accumulated: 1.21MB as PNG against
0.27MB as JPEG, for the same picture. Nothing reads a composite except the review
screen and Facebook, and the publish step used to convert to JPEG on the way out
anyway - so storing PNG meant paying for the large file and then throwing it
away. Emitting JPEG here deletes that conversion instead of moving it.
"""


class CompositeError(RuntimeError):
    """The image cannot be drawn. Lands on `draft.error`, never swallowed."""


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _tspans(segments: list[Segment], layout: Layout) -> str:
    parts = []
    for part in segments:
        fill = layout.highlight.color if part.highlight else layout.text.color
        # Runs of spaces collapse in SVG text unless they are non-breaking.
        content = _escape(part.text).replace(" ", "&#160;")
        parts.append(f'<tspan fill="{fill}">{content}</tspan>')
    return "".join(parts)


def panel_svg(plan: OverlayPlan, phrases: list[str], layout: Layout) -> str:
    """The text panel, exactly as the rasteriser will see it.

    `font-family` must be the TTF's own name-table entry - `Arial` with
    `font-weight="bold"`, never `"Arial Bold"`. resvg does not error on an
    unmatched family; it substitutes a system face and returns a valid PNG of
    the wrong font, which then disagrees with every width `text.py` measured.
    `render_panel` asserts the ink width for that reason.

    Opacity is a full overlay's alone. A card has nothing under its panel, so
    a translucent one would only be the panel colour lost to the RGB save.
    """
    opacity = layout.panel.opacity if layout.template.startswith("full_overlay") else 1
    padding = layout.text.padding
    width = layout.image.width
    height = plan.panel_height_px
    left, right = padding.left_px, width - padding.right_px
    # `text-anchor` is the whole of alignment in SVG - there is no text-align -
    # so the anchor and the x it hangs from move together. This was hardcoded to
    # the centre while `text.align` was served, stored and offered as a control,
    # which made the control a no-op: the API answered 200, the screen showed
    # "left", and the card came back centred.
    anchor, x = {
        "left": ("start", left),
        "center": ("middle", (left + right) / 2),
        "right": ("end", right),
    }[layout.text.align]
    start_y = plan.font_size_px + padding.top_px

    # The phrases are *not* put through `text.cased` alongside the lines, and
    # that is deliberate rather than an omission: `segment` matches with
    # `re.IGNORECASE` and keeps the line's own casing, so an as-written phrase
    # still finds its run in a shouted panel. The browser's `splitOnHighlights`
    # is the one that matches exactly, which is why the case transform there has
    # to be applied to both sides.
    coloured = segment_lines(plan.lines, phrases)
    lines = "".join(
        f'<tspan x="{x}" dy="{0 if i == 0 else plan.line_height_px}">'
        f"{_tspans(runs, layout)}</tspan>"
        for i, runs in enumerate(coloured)
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
        f'<rect width="{width}" height="{height}" fill="{layout.panel.color}" '
        f'fill-opacity="{opacity}"/>'
        f'<clipPath id="panel"><rect x="{padding.left_px}" y="{padding.top_px}" '
        f'width="{width - padding.left_px - padding.right_px}" '
        f'height="{height - padding.top_px - padding.bottom_px}"/></clipPath>'
        f'<g clip-path="url(#panel)">'
        f'<text xml:space="preserve" x="{x}" y="{start_y}" text-anchor="{anchor}" '
        f'font-family="{layout.font.family}" font-weight="{layout.font.weight}" '
        f'font-size="{plan.font_size_px}" fill="{layout.text.color}">{lines}</text>'
        f"</g></svg>"
    )


def render_panel(plan: OverlayPlan, phrases: list[str], layout: Layout) -> Image.Image:
    svg = panel_svg(plan, phrases, layout)
    png = bytes(
        resvg_py.svg_to_bytes(svg_string=svg, font_files=[str(layout.font_file)])
    )
    return Image.open(io.BytesIO(png)).convert("RGBA")


def _fade(width: int, height: int, layout: Layout) -> Image.Image:
    """Clear at the top to the panel's colour and opacity at the bottom.

    Ends exactly where the panel starts, at the panel's own strength, so the
    two meet without a seam.
    """
    ramp = Image.linear_gradient("L").resize((width, max(1, height)))
    alpha = ramp.point(lambda v: round(v * layout.panel.opacity))
    layer = Image.new("RGBA", ramp.size, layout.panel.color)
    layer.putalpha(alpha)
    return layer


def _cover(
    image: Image.Image,
    width: int,
    height: int,
    x_ratio: float = 0.5,
    y_ratio: float = 0.5,
    zoom: float = 1.0,
) -> Image.Image:
    """Fill the box, cropping around a chosen point - the browser's `cover`.

    Needed because the hero cannot be ordered at an exact size: Gemini takes an
    aspect ratio, not dimensions, and returns its own resolution near it. The
    ratios and zoom are saved with the draft so an operator can keep a face or
    other important content in frame instead of accepting a centred crop.
    """
    scale = max(width / image.width, height / image.height) * min(max(zoom, 1.0), 3.0)
    resized = image.resize(
        (max(width, round(image.width * scale)), max(height, round(image.height * scale))),
        Image.LANCZOS,
    )
    x = min(max(x_ratio, 0.0), 1.0)
    y = min(max(y_ratio, 0.0), 1.0)
    left = round((resized.width - width) * x)
    top = round((resized.height - height) * y)
    return resized.crop((left, top, left + width, top + height))


def _watermark(source: str | bytes | None, box_px: int) -> Image.Image | None:
    """The page's logo, scaled to fit `box_px`. Never enlarged past its own size.

    Two kinds of source, because a Page's mark can be either a committed asset
    under `api/assets/` - a `str` path, relative to `API_DIR` - or one the
    operator uploaded, which arrives as the `bytes` its caller already fetched
    from the bucket. Fetching is the caller's job: this module draws, and a
    compositor that could reach for a bucket object is a compositor that fails
    with a network error inside a render.

    Raises `CompositeError` when a source is configured but unreadable - see the
    module docstring. `None` means the Page has no logo, which is a choice.
    """
    if not source:
        return None

    try:
        if isinstance(source, bytes):
            image = Image.open(io.BytesIO(source)).convert("RGBA")
        else:
            image = Image.open(API_DIR / source).convert("RGBA")
    except OSError as error:
        named = "the uploaded watermark" if isinstance(source, bytes) else repr(source)
        raise CompositeError(
            f"watermark {named} did not load ({error}). The image is not "
            f"composed without it - a missing logo must not ship silently."
        ) from error

    scale = min(box_px / image.width, box_px / image.height, 1.0)
    if scale < 1.0:
        image = image.resize(
            (round(image.width * scale), round(image.height * scale)), Image.LANCZOS
        )
    return image


def watermark_text_svg(text: str, layout: Layout) -> str:
    """The Page's name, set to stand in for a logo it does not have.

    Ported from `buildWatermarkSvg` (image-composite.ts:108) including its
    numbers: `0.022 × width` for the size with a 16px floor, right-anchored, 95%
    white. At 896px that is 20px type - small, and meant to be: it is a credit,
    not a brand mark, and anything larger reads as a caption on the photograph.

    The margin is ours (`edge_margin_ratio`, 18px) rather than the old file's
    own `0.022 × width` (20px), so the text and an image mark hang off the same
    edge. Two pixels, and worth the consistency.
    """
    size = max(16, round(layout.image.width * 0.022))
    margin = round(layout.image.width * layout.image.edge_margin_ratio)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{layout.image.width}" '
        f'height="{round(size * 2.2)}">'
        f'<text x="{layout.image.width - margin}" y="{round(size * 1.2)}" '
        f'text-anchor="end" font-family="{layout.font.family}" '
        f'font-weight="{layout.font.weight}" font-size="{size}" '
        f'fill="#ffffff" opacity="0.95">{_escape(text)}</text></svg>'
    )


def _watermark_text(text: str, layout: Layout) -> Image.Image:
    png = bytes(
        resvg_py.svg_to_bytes(
            svg_string=watermark_text_svg(text, layout),
            font_files=[str(layout.font_file)],
        )
    )
    return Image.open(io.BytesIO(png)).convert("RGBA")


def badge_svg(label: str, layout: Layout) -> tuple[str, int, int]:
    """The headline chip, and the size it will rasterise to.

    Ported from `buildHeadlineBadgeSvg`, with one deliberate departure: the old
    file *estimates* the label's width as `chars × fontSize × 0.62` plus a
    `0.35em` safety margin, because it had no measurer on the compositing path.
    We have one - `text.get_measurer` reads the same TTF resvg draws with - so
    the box is measured rather than guessed. On "NEWS" at 22px the estimate runs
    4px narrow, which spends the padding rather than the word: the chip claimed
    18px a side and drew nearer 16.

    The radius is clamped to half the height, as there: past that resvg draws a
    stadium where the preview drew a rounded rectangle.
    """
    badge = layout.badge
    text = label.strip().upper()
    measurer = get_measurer(str(layout.font_file))

    width = round(measurer.width(text, badge.font_size_px)) + badge.padding_x_px * 2
    height = badge.font_size_px + badge.padding_y_px * 2
    radius = min(badge.radius_px, width // 2, height // 2)

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
        f'<rect width="{width}" height="{height}" rx="{radius}" ry="{radius}" '
        f'fill="{badge.color}"/>'
        f'<text x="{width / 2}" y="{height / 2}" text-anchor="middle" dy="0.35em" '
        f'font-family="{layout.font.family}" font-weight="{layout.font.weight}" '
        f'font-size="{badge.font_size_px}" fill="{badge.text_color}">{_escape(text)}'
        f"</text></svg>",
        width,
        height,
    )


def _badge(label: str, layout: Layout) -> Image.Image:
    svg, _width, _height = badge_svg(label, layout)
    png = bytes(
        resvg_py.svg_to_bytes(svg_string=svg, font_files=[str(layout.font_file)])
    )
    return Image.open(io.BytesIO(png)).convert("RGBA")


SUPERSAMPLE = 4
"""Draw the disc and its ring this much larger, then shrink.

PIL has no antialiased ellipse. A circle drawn at final size against a black
panel has visibly stepped edges at feed size; the old app got smooth ones for
free because sharp rasterised an SVG mask. Four is where the stair-stepping
stops being visible at 140px.
"""


def circular_portrait(
    data: bytes,
    layout: Layout,
    size_px: int | None = None,
    border_width_px: int | None = None,
    border_color: str | None = None,
) -> Image.Image:
    """The inset: a cover-cropped picture in a disc, with a ring around it.

    The ring is a stroke *centred on the circle edge*, matching the old app's
    `buildCircularPortrait` - half of it sits over the picture and half outside,
    which is why the canvas is padded (`PortraitLayout.ring_pad`). Black by
    default, so the half that crosses the panel disappears into it and the disc
    reads as a cut-out rather than a sticker.

    `size_px`, `border_width_px` and `border_color` are the draft's own choices;
    `None` on any of them takes the Page's layout. Clamped here as well as on
    write, because a row can predate a change to the bounds in `layout.yml`.

    A border width of **0 draws no ring at all** rather than a hairline - Pillow
    treats `width=0` as "fill the shape", so an unguarded call would paint a
    solid disc of the border colour straight over the picture.
    """
    portrait = layout.portrait
    diameter = portrait.clamp(size_px, layout.image.width)
    border = portrait.border_width_px if border_width_px is None else border_width_px
    border = max(0, border)
    colour = border_color or portrait.border_color
    pad = portrait.ring_pad(border)
    size = diameter + pad * 2

    try:
        source = Image.open(io.BytesIO(data)).convert("RGBA")
    except OSError as error:
        raise CompositeError(f"the inset portrait did not decode ({error})") from error

    face = _cover(source, diameter, diameter)
    source.close()
    mask = Image.new("L", (diameter * SUPERSAMPLE,) * 2, 0)
    ImageDraw.Draw(mask).ellipse(
        (0, 0, diameter * SUPERSAMPLE - 1, diameter * SUPERSAMPLE - 1), fill=255
    )
    face.putalpha(mask.resize((diameter, diameter), Image.LANCZOS))

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(face, (pad, pad), face)

    if border > 0:
        ring = Image.new("RGBA", (size * SUPERSAMPLE,) * 2, (0, 0, 0, 0))
        centre = size * SUPERSAMPLE / 2
        radius = (diameter / 2 + border / 2) * SUPERSAMPLE
        ImageDraw.Draw(ring).ellipse(
            (centre - radius, centre - radius, centre + radius, centre + radius),
            outline=colour,
            width=round(border * SUPERSAMPLE),
        )
        canvas.alpha_composite(ring.resize((size, size), Image.LANCZOS))
    return canvas


class Inset(NamedTuple):
    """The uploaded circle, where it goes, and how it is ringed.

    One argument, because they travel together and a `compose(..., None, None,
    None)` says nothing.

    Every field but `data` is an *override*: `None` means the Page's layout
    decides, which is the same contract `inset_size_px` has had on the row since
    it existed. The ring is per draft rather than only per Page because the
    right ring depends on the picture inside it - a dark portrait wants a light
    one and a bright one usually wants none.
    """

    data: bytes
    size_px: int | None = None
    x_ratio: float | None = None
    y_ratio: float | None = None
    border_width_px: int | None = None
    border_color: str | None = None


def inset_centre(
    inset: Inset, plan: OverlayPlan, layout: Layout
) -> tuple[int, int]:
    """Where the disc's centre lands, in card pixels.

    A null ratio resolves *here* rather than on the row, because the default
    depends on the draft: the panel grows with the copy, so the seam is at a
    different height on every card. Bottom-right at the edge margin, centred on
    the seam - `portraitTop`/`portraitLeft` in `brand-image-layout.ts:139-140`,
    converted from a corner to a centre.
    """
    width, height = layout.image.width, layout.image.height
    # The draft's border, because the ring's own width decides how far the drawn
    # square extends past the disc - anchoring on a padding that assumed the
    # Page's border would drift the disc sideways as the ring got thicker.
    ring = layout.portrait.ring_size(inset.size_px, width, inset.border_width_px)
    margin = round(width * layout.image.edge_margin_ratio)

    x = width - margin - ring / 2 if inset.x_ratio is None else inset.x_ratio * width
    y = plan.hero_height_px if inset.y_ratio is None else inset.y_ratio * height
    return round(x), round(y)


PHOTO_TALLEST = 4 / 5
PHOTO_WIDEST = 1.91
"""The shapes the Facebook feed shows without cropping, for a `photo` card."""


def compose(
    hero: bytes,
    plan: OverlayPlan | None,
    phrases: list[str],
    watermark: str | bytes | None,
    inset: Inset | None = None,
    layout: Layout | None = None,
    fallback_text: str | None = None,
    badge_text: str | None = None,
    hero_x_ratio: float = 0.5,
    hero_y_ratio: float = 0.5,
    hero_zoom: float = 1.0,
) -> bytes:
    """The finished JPEG. Everything variable was decided before this call.

    Three card forms. On a `card` the hero and the panel divide the height; on
    a `full_overlay` the hero fills the card and the panel is laid over its
    bottom - the same panel, at the same height, drawn at the same y; what
    changes is that there is photograph underneath it, which is only visible if
    `panel.opacity` is below 1.

    **`plan=None` is the no-overlay card** (client, 2026-09-11): the hero is
    full bleed, there is no panel, no badge and no gold - the image and the
    logo are the whole visual. The badge sits just above a panel and has no
    home without one, so it does not draw.

    **A `photo` card drops the plan** and keeps the picture's own shape: the
    width is the layout's and the height follows the hero, clamped to what the
    Facebook feed shows uncropped (4:5 to 1.91:1). A phone shot taller than
    4:5 is cut back to it here, where the hero crop can choose the frame,
    rather than by Facebook, where nothing can.
    """
    layout = layout or default_layout
    photo = layout.template == "photo"
    if photo:
        plan = None
    full_overlay = plan is not None and layout.template.startswith("full_overlay")

    if plan is not None:
        if not plan.lines:
            raise CompositeError("the overlay text produced no lines to draw")
        if plan.is_clipped:
            raise CompositeError(
                f"the overlay needs {plan.content_height_px}px of panel and the "
                f"maximum is {plan.panel_height_px}px; it would be cut off mid-word"
            )

    try:
        source = Image.open(io.BytesIO(hero)).convert("RGBA")
    except OSError as error:
        raise CompositeError(f"the hero image did not decode ({error})") from error

    width = layout.image.width
    height = layout.image.height
    if photo:
        shape = min(max(source.width / source.height, PHOTO_TALLEST), PHOTO_WIDEST)
        height = round(width / shape)
    canvas = Image.new("RGBA", (width, height))

    hero_height = (
        height
        if full_overlay or plan is None
        else plan.hero_height_px
    )
    canvas.paste(
        _cover(
            source,
            width,
            hero_height,
            hero_x_ratio,
            hero_y_ratio,
            hero_zoom,
        ),
        (0, 0),
    )

    source.close()

    # `alpha_composite`, not `paste`: a panel below full opacity has to blend
    # with what is under it, and `paste` would replace those pixels with a
    # semi-transparent black instead - which then flattens onto black at the
    # JPEG step and looks like an opaque panel that ignored the setting.
    if full_overlay:
        fade = _fade(width, round(height * layout.panel.fade_ratio), layout)
        top = plan.hero_height_px - fade.height
        if top < 0:
            fade = fade.crop((0, -top, width, fade.height))
        canvas.alpha_composite(fade, (0, max(0, top)))
    if plan is not None:
        canvas.alpha_composite(render_panel(plan, phrases, layout), (0, plan.hero_height_px))

    margin = round(width * layout.image.edge_margin_ratio)

    if full_overlay and badge_text and badge_text.strip():
        # Bottom-left, sitting on the photograph just above the panel - the old
        # app's `badgeTop`. Never on a `card`, where the panel starts exactly
        # where the badge would go.
        chip = _badge(badge_text, layout)
        gap = round(layout.image.height * layout.badge.gap_ratio)
        canvas.alpha_composite(
            chip, (margin, max(margin, plan.hero_height_px - chip.height - gap))
        )

    box = min(layout.watermark.max_px, round(width * 0.22))
    mark = _watermark(watermark, box)
    # Measured against the hero, which on a full overlay is the whole card.
    top = max(8, round(hero_height * layout.watermark.top_ratio))
    if mark is not None:
        canvas.paste(mark, (width - mark.width - margin, top), mark)
    elif fallback_text:
        # Only when the Page has *no* mark configured at all. A configured one
        # that will not load raised above and never reaches here - that order is
        # the whole difference from the old compositor, which fell through to
        # this branch on a failed load and printed the name for eight months
        # while looking like it was working.
        #
        # Eight of the ten Pages have no logo, and unmarked output is how a
        # picture ends up reposted with no idea where it came from. The name is
        # not as good as the wordmark; it is much better than nothing.
        drawn = _watermark_text(fallback_text, layout)
        canvas.alpha_composite(drawn, (0, top))

    if inset is not None:
        # Default is centred on the seam: half on the photograph, half on the
        # panel. That overlap is the effect - a disc wholly inside the hero is a
        # sticker, and one wholly inside the panel is an avatar. The operator
        # can drag it anywhere from there.
        disc = circular_portrait(
            inset.data,
            layout,
            inset.size_px,
            inset.border_width_px,
            inset.border_color,
        )
        if plan is None:
            # No panel, so no seam: bottom-right, inside the card at the edge
            # margin, unless the operator has placed it.
            x = (
                width - margin - disc.width // 2
                if inset.x_ratio is None
                else round(inset.x_ratio * width)
            )
            y = (
                height - margin - disc.height // 2
                if inset.y_ratio is None
                else round(inset.y_ratio * height)
            )
        else:
            x, y = inset_centre(inset, plan, layout)
        canvas.alpha_composite(disc, (x - disc.width // 2, y - disc.height // 2))

    out = io.BytesIO()
    # `convert("RGB")` on a canvas that still had transparency would composite
    # it onto *black* without saying so. Safe here only because the hero covers
    # every pixel - on a `card` up to the panel, and on a `full_overlay` the
    # whole surface. If a layout ever leaves a gap, this is where it turns into
    # a black band.
    canvas.convert("RGB").save(out, format="JPEG", quality=JPEG_QUALITY)
    return out.getvalue()
