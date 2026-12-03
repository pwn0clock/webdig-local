"""Local PDF parsing with page references.

Phase-1 finding: pypdfium2 found every probe passage on the right page and was 40-50x faster than
pdfplumber, which lost passages in two-column text but is the only one that returns ruled tables as
rows. So: pypdfium2 for text, pdfplumber only on pages that carry a table caption."""
from __future__ import annotations
import io, os, re, shutil, subprocess, tempfile, time
from pathlib import Path
from .document import Doc, Block, parse_ref, ids_in
from . import config, safety

HEAD_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([A-Z][^\n]{2,70})$")
CAP_RE = re.compile(r"^(Table|TABLE)\s+(\d+)\s*[:.]")
REFS_RE = re.compile(r"^\s*(\d{1,2}\.?\s+)?(references|bibliography|literature cited|works cited)\s*$", re.I)
BYLINE_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z]\.)?\s+[A-Z][\w-]+[*†‡§,]")

def _page_texts(data: bytes) -> tuple[list[str], dict, list[int]]:
    import pypdfium2
    from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

    pages, sparse = [], []
    with pypdfium2.PdfDocument(data) as pdf:
        meta = {k.lower(): v for k, v in pdf.get_metadata_dict().items() if v}
        for i in range(len(pdf)):
            page = pdf[i]
            textpage = page.get_textpage()
            try:
                raw = textpage.get_text_range().replace("\r\n", "\n").replace("\r", "\n")
                text = raw.replace(chr(0xfffe), "").replace(chr(2), "")
                pages.append(text)
                if len(text.strip()) < 1200:
                    area = max(1, page.get_width() * page.get_height())
                    for obj in page.get_objects(filter=[FPDF_PAGEOBJ_IMAGE]):
                        x0, y0, x1, y1 = obj.get_bounds() if hasattr(obj, "get_bounds") else obj.get_pos()
                        if (x1 - x0) * (y1 - y0) >= area * 0.4:
                            sparse.append(i)
                            break
            finally:
                textpage.close()
                page.close()
    return pages, meta, sparse


def _ocr(data: bytes, indices: list[int], deadline: float | None) -> dict[int, str]:
    import pypdfium2

    cfg = config.load()["pdf"]
    assets = os.environ.get("WEBDIG_TESSDATA")
    bundled = Path(__file__).with_name("tessdata")
    if not assets and (bundled / "eng.traineddata").is_file():
        assets = str(bundled)
    params = ["--tessdata-dir", assets] if assets else []
    output = {}
    with tempfile.TemporaryDirectory() as td, pypdfium2.PdfDocument(data) as pdf:
        for i in indices[:cfg["ocr_max_pages"]]:
            seconds = cfg["ocr_timeout"]
            if deadline is not None:
                seconds = min(seconds, deadline - time.time())
                if seconds < 0.5:
                    break
            page = pdf[i]
            img = Path(td) / "page.png"
            try:
                bitmap = page.render(scale=min(3, 2600 / max(page.get_width(), page.get_height())))
                try:
                    bitmap.to_pil().save(img)
                finally:
                    bitmap.close()
            finally:
                page.close()
            try:
                result = subprocess.run(["tesseract", str(img), "-", *params, "--psm", "3"],
                                        capture_output=True, text=True, timeout=seconds,
                                        env={**os.environ, "OMP_THREAD_LIMIT": "1"})
                if result.returncode == 0 and result.stdout.strip():
                    output[i] = result.stdout
            except subprocess.TimeoutExpired:
                continue
    return output


def _paragraphs(page_text: str) -> list[str]:
    """Rebuild paragraphs from line-broken page text."""
    paras, cur = [], []
    lines = page_text.split("\n")
    widths = sorted(len(l) for l in lines if l.strip())
    full = widths[int(len(widths) * 0.8)] if widths else 0
    def flush():
        if cur:
            paras.append(" ".join(cur))
            cur.clear()
    for ln in lines:
        s = ln.strip()
        if not s:
            flush()
            continue
        if HEAD_RE.match(s) or CAP_RE.match(s) or REFS_RE.match(s):
            flush()
            paras.append(s)
            continue
        if cur and cur[-1].endswith("-") and s[:1].islower():
            cur[-1] = cur[-1][:-1] + s           # de-hyphenate across the line break
        else:
            cur.append(s)
        if len(s) < 0.6 * full and re.search(r"[.!?:][\"”’)]?$", s):   # short line ending a sentence
            flush()
    flush()
    out = []
    for p in paras:                               # cap block size at sentence boundaries
        while len(p) > 900:
            cut = max(p.rfind(". ", 300, 800), p.rfind("? ", 300, 800))
            cut = cut + 1 if cut > 0 else 800
            out.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            out.append(p)
    return out


def _shared_page_title(lines: list[str]) -> str:
    """Recover a headline following the preceding article's correspondence note."""
    if not lines or "©" not in lines[0]:
        return ""
    for index, line in enumerate(lines):
        if not line.startswith("Correspondence and requests for materials"):
            continue
        title = []
        for part in lines[index + 1:index + 6]:
            if BYLINE_RE.match(part):
                candidate = " ".join(title)
                if 4 <= len(candidate.split()) <= 24 and candidate[:1].isupper():
                    return candidate
                break
            if len(part) > 75 or part.endswith("."):
                break
            title.append(part)
    return ""


def extract(data: bytes, url: str, *, deadline=None) -> Doc:
    cfg = config.load()["pdf"]
    doc = Doc(url=url, final_url=url, kind="pdf")
    try:
        pages, meta, sparse = _page_texts(data)
    except Exception as e:
        doc.access = "blocked"
        doc.notes.append(f"PDF could not be parsed: {type(e).__name__}: {str(e)[:100]}")
        return doc
    doc.meta["pages"] = len(pages)
    native_first = [line.strip() for line in (pages[0] if pages else "").splitlines() if line.strip()]
    newspaper_title = ""
    for index, line in enumerate(native_first[:20]):
        if index and re.search(r"\bProQuest Historical Newspapers\b", line, re.I):
            doc.meta["genre"] = "newspaper"
            newspaper_title = native_first[index - 1]
            break
    if sparse:
        recovered = {}
        if str(cfg["ocr"]).lower() not in ("off", "false", "no") and shutil.which("tesseract"):
            try:
                recovered = _ocr(data, sparse, deadline)
            except (OSError, RuntimeError, ImportError) as error:
                doc.notes.append(f"OCR unavailable: {type(error).__name__}")
        changed = []
        for i, text in recovered.items():
            if len(text.strip()) > max(70, len(pages[i].strip()) * 1.15):
                pages[i] = text
                changed.append(i + 1)
        if changed:
            doc.flags.append("ocr")
            doc.meta["ocr_pages"] = changed
            doc.notes.append(f"OCR used on PDF pages {', '.join(map(str, changed))}. Check these passages against the scan.")
        missing = [i + 1 for i in sparse if i + 1 not in changed]
        if missing:
            doc.access = "partial_text" if any(x.strip() for x in pages) else "no_text_layer"
            doc.notes.append(f"Scan text was unavailable on PDF pages {', '.join(map(str, missing[:25]))}.")
    elif not any(x.strip() for x in pages):
        doc.access = "no_text_layer"
    title = (meta.get("title") or newspaper_title or _shared_page_title(native_first)).strip()
    first = [l.strip() for l in (pages[0] if pages else "").split("\n") if l.strip()]
    if (not title or len(title.split()) < 3 or re.search(r"\.(pdf|docx?|dvi|tex)$|^untitled|^microsoft word", title, re.I)) and first:
        title = first[0] if len(first[0]) > 15 or len(first) < 2 else f"{first[0]} {first[1]}"
    doc.title = title[:200]
    if meta.get("author"):
        doc.meta["authors"] = [meta["author"]]
    if meta.get("creationdate"):
        m = re.search(r"(\d{4})(\d{2})(\d{2})", meta["creationdate"])
        if m:
            doc.meta["pdf_created"] = "-".join(m.groups())
    doi, arx = ids_in("\n".join(pages[:2]) + " " + url)
    if doi:
        doc.meta["doi"] = doi
    if arx:
        doc.meta["arxiv"] = arx
    section, in_refs, table_pages = "", False, {}
    ref_buf: list[str] = []
    for pno, text in enumerate(pages, 1):
        for para in _paragraphs(text):
            if REFS_RE.match(para):
                in_refs, section = True, "References"
                doc.blocks.append(Block(i=len(doc.blocks), kind="heading", text=para, section=section, page=pno))
                continue
            h = HEAD_RE.match(para)
            if h and len(para.split()) <= 12 and not para.endswith("."):
                if in_refs and not re.match(r"^(appendix|[A-Z]\b)", h.group(2), re.I) and int(h.group(1).split(".")[0]) > 30:
                    ref_buf.append(para)          # a numbered reference that looks like a heading
                    continue
                in_refs = False
                section = f"{h.group(1)} {h.group(2)}"
                doc.blocks.append(Block(i=len(doc.blocks), kind="heading", text=para, section=section, page=pno))
                continue
            c = CAP_RE.match(para)
            b = Block(i=len(doc.blocks), kind="caption" if c else "para", text=para, section=section, page=pno,
                      table=int(c.group(2)) if c else 0)
            if safety.injection_flags(para):
                b.flags = ["instruction-like-text"]
            doc.blocks.append(b)
            if pno in doc.meta.get("ocr_pages", []):
                b.flags.append("ocr")
            if c:
                table_pages.setdefault(pno, []).append(int(c.group(2)))
            if in_refs:
                ref_buf.append(para)
    # references: split the collected text on [n] / n. markers
    if ref_buf:
        joined = "\n".join(ref_buf)
        parts = [x for x in re.split(r"(?:^|\n|\s)(?=\[\d{1,3}\]\s)", joined) if x.strip()]
        if len(parts) < 2:
            parts = re.split(r"(?:^|\n)(?=\d{1,3}\.\s+[A-Z])", joined)
        if len(parts) < 2:
            parts = ref_buf
        doc.refs = [parse_ref(p) for p in parts if len(p.strip()) > 30][:400]
    # ruled tables, only where a caption says there is one
    if cfg["tables"] and table_pages:
        try:
            import pdfplumber, logging
            logging.getLogger("pdfminer").setLevel(logging.ERROR)
            with pdfplumber.open(io.BytesIO(data)) as pl:
                for pno, nums in list(table_pages.items())[:12]:
                    for k, tb in enumerate(pl.pages[pno - 1].extract_tables()):
                        rows = ["| " + " | ".join(re.sub(r"\s+", " ", c or "").replace("|", "/") for c in r) + " |" for r in tb if any(r)]
                        if len(rows) >= 2:
                            doc.blocks.append(Block(i=len(doc.blocks), kind="table", text="\n".join(rows),
                                                    section="", page=pno, table=nums[min(k, len(nums) - 1)]))
        except ImportError:
            doc.notes.append("table captions found; install pdfplumber to extract table rows")
        except Exception as e:
            doc.notes.append(f"table extraction failed: {type(e).__name__}")
    if any(b.flags for b in doc.blocks):
        doc.flags.append("instruction-like-text")
    for m in re.finditer(r"https?://[^\s<>\"\])]+", "\n".join(pages[:3])):
        doc.links.append({"text": "", "url": m.group(0).rstrip(".,;"), "block": 0})
    return doc
