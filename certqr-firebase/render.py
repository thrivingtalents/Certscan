"""Certificate rendering: template processing, name stamping, previews and QR codes."""
import gc
import io
import json
import re
import threading
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject
from reportlab import rl_config
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.lib.colors import HexColor
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

FONT_DIR = Path(__file__).resolve().parent / "static" / "fonts"

# ReportLab writes images as ASCII85 text by default, and without its optional C speed-up that encoding runs in
# plain Python: about a second for every certificate made from a full-size design. Binary streams are faster
# and about 20% smaller, and every PDF reader opens them.
rl_config.useA85 = 0

# key -> (label shown in admin, ttf file, css font-family used in the editor preview, group)
FONTS = {
    "poppins-bold":       ("Poppins Bold", "Poppins-Bold.ttf", "CQ Poppins Bold", "Modern"),
    "poppins-medium":     ("Poppins Medium", "Poppins-Medium.ttf", "CQ Poppins Medium", "Modern"),
    "poppins-regular":    ("Poppins Regular", "Poppins-Regular.ttf", "CQ Poppins Regular", "Modern"),
    "montserrat-bold":    ("Montserrat Bold", "Montserrat-Bold.ttf", "CQ Montserrat Bold", "Modern"),
    "montserrat-medium":  ("Montserrat Medium", "Montserrat-Medium.ttf", "CQ Montserrat Medium", "Modern"),
    "raleway-semibold":   ("Raleway SemiBold", "Raleway-SemiBold.ttf", "CQ Raleway SemiBold", "Modern"),
    "serif-bold":         ("Serif Bold", "DejaVuSerif-Bold.ttf", "CQ Serif Bold", "Elegant serif"),
    "serif-regular":      ("Serif Regular", "DejaVuSerif.ttf", "CQ Serif Regular", "Elegant serif"),
    "serif-italic":       ("Serif Italic", "DejaVuSerif-Italic.ttf", "CQ Serif Italic", "Elegant serif"),
    "playfair-bold":      ("Playfair Display Bold", "PlayfairDisplay-Bold.ttf", "CQ Playfair Bold", "Elegant serif"),
    "playfair-italic":    ("Playfair Display Italic", "PlayfairDisplay-Italic.ttf", "CQ Playfair Italic", "Elegant serif"),
    "cinzel-bold":        ("Cinzel Bold (capitals)", "Cinzel-Bold.ttf", "CQ Cinzel Bold", "Elegant serif"),
    "lora-italic":        ("Lora Italic", "Lora-Italic.ttf", "CQ Lora Italic", "Elegant serif"),
    "great-vibes":        ("Great Vibes", "GreatVibes-Regular.ttf", "CQ Great Vibes", "Script / curvy"),
    "pinyon-script":      ("Pinyon Script", "PinyonScript-Regular.ttf", "CQ Pinyon Script", "Script / curvy"),
    "allura":             ("Allura", "Allura-Regular.ttf", "CQ Allura", "Script / curvy"),
    "dancing-script":     ("Dancing Script Bold", "DancingScript-Bold.ttf", "CQ Dancing Script", "Script / curvy"),
}
DEFAULT_FONT = "poppins-bold"
UPLOADED_PREFIX = "up-"
# folder holding uploaded fonts as <key>.ttf; set by the app at start-up
UPLOAD_FONT_DIR = None

A4_LONG = 841.89  # points
MAX_IMAGE_EDGE = 3508  # px, A4 at 300 dpi

_registered = set()


class FontError(ValueError):
    pass


def font_path(key):
    """The .ttf file for a font key, or None if there's no such font (e.g. an uploaded font was deleted)."""
    if key in FONTS:
        return FONT_DIR / FONTS[key][1]
    if key and key.startswith(UPLOADED_PREFIX) and UPLOAD_FONT_DIR and re.fullmatch(r"up-[0-9a-f]{12}", key):
        path = Path(UPLOAD_FONT_DIR) / f"{key}.ttf"
        if path.exists():
            return path
    return None


def _font(key):
    path = font_path(key)
    if path is None:
        key, path = DEFAULT_FONT, font_path(DEFAULT_FONT)
    name = "CQ-" + key
    if name not in _registered:
        pdfmetrics.registerFont(TTFont(name, str(path)))
        _registered.add(name)
    return name


def check_font(data):
    """Make sure an uploaded file is a font the PDF maker can use. Returns the font's own name."""
    if data[:4] == b"OTTO":
        raise FontError("This .otf font uses PostScript outlines, which can't be embedded in the PDF. "
                        "Use the .ttf version of the font instead.")
    if data[:4] in (b"wOFF", b"wOF2"):
        raise FontError("That's a web font (.woff). Upload the .ttf version instead.")
    if data[:4] not in (b"\x00\x01\x00\x00", b"true"):
        raise FontError("That doesn't look like a font file. Upload a .ttf file.")
    try:
        face = TTFont("check", io.BytesIO(data)).face
    except Exception as exc:  # noqa: BLE001
        raise FontError("This font can't be used in the PDF. Try another copy of it, as a .ttf file.") from exc
    missing = [c for c in "ABCabc" if ord(c) not in face.charToGlyph]
    if missing:
        raise FontError("This font has no ordinary letters (A–Z), so it can't print names.")
    return (face.name or b"").decode("latin-1", "ignore") if isinstance(face.name, bytes) else str(face.name or "")


class TemplateError(ValueError):
    pass


# ---------------------------------------------------------------- templates

def process_template(upload_bytes, filename, dest_dir, stem):
    """Validate an uploaded design and store a normalised copy plus a PNG preview.

    Returns dict(template_file, template_kind, page_w, page_h, preview_file).
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext == "pdf":
        try:
            reader = PdfReader(io.BytesIO(upload_bytes))
            if reader.is_encrypted:
                raise TemplateError("This PDF is password-protected. Upload an unlocked copy.")
            writer = PdfWriter()
            # pypdf 7 only lets a page's content be rewritten once it belongs to a writer
            page = writer.add_page(reader.pages[0])
            page.transfer_rotation_to_content()
            buf = io.BytesIO()
            writer.write(buf)
        except TemplateError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TemplateError(f"Could not read that PDF ({exc.__class__.__name__}).") from exc
        pdf_bytes = buf.getvalue()
        tpl = dest_dir / f"{stem}.pdf"
        tpl.write_bytes(pdf_bytes)
        box = PdfReader(io.BytesIO(pdf_bytes)).pages[0].mediabox
        page_w, page_h = float(box.width), float(box.height)
        preview = pdf_to_png(pdf_bytes, width=1600)
        kind = "pdf"
    elif ext in ("png", "jpg", "jpeg", "webp"):
        try:
            img = Image.open(io.BytesIO(upload_bytes))
            img.load()
        except Exception as exc:  # noqa: BLE001
            raise TemplateError("That file doesn't look like a valid image.") from exc
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            bg = Image.new("RGB", img.size, "white")
            bg.paste(img, mask=img.split()[-1])
            img = bg
        else:
            img = img.convert("RGB")
        if max(img.size) > MAX_IMAGE_EDGE:
            img.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.LANCZOS)
        if min(img.size) < 400:
            raise TemplateError("Image is too small. Use at least 1600 px wide for a sharp certificate.")
        tpl = dest_dir / f"{stem}.jpg"
        img.save(tpl, "JPEG", quality=92, optimize=True)
        w, h = img.size
        scale = A4_LONG / max(w, h)
        page_w, page_h = w * scale, h * scale
        prev = img.copy()
        prev.thumbnail((1600, 1600), Image.LANCZOS)
        out = io.BytesIO()
        prev.save(out, "PNG", optimize=True)
        preview = out.getvalue()
        kind = "image"
    else:
        raise TemplateError("Upload a PNG, JPG or PDF file.")

    prev_path = dest_dir / f"{stem}-preview.png"
    prev_path.write_bytes(preview)
    return {
        "template_file": tpl.name,
        "template_kind": kind,
        "page_w": round(page_w, 2),
        "page_h": round(page_h, 2),
        "preview_file": prev_path.name,
    }


# ---------------------------------------------------------------- names

def format_name(name, case="as_typed"):
    name = re.sub(r"\s+", " ", (name or "")).strip()
    if case == "upper":
        return name.upper()
    if case == "title":
        # keep particles like "bin", "binti", "a/l", "van" lowercase when they're not first
        small = {"bin", "binti", "bt", "bte", "a/l", "a/p", "van", "von", "de", "da", "al"}
        parts = []
        for i, w in enumerate(name.split(" ")):
            lw = w.lower()
            parts.append(lw if (i and lw in small) else "-".join(p[:1].upper() + p[1:].lower() for p in w.split("-")))
        return " ".join(parts)
    return name


TWO_LINE_SCALE = 0.8   # a name split over two lines is set a little smaller so the block stays compact
LINE_SPACING = 1.15    # baseline-to-baseline distance, as a multiple of the font size


def split_name(text, measure):
    """Split text into two lines whose longer line is as short as possible.

    Breaks at a space when there is one; a single long word is broken between letters.
    measure(s) returns the width of s.
    """
    words = text.split(" ")
    if len(words) > 1:
        cands = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))]
    else:
        cands = [(text[:i], text[i:]) for i in range(1, len(text))]
    return list(min(cands, key=lambda pair: max(measure(pair[0]), measure(pair[1]))))


def name_lines(text, font, size, max_w):
    """Return (lines, font_size): one line if the name fits, otherwise two lines, shrunk if still too wide."""
    width = pdfmetrics.stringWidth(text, font, size)
    if width <= max_w:
        return [text], size
    if len(text) < 2:
        return [text], size * max_w / width
    lines = split_name(text, lambda s: pdfmetrics.stringWidth(s, font, size))
    size2 = size * TWO_LINE_SCALE
    widest = max(pdfmetrics.stringWidth(s, font, size2) for s in lines)
    return lines, size2 * min(1, max_w / widest)


# the session settings a participant can have their own copy of
LAYOUT_KEYS = ("name_x", "name_y", "name_w", "name_size", "name_font", "name_color", "name_align", "name_case")


def with_layout(ev, layout):
    """The session's settings with one participant's own name layout on top.

    layout is that participant's stored JSON (or a dict); empty means they follow the session's design.
    """
    if not layout:
        return ev
    if isinstance(layout, str):
        try:
            layout = json.loads(layout)
        except ValueError:
            return ev
    if not isinstance(layout, dict):
        return ev
    merged = dict(ev)
    merged.update({k: layout[k] for k in LAYOUT_KEYS if layout.get(k) is not None})
    return merged


def _draw_text_layer(c, ev, name):
    W, H = ev["page_w"], ev["page_h"]
    font = _font(ev["name_font"])
    text = format_name(name, ev["name_case"])
    max_w = ev["name_w"] * W
    lines, size = name_lines(text, font, max(4.0, ev["name_size"] * H), max_w)
    asc, desc = pdfmetrics.getAscentDescent(font, size)
    cx = ev["name_x"] * W
    cy = H - ev["name_y"] * H
    lead = size * LINE_SPACING
    try:
        c.setFillColor(HexColor(ev["name_color"]))
    except Exception:  # noqa: BLE001
        c.setFillColor(HexColor("#1E2A4A"))
    c.setFont(font, size)
    align = ev["name_align"]
    for i, line in enumerate(lines):
        # the lines are centred as a block on the name box's middle, so a long name that wraps onto
        # two lines stays in the same place as a short one instead of climbing up the page
        baseline = cy + lead * ((len(lines) - 1) / 2 - i) - (asc + desc) / 2
        if align == "left":
            c.drawString(cx - max_w / 2, baseline, line)
        elif align == "right":
            c.drawRightString(cx + max_w / 2, baseline, line)
        else:
            c.drawCentredString(cx, baseline, line)


def render_certificate(ev, name, template_dir, layout=None):
    """Return PDF bytes for one participant. layout: their own name layout, if they have one."""
    out = io.BytesIO()
    case = with_layout(ev, layout)["name_case"]
    render_many(ev, [(name, layout)], template_dir, out, title=f"Certificate - {format_name(name, case)}")
    # For a JPEG design (every uploaded PNG/JPG is stored as one) reportlab leaves the decoded picture, about
    # 30 MB for an A4 design, in a reference cycle that Python clears only now and then. Making a few hundred
    # imported certificates in a row then piled up gigabytes and the server ran out of memory. Clearing it
    # here keeps memory flat for about 5% more time per certificate.
    gc.collect()
    return out.getvalue()


def render_many(ev, names, template_dir, out, title=None):
    """Write one PDF with a certificate page per name to the file object out.

    Each item of names is a name, or (name, layout) for a participant with their own name layout.
    The design is stored once and shared by every page, so a few hundred pages stay small.
    """
    if not ev["template_file"]:
        raise TemplateError("This session has no certificate template yet.")
    W, H = ev["page_w"], ev["page_h"]
    tpl_path = Path(template_dir) / ev["template_file"]
    title = title or f"Certificates - {ev['name']}"
    buf = io.BytesIO() if ev["template_kind"] == "pdf" else out
    c = canvas.Canvas(buf, pagesize=(W, H))
    c.setTitle(title)
    c.setAuthor(ev["name"])
    if ev["template_kind"] == "image":
        # draw the design once as a reusable form; drawing the image on every page re-hashes it each time
        c.beginForm("design")
        c.drawImage(ImageReader(str(tpl_path)), 0, 0, width=W, height=H)
        c.endForm()
    for item in names:
        name, layout = item if isinstance(item, tuple) else (item, None)
        if ev["template_kind"] == "image":
            c.doForm("design")
        _draw_text_layer(c, with_layout(ev, layout), name)
        c.showPage()
    c.save()
    if ev["template_kind"] != "pdf":
        return

    # PDF designs: the design is stored once as a reusable drawing (a form) and each name gets its own page that
    # draws it, with the name layer merged on top. Merging the design page itself into each page made pypdf
    # re-read every drawing command of the design, about a second per certificate for a detailed Canva PDF.
    # (Adding the design page for every name would make pypdf share one page object, so every page would show
    # every name.)
    writer = PdfWriter()
    design = _design_form(writer, PdfReader(str(tpl_path)).pages[0])
    for overlay in PdfReader(io.BytesIO(buf.getvalue())).pages:
        page = writer.add_blank_page(W, H)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/CQDesign"): design})})
        draw = DecodedStreamObject()
        draw.set_data(b"q /CQDesign Do Q\n")
        page[NameObject("/Contents")] = writer._add_object(draw)
        page.merge_page(overlay)
    writer.add_metadata({"/Title": title})
    writer.write(out)


def _design_form(writer, page):
    """Copy a design page into writer as a form that pages can draw. Returns its reference."""
    contents = page.get_contents()
    box = page.mediabox
    form = DecodedStreamObject()
    form.set_data(contents.get_data() if contents is not None else b"")
    resources = page.get("/Resources")
    form.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject(FloatObject(v) for v in (box.left, box.bottom, box.right, box.top)),
        NameObject("/Resources"): resources.get_object().clone(writer) if resources is not None else DictionaryObject(),
    })
    return writer._add_object(form.flate_encode())


# PDFium is not thread-safe: two threads calling it at once, even on different documents, can crash or hang.
# gunicorn runs several request threads per worker, so a hall of people checking their name preview at the same
# moment could leave a worker with every thread stuck and the site hanging for anyone routed to it.
_PDFIUM_LOCK = threading.Lock()


def _pdf_image(pdf_bytes, width):
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(pdf_bytes)
        try:
            page = pdf[0]
            bitmap = page.render(scale=width / page.get_width())
            img = bitmap.to_pil().convert("RGB")  # copies the pixels, so they outlive the bitmap
            bitmap.close()
            page.close()
            return img
        finally:
            pdf.close()


def pdf_to_png(pdf_bytes, width=1200):
    out = io.BytesIO()
    _pdf_image(pdf_bytes, width).save(out, "PNG", optimize=True)
    return out.getvalue()


def pdf_to_jpeg(pdf_bytes, width=1000):
    """A quick-to-download picture of the first page, for showing on phones (about a quarter of a PNG's size)."""
    out = io.BytesIO()
    _pdf_image(pdf_bytes, width).save(out, "JPEG", quality=85, progressive=True)
    return out.getvalue()


# ---------------------------------------------------------------- QR codes

QR_LOGO = Path(__file__).resolve().parent / "static" / "brand" / "logo.png"
QR_LOGO_WIDTH = 0.40   # share of the code's width taken by the white box with the logo
_qr_logo_cache = {}


def qr_matrix(data):
    # level H: up to 30% of the code can be covered and it still scans, which leaves room for the logo
    w = QrCodeWidget(data, barLevel="H")
    w.qr.make()
    return [[bool(v) for v in row] for row in w.qr.modules]


def _qr_logo():
    """The logo as RGBA, cropped to its visible part, and as a base64 PNG for the SVG."""
    if "img" not in _qr_logo_cache:
        import base64
        img = Image.open(QR_LOGO).convert("RGBA")
        img = img.crop(img.getbbox() or (0, 0, img.width, img.height))
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        _qr_logo_cache["img"] = img
        _qr_logo_cache["b64"] = base64.b64encode(buf.getvalue()).decode("ascii")
    return _qr_logo_cache["img"], _qr_logo_cache["b64"]


def _qr_logo_box(n):
    """(x, y, w, h) in modules: a box in the middle of an n x n code, wide enough for the logo with a
    margin, and centred exactly on the grid. Modules under it are left out."""
    img, _ = _qr_logo()
    bw = max(7, round(n * QR_LOGO_WIDTH))
    if (n - bw) % 2:
        bw += 1
    bh = round((bw - 2) * img.height / img.width) + 2
    if (n - bh) % 2:
        bh += 1
    return (n - bw) // 2, (n - bh) // 2, bw, bh


def qr_png(data, box=16, border=4, fg=(3, 25, 102), bg=(255, 255, 255)):
    m = qr_matrix(data)
    n = len(m)
    lx, ly, lw, lh = _qr_logo_box(n)
    size = (n + border * 2) * box
    img = Image.new("RGB", (size, size), bg)
    draw = ImageDraw.Draw(img)
    for r, row in enumerate(m):
        for col, dark in enumerate(row):
            if dark and not (lx <= col < lx + lw and ly <= r < ly + lh):
                x0, y0 = (col + border) * box, (r + border) * box
                draw.rectangle([x0, y0, x0 + box - 1, y0 + box - 1], fill=fg)
    logo, _ = _qr_logo()
    pad = box  # one module of white around the logo
    room_w, room_h = lw * box - 2 * pad, lh * box - 2 * pad
    scale = min(room_w / logo.width, room_h / logo.height)
    pic = logo.resize((max(1, round(logo.width * scale)), max(1, round(logo.height * scale))), Image.LANCZOS)
    px = (lx + border) * box + (lw * box - pic.width) // 2
    py = (ly + border) * box + (lh * box - pic.height) // 2
    img.paste(pic, (px, py), pic)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def qr_svg(data, border=4, fg="#031966"):
    m = qr_matrix(data)
    n0 = len(m)
    lx, ly, lw, lh = _qr_logo_box(n0)
    n = n0 + border * 2
    d = "".join(f"M{c + border} {r + border}h1v1h-1z" for r, row in enumerate(m) for c, v in enumerate(row)
                if v and not (lx <= c < lx + lw and ly <= r < ly + lh))
    _, b64 = _qr_logo()
    x, y = lx + border, ly + border
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="#fff"/><path d="{d}" fill="{fg}"/>'
            f'<image x="{x + 1}" y="{y + 1}" width="{lw - 2}" height="{lh - 2}" preserveAspectRatio="xMidYMid meet" '
            f'href="data:image/png;base64,{b64}"/></svg>')


# ---------------------------------------------------------------------------- QR poster (PDF) and slide (PowerPoint)
NAVY, NAVY2, ORANGE = (3, 25, 102), (48, 66, 129), (255, 167, 30)
POSTER_HEADING = ("Scan to get your", "E-Certificate")


def _rgb(c):
    return tuple(v / 255 for v in c)


def _draw_qr(c, data, x, y, size):
    """The QR code with the logo in the middle, drawn as shapes so it stays sharp at any print size.
    (x, y) is the bottom-left corner; size the width of the code without a quiet zone."""
    m = qr_matrix(data)
    n = len(m)
    lx, ly, lw, lh = _qr_logo_box(n)
    mod = size / n
    c.setFillColorRGB(*_rgb(NAVY))
    path = c.beginPath()
    for r, row in enumerate(m):
        col = 0
        while col < n:
            if row[col] and not (lx <= col < lx + lw and ly <= r < ly + lh):
                start = col
                while col < n and row[col] and not (lx <= col < lx + lw and ly <= r < ly + lh):
                    col += 1
                # a hair taller than a module, so viewers don't show thin lines between rows
                path.rect(x + start * mod, y + size - (r + 1) * mod - 0.15, (col - start) * mod, mod + 0.15)
            else:
                col += 1
    c.drawPath(path, stroke=0, fill=1, fillMode=1)  # non-zero: the slight overlaps stay filled
    logo, _ = _qr_logo()
    room_w, room_h = (lw - 2) * mod, (lh - 2) * mod
    scale = min(room_w / logo.width, room_h / logo.height)
    w, h = logo.width * scale, logo.height * scale
    cx, cy = x + (lx + lw / 2) * mod, y + size - (ly + lh / 2) * mod
    c.drawImage(ImageReader(logo), cx - w / 2, cy - h / 2, w, h, mask="auto")


def _fit(text, font, size, width, smallest=10):
    """The font size at which text fits in width, no bigger than size."""
    w = pdfmetrics.stringWidth(text, font, size)
    return size if w <= width else max(smallest, size * width / w)


def _wrap(text, font, size, width, max_lines=3):
    """Lines of text that fit in width, shrinking the size until they fit in max_lines. Returns (lines, size)."""
    from reportlab.lib.utils import simpleSplit
    while True:
        lines = simpleSplit(text, font, size, width)
        if len(lines) <= max_lines or size <= 10:
            return lines, size
        size -= 1


def qr_poster_pdf(ev, link):
    """The QR poster as an A4 PDF, portrait or landscape as set on the QR page."""
    land = ev["qr_layout"] == "landscape"
    W, H = (A4_LONG, 595.28) if land else (595.28, A4_LONG)
    bold, medium, serif = _font("poppins-bold"), _font("poppins-medium"), _font("serif-bold")
    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=(W, H))
    c.setTitle(f"QR poster - {ev['name']}")
    c.setAuthor("Thriving Talents")
    c.setFillColorRGB(*_rgb(NAVY))
    c.rect(0, 0, W, H, stroke=0, fill=1)
    code = ev["access_code"] or ""

    if land:
        card = 380
        text_x, text_w = 58, W - 58 - card - 58 - 40
    else:
        card = 370
        text_x, text_w = 60, W - 120
    name_lines, name_size = _wrap(ev["name"], bold, 22, text_w)
    head_size = min(_fit(POSTER_HEADING[1], serif, 46, text_w), _fit(POSTER_HEADING[0], serif, 46, text_w))
    code_size = 15
    parts = [(len(name_lines) * name_size * 1.3), 18, head_size * 2.4]
    if code:
        parts += [24, code_size + 20]

    def draw_text(top, align):
        y = top
        c.setFillColorRGB(1, 1, 1)
        c.setFont(bold, name_size)
        for line in name_lines:
            y -= name_size * 1.3
            (c.drawCentredString(W / 2, y + name_size * 0.3, line) if align == "center"
             else c.drawString(text_x, y + name_size * 0.3, line))
        y -= 18
        c.setFont(serif, head_size)
        for line in POSTER_HEADING:
            y -= head_size * 1.2
            (c.drawCentredString(W / 2, y + head_size * 0.25, line) if align == "center"
             else c.drawString(text_x, y + head_size * 0.25, line))
        if code:
            y -= 24
            label = "Attendance code: "
            lw = pdfmetrics.stringWidth(label, medium, code_size) + pdfmetrics.stringWidth(code, bold, code_size)
            pw, ph = lw + 32, code_size + 20
            px = W / 2 - pw / 2 if align == "center" else text_x
            c.setFillColorRGB(*_rgb(NAVY2))
            c.roundRect(px, y - ph, pw, ph, 10, stroke=0, fill=1)
            c.setFillColorRGB(1, 1, 1)
            c.setFont(medium, code_size)
            c.drawString(px + 16, y - ph + 13, label)
            c.setFillColorRGB(*_rgb(ORANGE))
            c.setFont(bold, code_size)
            c.drawString(px + 16 + pdfmetrics.stringWidth(label, medium, code_size), y - ph + 13, code)
            y -= ph
        return y

    def draw_card(x, y):
        c.setFillColorRGB(1, 1, 1)
        c.roundRect(x, y, card, card, 22, stroke=0, fill=1)
        pad = 24
        _draw_qr(c, link, x + pad, y + pad, card - 2 * pad)

    if land:
        text_h = sum(parts)
        draw_text(H / 2 + text_h / 2, "left")
        draw_card(W - 58 - card, H / 2 - card / 2)
    else:
        total = sum(parts) + 34 + card
        top = H / 2 + total / 2
        draw_card(W / 2 - card / 2, top - sum(parts) - 34 - card)
        draw_text(top, "center")
    c.showPage()
    c.save()
    return out.getvalue()


def qr_slide_pptx(ev, link):
    """A 16:9 PowerPoint slide with the QR code, to show on screen at the event. The text stays editable."""
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR
    from pptx.util import Inches, Pt

    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    prs.core_properties.title = f"QR code - {ev['name']}"
    prs.core_properties.author = "Thriving Talents"
    slide = prs.slides.add_slide(prs.slide_layouts[6])  # blank
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = RGBColor(*NAVY)

    card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(6.73), Inches(0.85), Inches(5.8), Inches(5.8))
    card.adjustments[0] = 0.06
    card.fill.solid()
    card.fill.fore_color.rgb = RGBColor(255, 255, 255)
    card.line.fill.background()
    card.shadow.inherit = False
    card.name = "QR card"
    pic = slide.shapes.add_picture(io.BytesIO(qr_png(link, box=20, border=1)),
                                   Inches(7.03), Inches(1.15), Inches(5.2), Inches(5.2))
    pic.name = "QR code"

    box = slide.shapes.add_textbox(Inches(0.8), Inches(0.85), Inches(5.6), Inches(5.8))
    box.name = "Text"
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE

    def run(par, text, size, font="Poppins", bold=False, color=(255, 255, 255)):
        r = par.add_run()
        r.text = text
        r.font.size, r.font.name, r.font.bold = Pt(size), font, bold
        r.font.color.rgb = RGBColor(*color)
        return r

    name = ev["name"]
    p = tf.paragraphs[0]
    run(p, name, 26 if len(name) <= 50 else 20, bold=True)
    for i, line in enumerate(POSTER_HEADING):
        p = tf.add_paragraph()
        p.space_before = Pt(14 if i == 0 else 0)
        run(p, line, 44, font="Georgia", bold=True)
    if ev["access_code"]:
        p = tf.add_paragraph()
        p.space_before = Pt(28)
        run(p, "Attendance code: ", 24)
        run(p, ev["access_code"], 24, bold=True, color=ORANGE)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()
