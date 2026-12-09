# -*- coding: utf-8 -*-
"""多格式源文档解析 → ParsedDocument。

支持的格式:
  .txt / .md / .markdown / .html / .htm / .xhtml / .docx / .pdf

设计要点:
  * 所有格式最终归一化为 Block 列表（heading / para / pre / image / hr）。
  * Markdown / HTML 共用同一个 HTML 结构遍历器（markdown 先渲染成 HTML）。
  * DOCX 通过样式名识别标题，并抽取内嵌图片。
  * PDF 优先使用书签大纲(TOC)，否则按字号启发式识别标题；页面里的嵌入
    图片（含透明蒙版/JPEG2000/CMYK）会按位置抽取并嵌入 EPUB。
"""

from __future__ import annotations

import base64
import collections
import hashlib
import re
from pathlib import Path

from .blocks import Block, ParsedDocument
from .chapter import TEXT_HEADING_PATTERNS as _TITLE_HINT_RE
from .chapter import VOLUME_PATTERNS as _VOLUME_HINT_RE
from .chapter import _detect_text_headings
from .utils import clean_text, escape_html, infer_title_from_filename, read_text_with_fallback

SUPPORTED_EXT = {
    ".txt": "txt", ".md": "md", ".markdown": "md",
    ".html": "html", ".htm": "html", ".xhtml": "html",
    ".docx": "docx", ".pdf": "pdf",
}

_SKIP_TAGS = {"script", "style", "noscript", "head", "meta", "link", "title", "iframe", "svg"}
_CONTAINER_TAGS = {"div", "section", "article", "main", "body", "header", "footer", "aside", "nav", "figure", "ul", "ol"}
_LEAF_TAGS = {"p", "li", "blockquote", "td", "th", "figcaption", "dt", "dd", "address", "pre", "table"}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def detect_format(path: str | Path) -> str | None:
    return SUPPORTED_EXT.get(Path(path).suffix.lower())


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def parse_document(path: str | Path, txt_para_mode: str = "auto",
                   ocr: bool = False, progress_cb=None) -> ParsedDocument:
    """按扩展名分派到具体解析器。

    txt_para_mode: TXT 段落识别方式 —— auto（启发式）/ blank（空行分段）/
                    line（每行一段）/ hardwrap（硬换行重排）
    ocr:           PDF 无文字层时是否启用 OCR 识别（扫描版）
    progress_cb:   可选回调 cb(percent, msg)，用于报告解析进度
    """
    path = Path(path)
    fmt = detect_format(path)
    if fmt is None:
        raise ValueError(f"不支持的格式: {path.suffix}（支持: {', '.join(sorted(SUPPORTED_EXT))}）")
    if fmt in ("txt", "md", "html"):
        text, enc = read_text_with_fallback(path)
    else:
        text, enc = "", ""
    if fmt == "txt":
        return _parse_txt(path, text, txt_para_mode)
    if fmt == "md":
        return _parse_md(path, text)
    if fmt == "html":
        return _parse_html(path, text)
    if fmt == "docx":
        return _parse_docx(path)
    if fmt == "pdf":
        return _parse_pdf(path, ocr=ocr, progress_cb=progress_cb)
    raise ValueError(f"未实现的解析器: {fmt}")


# --------------------------------------------------------------------------
# TXT
# --------------------------------------------------------------------------

_SENT_ENDINGS = ("。", "！", "？", "”", "』", "」", "…", "…", ".", "!", "?",
                 '"', "'", "）", ")", "】", "]", "》", "〉", "；", "，", ";", ",")

# 段落语义完结标点（不含逗号/分号——句中停顿不算段落完结）
_PARA_END = ("。", "！", "？", "…", "」", "』", "”", ".", "!", "?", '"')
_OPEN_QUOTES = "「『“\"'"

# 硬换行排版特征：行首普遍带缩进 + 行尾多为句中标点（不完整句）。
# 对照组"每行一段"的正规 TXT 行尾几乎都是完整句末标点、且通常无缩进。
_HARDWRAP_INDENT_RATIO = 0.6    # 带缩进行占比下限
_HARDWRAP_PARA_END_RATIO = 0.75 # 行尾段落完结占比上限


def _looks_hardwrap(raw_lines: list[str]) -> bool:
    """判断是否为老式硬换行排版（一段话被固定宽度硬切成多行、段间无空行）。

    与"每行一段"排版的区分: 硬换行的行尾大量停留在句中（逗号/词中），
    而每行一段的文件行尾几乎都是段落完结标点。
    """
    if not raw_lines:
        return False
    indented = sum(1 for ln in raw_lines if ln[:1] in (" ", "\u3000", "\t"))
    para_ended = sum(1 for ln in raw_lines if ln.rstrip().endswith(_PARA_END))
    return (indented / len(raw_lines) >= _HARDWRAP_INDENT_RATIO
            and para_ended / len(raw_lines) <= _HARDWRAP_PARA_END_RATIO)


def _rejoin_hardwrap(raw_lines: list[str]) -> list[Block]:
    """硬换行重排: 把被固定宽度硬切的行合并回自然段。

    段首判定（满足其一即开新段）:
      * 行缩进深于基础缩进（老式排版段首多缩两格，如 8 空格 vs 基础 4）;
      * 行首是对话开引号且上一行已语义完结（对话起新段的常见排版）;
      * 缩进浅于基础缩进的行（无缩进的标题行）独立成段;
      * 空行强制断段。
    其余行直接拼接（中文无空格），恢复被硬切进行中的词句（如「不好意/
    思地走了！」）。
    """
    leads = [len(ln) - len(ln.lstrip(" \u3000\t")) for ln in raw_lines if ln.strip()]
    common = collections.Counter(l for l in leads if l > 0).most_common(1)
    base = common[0][0] if common else 0
    paras: list[str] = []
    cur = ""
    prev_done = True  # 上一行是否语义完结（句末/引号闭合）
    for ln in raw_lines:
        ln = ln.rstrip()
        if not ln.strip():
            if cur:
                paras.append(cur)
                cur = ""
            prev_done = True
            continue
        lead = len(ln) - len(ln.lstrip(" \u3000\t"))
        body = ln.strip()
        if lead < base:
            # 浅缩进行（无缩进的标题行等）→ 强制独立成段，其后必开新段
            if cur:
                paras.append(cur)
                cur = ""
            paras.append(body)
            prev_done = True
            continue
        if not cur:
            cur = body
        elif lead > base or (body[0] in _OPEN_QUOTES and prev_done):
            paras.append(cur)
            cur = body
        else:                        # 续行: 直接拼接，恢复被切开的词句
            cur += body
        prev_done = body.endswith(_PARA_END)
    if cur:
        paras.append(cur)
    return [Block(kind="para", text=p) for p in paras if p]


def _detect_txt_para_mode(lines: list[str], cleaned: str) -> str:
    """启发式判断 TXT 段落排布。

    逐行排布（每行一个自然段，常见于中文小说）: 大多数行以句末标点结尾且行较短。
    硬换行排版: 行首普遍带缩进且行尾多为句中标点——需把行合并回自然段。
    空行分段: 段落之间有空行，段内多行。
    无空行/少空行且行尾标点少: 按行分段兜底——避免把整章并成一大段“文字墙”。
    """
    if len(lines) < 3:
        return "blank"
    end_count = sum(1 for ln in lines if ln.endswith(_SENT_ENDINGS))
    ratio = end_count / len(lines)
    avg_len = sum(len(ln.strip()) for ln in lines) / len(lines)
    if ratio >= 0.55 and avg_len <= 80:
        return "hardwrap" if _looks_hardwrap(lines) else "line"
    # 空行数量明显偏少（平均每 3 行不足 1 个空行）→ 段落边界只能靠行
    blank_count = max(len(re.split(r"\n[ \t]*\n", cleaned)) - 1, 0)
    if blank_count * 3 < len(lines):
        return "hardwrap" if _looks_hardwrap(lines) else "line"
    return "blank"


# 超长段落的安全分行：仅在句末标点处切开，避免“文字墙”
_LONG_PARA_MIN = 1200
_LONG_PARA_CHUNK = 600
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？…”』」])")


def _split_long_paras(blocks: list[Block]) -> list[Block]:
    """把明显被合并的超长段落在句末标点处切开成多个段落（保留原文顺序）。"""
    out: list[Block] = []
    for b in blocks:
        if b.kind == "para" and len(b.text) > _LONG_PARA_MIN:
            pieces = [s for s in _SENT_SPLIT_RE.split(b.text) if s.strip()]
            if len(pieces) > 1:
                groups: list[str] = []
                cur = ""
                for p in pieces:
                    if len(cur) + len(p) > _LONG_PARA_CHUNK and cur:
                        groups.append(cur)
                        cur = p
                    else:
                        cur += p
                if cur:
                    groups.append(cur)
                for g in groups:
                    g = g.strip()
                    if g:
                        out.append(Block(kind="para", text=g))
                continue
        out.append(b)
    return out


def _parse_txt(path: Path, text: str, para_mode: str = "auto") -> ParsedDocument:
    cleaned = clean_text(text)
    # raw_lines 保留行首缩进（硬换行重排需要缩进判段），lines 为去缩进行
    raw_lines = [ln.rstrip() for ln in cleaned.split("\n") if ln.strip()]
    lines = [ln.strip() for ln in raw_lines]
    mode = para_mode
    if mode == "auto":
        mode = _detect_txt_para_mode(raw_lines, cleaned)

    blocks: list[Block] = []
    if mode == "hardwrap":
        # 硬换行重排: 行首缩进行占比高且行尾多为句中标点时，把被固定宽度
        # 硬切的行合并回自然段（段落边界按深缩进/新开对话判定）
        blocks = _rejoin_hardwrap(raw_lines)
    elif mode == "line":
        # 每行视为一个自然段（保留行内软空格）
        for ln in lines:
            blocks.append(Block(kind="para", text=re.sub(r"[ \t]+", " ", ln)))
    else:
        # 空行分段：保留嵌在连续正文中的独立章节标题行。
        for raw in re.split(r"\n[ \t]*\n", cleaned):
            pending: list[str] = []
            for line in (ln.strip() for ln in raw.split("\n")):
                if not line:
                    continue
                candidate = Block(kind="para", text=line)
                is_heading = bool(_detect_text_headings([candidate]) or
                                  _detect_text_headings([candidate], _VOLUME_HINT_RE))
                if is_heading:
                    if pending:
                        blocks.append(Block(kind="para", text=" ".join(pending)))
                        pending = []
                    blocks.append(candidate)
                else:
                    pending.append(line)
            if pending:
                blocks.append(Block(kind="para", text=" ".join(pending)))

    # 超长段落自动在句末分行（识别“顶行/无空行”合并出的文字墙）
    blocks = _split_long_paras(blocks)

    title = infer_title_from_filename(path)
    # 首段若为短单行且非句子 → 视为书名（如「雾隐山庄」）；
    # 命中章节/卷部标题正则的行（如「第一卷 风云初起」）不是书名
    if blocks and len(blocks) >= 3:
        first = blocks[0].text.strip()
        if (len(first) <= 24 and "\n" not in first
                and not first.endswith(_SENT_ENDINGS)
                and not any(p.search(first) for p in _TITLE_HINT_RE)
                and not any(p.search(first) for p in _VOLUME_HINT_RE)):
            title = first
            blocks.pop(0)
    doc = ParsedDocument(source_path=str(path), fmt="txt", title=title, blocks=blocks)
    if mode == "hardwrap":
        doc.warnings.append(f"检测到硬换行排版，已将断行合并回自然段（共 {len(blocks)} 段）。")
    elif mode == "line":
        doc.warnings.append(f"检测到逐行排布，已按每行一段解析（共 {len(blocks)} 段）。")
    if not blocks:
        doc.warnings.append("未解析到任何正文内容。")
    else:
        _integrity_check(doc, text)
    return doc


def _integrity_check(doc: ParsedDocument, source_text: str, source_chars: int | None = None):
    """内容完整性自检：解析所得字数明显少于源文字数时告警（提示可能丢内容）。"""
    if source_chars is None:
        source_chars = len(re.sub(r"\s+", "", source_text))
    parsed = doc.total_text_len
    if source_chars > 200 and parsed < source_chars * 0.9:
        doc.warnings.append(
            f"内容完整性提示：源文档约 {source_chars} 字，解析得到 {parsed} 字，"
            f"疑似丢失 {source_chars - parsed} 字。请检查源文件编码与结构。")


# --------------------------------------------------------------------------
# Markdown / HTML（共用 HTML 遍历器）
# --------------------------------------------------------------------------

def _parse_md(path: Path, text: str) -> ParsedDocument:
    try:
        import markdown as md_lib
        html_str = md_lib.markdown(text, extensions=["extra", "sane_lists", "nl2br"])
    except Exception:  # markdown 库不可用时退化为纯文本
        html_str = "<p>" + escape_html(clean_text(text)).replace("\n", "<br/>") + "</p>"
    blocks, title = _walk_html(html_str, base_dir=path.parent)
    doc = ParsedDocument(source_path=str(path), fmt="md",
                         title=title or infer_title_from_filename(path), blocks=blocks)
    _extract_images(doc.blocks, path.parent, doc)
    return doc


def _parse_html(path: Path, text: str) -> ParsedDocument:
    blocks, title = _walk_html(text, base_dir=path.parent)
    doc = ParsedDocument(source_path=str(path), fmt="html",
                         title=title or infer_title_from_filename(path), blocks=blocks)
    _extract_images(doc.blocks, path.parent, doc)
    return doc


def _walk_html(html_str: str, base_dir: Path) -> tuple[list[Block], str]:
    """遍历 HTML 结构 → blocks。返回 (blocks, 推断标题)。

    关键点: 裸文本（未用 <p>/<div> 包裹、直接写在 <body> 下或混在容器里的
    文字）也会被收集成段落，避免内容丢失（如文末的「全书完」）。
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_str, "html.parser")
    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    blocks: list[Block] = []

    def walk(el) -> None:
        nonlocal title
        text_buf: list[str] = []

        def flush_text():
            """把缓冲的裸文本吐成一个段落块。"""
            text = " ".join(t.strip() for t in text_buf if t.strip())
            if text.strip():
                blocks.append(Block(kind="para", text=text.strip()))
            text_buf.clear()

        for child in getattr(el, "children", ()):
            if not getattr(child, "name", None):
                # 裸文本节点：先缓冲，遇到下一个元素时再成段
                t = str(child)
                if t.strip():
                    text_buf.append(t)
                continue
            flush_text()
            name = child.name.lower()
            if name in _SKIP_TAGS:
                continue
            if name in _HEADING_TAGS:
                text = child.get_text(" ", strip=True)
                if not text:
                    continue
                blocks.append(Block(kind="heading", text=text, level=int(name[1])))
                if not title and name == "h1":
                    title = text
            elif name == "hr":
                blocks.append(Block(kind="hr"))
            elif name == "img":
                src = child.get("src") or child.get("data-src") or ""
                blocks.append(Block(kind="image", src=src, alt=child.get("alt", "") or ""))
            elif name in _LEAF_TAGS:
                # 段落内嵌图片 → 提升为独立 image 块
                imgs = child.find_all("img") if hasattr(child, "find_all") else []
                for img in imgs:
                    img.extract()
                    blocks.append(Block(kind="image", src=img.get("src") or img.get("data-src") or "",
                                        alt=img.get("alt", "") or ""))
                text = child.get_text(" ", strip=True)
                if not text and name != "pre" and not imgs:
                    continue
                if name == "pre":
                    blocks.append(Block(kind="pre", text=child.get_text(),
                                        html=f"<pre>{child.decode_contents()}</pre>"))
                elif name == "table":
                    blocks.append(Block(kind="pre", text=text,
                                        html=f"<div>{child.decode_contents()}</div>"))
                elif name == "li":
                    blocks.append(Block(kind="para", text=text,
                                        html=f"<p>• {child.decode_contents()}</p>"))
                else:
                    blocks.append(Block(kind="para", text=text,
                                        html=f"<p>{child.decode_contents()}</p>"))
            elif name in _CONTAINER_TAGS:
                has_block_child = any(
                    getattr(c, "name", None) and c.name.lower()
                    in _HEADING_TAGS | _LEAF_TAGS | {"hr", "img"} | _CONTAINER_TAGS
                    for c in child.children
                )
                if has_block_child:
                    walk(child)
                else:
                    text = child.get_text(" ", strip=True)
                    if text.strip():
                        blocks.append(Block(kind="para", text=text,
                                            html=f"<p>{child.decode_contents()}</p>"))
            else:
                text = child.get_text(" ", strip=True)
                if text.strip():
                    blocks.append(Block(kind="para", text=text,
                                        html=f"<p>{child.decode_contents()}</p>"))
        flush_text()

    walk(soup.body or soup)
    return blocks, title


def _extract_images(blocks: list[Block], base_dir: Path, doc: ParsedDocument):
    """把 image 块的 src 解析成字节，登记到 doc.images；失败则移除该块并告警。

    兼容: 本地相对/绝对路径、data: URI。网络图片跳过并告警。
    """
    images: dict[str, bytes] = doc.images
    kept: list[Block] = []
    for b in blocks:
        if b.kind != "image":
            kept.append(b)
            continue
        src = b.src
        try:
            if src.startswith("data:"):
                meta, _, b64 = src.partition(",")
                mime = meta.split(";")[0].split(":")[1]
                data = base64.b64decode(b64)
                ext = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif",
                       "image/webp": "webp", "image/svg+xml": "svg"}.get(mime, "png")
            elif src.startswith(("http://", "https://")):
                doc.warnings.append(f"跳过网络图片: {src[:60]}（请先下载到本地）")
                continue
            else:
                p = Path(src)
                if not p.is_absolute():
                    p = base_dir / p
                data = p.read_bytes()
                ext = p.suffix.lstrip(".").lower() or "png"
            fname = f"img-{len(images) + 1:03d}.{ext}"
            images[fname] = data
            b.src = fname
            kept.append(b)
        except Exception as exc:
            doc.warnings.append(f"图片读取失败 {src[:60]}: {exc}")
            continue
    blocks[:] = kept


# --------------------------------------------------------------------------
# DOCX
# --------------------------------------------------------------------------

_HEADING_STYLE_RE = re.compile(r"^(?:Heading|标题|Title|文档标题)\s*(\d)?$", re.IGNORECASE)


def _parse_docx(path: Path) -> ParsedDocument:
    import docx  # python-docx

    d = docx.Document(str(path))
    blocks: list[Block] = []
    title = ""
    images: dict[str, bytes] = {}
    for p in d.paragraphs:
        # 段落内嵌图片 → 按文档顺序生成 image 块（多图各一块，置于段落文本之前）
        for fname in _docx_para_images(p, images):
            blocks.append(Block(kind="image", src=fname))
        style = (p.style.name or "") if p.style else ""
        text = p.text.strip()
        m = _HEADING_STYLE_RE.match(style)
        if m:
            level = int(m.group(1)) if m.group(1) else 1
            if text:
                blocks.append(Block(kind="heading", text=text, level=level))
                if not title and level == 1:
                    title = text
            continue
        if not text:
            continue
        # 表格行内段落去重
        blocks.append(Block(kind="para", text=text))

    # 表格 → 文本行
    for t in d.tables:
        rows = [" | ".join(c.text.strip() for c in row.cells) for row in t.rows]
        if rows:
            joined = "\n".join(rows)
            blocks.append(Block(kind="pre", text=joined,
                                html="<p>" + escape_html(joined).replace("\n", "<br/>") + "</p>"))

    doc = ParsedDocument(source_path=str(path), fmt="docx",
                         title=title or infer_title_from_filename(path), blocks=blocks)
    doc.images = images
    # 内容完整性自检
    src_chars = sum(len(p.text) for p in d.paragraphs)
    src_chars += sum(len(c.text) for t in d.tables for row in t.rows for c in row.cells)
    if src_chars > 200:
        _integrity_check(doc, "", source_chars=src_chars)
    return doc


def _docx_para_images(p, images: dict[str, bytes]) -> list[str]:
    """抽取单个段落里的内嵌图片，登记到 images，返回按顺序的文件名列表。

    通过段落 XML 里的 a:blip/@r:embed 定位关系 ID，保证图片出现在正文
    对应位置（此前只收集 blob 不记位置，导致图片永远不出现在正文中）。
    """
    out: list[str] = []
    try:
        rids = p._p.xpath(".//a:blip/@r:embed")
    except Exception:
        return out
    for rid in rids:
        try:
            part = p.part.related_parts[rid]
        except (KeyError, AttributeError):
            continue
        try:
            ext = Path(str(part.partname)).suffix.lstrip(".").lower() or "png"
            fname = f"img-{len(images) + 1:03d}.{ext}"
            images[fname] = part.blob
            out.append(fname)
        except Exception:
            continue
    return out


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

def _parse_pdf(path: Path, ocr: bool = False, progress_cb=None) -> ParsedDocument:
    try:
        import pymupdf as fitz  # PyMuPDF 新包名
    except ImportError:
        import fitz  # 旧名兼容

    pdf = fitz.open(str(path))
    try:
        meta = pdf.metadata or {}
        title = (meta.get("title") or "").strip() or infer_title_from_filename(path)
        toc = pdf.get_toc()  # [[level, title, page], ...]
        toc = _filter_toc_page_numbers(toc)
        warnings: list[str] = []
        blocks: list[Block] = []

        # OCR 引擎惰性创建：ocr.py 顶层 import numpy，缺依赖时连"不启用 OCR"
        # 的普通 PDF 都会被拖垮，所以只在真正需要时才导入并捕获异常。
        ocr_engine = None
        if ocr:
            try:
                from .ocr import PdfOcr
                ocr_engine = PdfOcr()
            except Exception as exc:
                warnings.append(f"OCR 不可用，将仅提取 PDF 文字层：{exc}")
        ocr_pages: list[int] = []
        total_text_chars = 0

        # 每页内容: list[(kind, payload, html)]，kind ∈ {'heading','para','image'}；
        # html 仅段落用（行内注释徽章需要内联 <img>）；以及行级字号信息
        pages_content: list[list[tuple[str, str, str]]] = []
        pages_sizes: list[list[tuple[str, float]]] = []
        page_count = pdf.page_count
        # 图片登记表：内容相同的图（同一 logo/装饰图在多页重复出现）只存一份
        images: dict[str, bytes] = {}
        img_digest: dict[str, str] = {}
        page_img_count = 0
        page_img_cap_warned = False
        mark_pages: list[tuple[int, int]] = []   # (页码, 该页行内注释徽章数)
        for pno in range(page_count):
            page = pdf[pno]
            text_blocks = [((b[0], b[1], b[2], b[3]), b[4].strip())
                           for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()]
            total_text_chars += sum(len(t) for _, t in text_blocks)

            if text_blocks:
                # 有文字层：正文保持原有块顺序，嵌入图片按纵坐标插到对应位置；
                # 行内注释徽章（小图 + 内部链接）转成文本标记插回原句
                items, n_marks = _page_items_with_images(
                    page, text_blocks, images, img_digest)
                if n_marks:
                    mark_pages.append((pno + 1, n_marks))
                pages_content.append(items)
            else:
                # 无文字层：可能是扫描正文页，也可能是封面 / 整页插图
                ocr_items: list[tuple[str, str]] = []
                if ocr_engine is not None:
                    if progress_cb:
                        progress_cb(min(60.0, 5 + (pno + 1) * 55 / max(page_count, 1)),
                                    f"OCR 识别第 {pno + 1}/{page_count} 页…")
                    try:
                        ocr_items = ocr_engine.page_blocks(page)
                        if ocr_items:
                            ocr_pages.append(pno + 1)
                    except Exception as exc:
                        # OCR 引擎初始化/识别失败（缺 config.yaml、缺模型、onnxruntime
                        # DLL 加载失败等）只影响该页，不能让整本 PDF 转换失败 ——
                        # 有文字层的 PDF 往往只有封面/插页等少数页无文字。
                        warnings.append(
                            f"第 {pno + 1} 页 OCR 识别失败，已跳过该页"
                            f"（后续页不再尝试 OCR）：{exc}")
                        ocr_engine = None  # 引擎不可用则放弃后续 OCR
                        ocr_items = []
                ocr_paras = [t for k, t in ocr_items if k == "para"]
                ocr_chars = sum(len(t) for t in ocr_paras)
                avg_line = ocr_chars / max(len(ocr_paras), 1)
                if (ocr_chars >= _SCANNED_PAGE_TEXT_MIN
                        and avg_line >= _SCANNED_PAGE_AVG_LINE):
                    # 整页都是正文的扫描页：用 OCR 文本，不再叠一张整页图
                    # （否则同一段内容既有文字又有扫描图，体积翻倍、阅读重复）
                    pages_content.append([(k, t, "") for k, t in ocr_items])
                else:
                    # 封面 / 整页插图 / 图表页：图片本身就是内容，必须保留
                    fname = None
                    if page_img_count < _MAX_PAGE_IMAGES:
                        fname = _page_full_image(page, images, img_digest)
                        if fname:
                            page_img_count += 1
                    elif not page_img_cap_warned:
                        page_img_cap_warned = True
                        warnings.append(
                            f"无文字层的页面超过 {_MAX_PAGE_IMAGES} 页，其余页面不再嵌入"
                            "整页图片（如需文字请启用 OCR）。")
                    pages_content.append(
                        ([("image", fname, "")] if fname else [])
                        + [(k, t, "") for k, t in ocr_items])

            lines = []
            for b in page.get_text("dict").get("blocks", []):
                if b.get("type") != 0:
                    continue
                for line in b.get("lines", []):
                    text = "".join(sp.get("text", "") for sp in line.get("spans", []))
                    size = max((sp.get("size", 0) for sp in line.get("spans", [])), default=0)
                    if text.strip():
                        lines.append((text.strip(), size))
            pages_sizes.append(lines)

        def emit_page(pno: int):
            for kind, payload, html in pages_content[pno]:
                if kind == "heading":
                    blocks.append(Block(kind="heading", text=payload, level=1))
                elif kind == "image":
                    blocks.append(Block(kind="image", src=payload))
                else:
                    blocks.append(Block(kind="para", text=payload, html=html))

        if toc:
            # 大纲驱动: 标题插到对应页开头
            per_page: dict[int, list[tuple[int, str]]] = {}
            for lvl, t, pg in toc:
                if 1 <= pg <= page_count:
                    per_page.setdefault(pg, []).append((lvl, t))
            for pno in range(page_count):
                for lvl, t in per_page.get(pno + 1, []):
                    blocks.append(Block(kind="heading", text=t, level=min(lvl, 6)))
                emit_page(pno)
            warnings.append(f"已使用 PDF 书签大纲识别章节（{len(toc)} 条）。")
        else:
            # 字号启发式: 明显大于正文主字号的短行 → 标题
            headings = _detect_pdf_headings(pages_sizes)
            head_by_page: dict[int, list[str]] = {}
            for pno, t in headings:
                head_by_page.setdefault(pno, []).append(t)
            for pno in range(page_count):
                for t in head_by_page.get(pno, []):
                    blocks.append(Block(kind="heading", text=t, level=1))
                emit_page(pno)
            if headings:
                warnings.append(f"PDF 无书签，按字号启发式识别到 {len(headings)} 个疑似标题。")
            else:
                warnings.append("PDF 无书签且未识别到标题，将按篇幅自动分章。")

        # 扫描版提示（无文字层）
        if ocr_pages:
            warnings.append(f"扫描版 PDF：{len(ocr_pages)}/{page_count} 页无文字层，已通过 OCR 识别。")
        if mark_pages:
            total_marks = sum(n for _, n in mark_pages)
            pages_txt = "、".join(str(p) for p, _ in mark_pages[:24])
            more = " 等" if len(mark_pages) > 24 else ""
            how = ("保留原徽章图形、缩为 1em 上标内联在句子里"
                   if _INLINE_MARK_MODE == "image"
                   else f"已就地转为行内文本标记〔{_INLINE_MARK_LABEL}〕")
            warnings.append(
                f"检测到 {total_marks} 处「图片形式的注释徽章」（第 {pages_txt}{more} 页），"
                f"{how}；源 PDF 只保留了徽章、未包含注释正文，"
                "如需补全请对照其他版本。")
        if total_text_chars == 0:
            if ocr_engine is None and ocr:
                warnings.append(
                    "OCR 未生效，未识别扫描页（具体原因见上面的 OCR 警告）。"
                    "若提示缺 config.yaml / models，说明打包时漏收集 "
                    "rapidocr_onnxruntime 的数据文件。")
            else:
                warnings.append(
                    "该 PDF 无文字层（扫描版），未提取到正文文字（已将整页按图片嵌入）。"
                    "如需可检索的文字，请在 GUI 勾选「扫描版自动 OCR」或 CLI 加 --ocr。")

        # 超长段落自动在句末分行（PDF 文本块偶尔会合并成大段）
        blocks = _split_long_paras(blocks)

        doc = ParsedDocument(source_path=str(path), fmt="pdf", title=title,
                             blocks=blocks, warnings=warnings)
        # 图片必须挂到 ParsedDocument 上，否则 builder 拿不到字节，
        # <img src="img-001.jpg"> 会指向包内不存在的文件（阅读器显示破图）。
        doc.images = images
        if images:
            placed = sum(1 for b in blocks if b.kind == "image")
            warnings.append(
                f"已提取 {len(images)} 张图片（正文中共 {placed} 处），已嵌入 EPUB。")
        # 内容完整性自检：blocks 模式提取的文字 vs text 模式
        src_chars = sum(len(pdf[p].get_text("text")) for p in range(page_count))
        if src_chars > 200:
            _integrity_check(doc, "", source_chars=src_chars)
        return doc
    finally:
        pdf.close()


# 无文字层页面：OCR 结果满足"字数够多 + 每行是成句正文"才判为扫描正文页
# （不再叠整页扫描图）。图表/统计图页 OCR 出来的是「按专」「除就」这类
# 2~3 字碎片，avg_line 很小，必须保留原图，否则整张图就丢了。
_SCANNED_PAGE_TEXT_MIN = 200
_SCANNED_PAGE_AVG_LINE = 8.0
# 无文字层页面整页渲染的数量上限（防止纯扫描版 PDF 把 EPUB 撑到几百 MB）
_MAX_PAGE_IMAGES = 40
# 边长小于该值的图多为排版占位符 / 分隔线，跳过
_MIN_IMG_PX = 8
# 行内注释徽章：渲染尺寸不超过该值（约一个上标字符），且带 PDF 内部跳转链接
_INLINE_MARK_MAX_PT = 16.0
# 徽章的呈现方式:
#   "image" —— 保留原徽章图，缩成 1em 内联在句子里（视觉最接近原书）
#   "text"  —— 换成纯文本标记〔注〕（可搜索、随阅读器字号缩放）
_INLINE_MARK_MODE = "text"
# text 模式下的标记文字；image 模式用作 alt / 预览占位
_INLINE_MARK_LABEL = "注"
# EPUB 核心媒体类型可直接嵌入的图片格式（其余需转码）
_EPUB_IMG_EXT = {"jpeg", "jpg", "png", "gif"}


def _register_pdf_image(data: bytes, ext: str, images: dict[str, bytes],
                        digest: dict[str, str]) -> str | None:
    """登记一张图片，返回 EPUB 内的文件名。

    按内容 SHA1 去重：同一 logo/装饰图在几十页重复出现时只存一份，
    但每一处引用都会保留（阅读时每页都能看到）。
    """
    if not data:
        return None
    key = hashlib.sha1(data).hexdigest()
    fname = digest.get(key)
    if fname:
        return fname
    ext = (ext or "png").lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    elif ext not in ("jpg", "png", "gif"):
        ext = "png"
    fname = f"img-{len(images) + 1:03d}.{ext}"
    images[fname] = data
    digest[key] = fname
    return fname


def _pdf_image_bytes(blk: dict) -> tuple[bytes, str] | None:
    """从 get_text("dict") 的 image 块取出可嵌入 EPUB 的图片字节。

    PyMuPDF 的 image 块自带 image 字节与 ext，JPEG/PNG 可原样写入（无损、最快）。
    但以下情况必须转码，否则阅读器显示不出或颜色错乱：
      * 带透明蒙版（mask）——原图字节不含 alpha，直接嵌入会丢掉透明区域；
      * JPEG2000 / TIFF / JBIG2 等非 EPUB 核心媒体类型；
      * CMYK 色彩空间（部分阅读器会把颜色渲染反）。
    """
    data = blk.get("image") or b""
    ext = (blk.get("ext") or "").lower()
    mask = blk.get("mask")
    if data and not mask and ext in _EPUB_IMG_EXT:
        return data, ext
    try:
        try:
            import pymupdf as fitz
        except ImportError:  # pragma: no cover - 旧包名
            import fitz
        pix = fitz.Pixmap(data) if data else None
        if pix is None:
            return None
        if pix.colorspace is not None and pix.n - pix.alpha > 3:
            # CMYK → RGB（保留 alpha，若有）
            pix = fitz.Pixmap(fitz.csRGB, pix, keep_alpha=bool(pix.alpha))
        if mask:
            pix = fitz.Pixmap(pix, fitz.Pixmap(mask))
        if pix.alpha:
            return pix.tobytes("png"), "png"      # 有透明通道 → PNG
        return pix.tobytes("jpeg", jpg_quality=88), "jpeg"
    except Exception:
        # 转码失败时退回原始字节（至少不丢图），格式交给 builder 兜底
        return (data, ext) if data else None


def _page_items_with_images(page, text_blocks: list[tuple[tuple, str]],
                            images: dict[str, bytes],
                            digest: dict[str, str]) -> tuple[list[tuple[str, str]], int]:
    """把一页的文字块与图片块按纵向位置合成有序 items。

    文字块保持 PyMuPDF 给出的原有顺序（多栏排版也不会被打乱）；普通插图按其
    上边界 y0 插到"第一个 y0 不小于它的文字块"之前，从而落回原来的位置。

    行内注释徽章（渲染尺寸很小、且带 PDF 内部跳转链接的小图，如圆圈「注」）
    不进插图流：它们被插回原句的字符位置 —— image 模式下是缩成 1em 的内联
    <img>，text 模式下是文本标记〔注〕。否则会被当成一张独立大图塞在段落之间，
    既破坏阅读节奏又丢掉了"这是注释"的语义。

    返回 (items, 本页行内注释徽章数)；items 元素为 (kind, text, html)。
    """
    raw_blocks = page.get_text("rawdict").get("blocks", [])
    link_rects = [tuple(ln["from"]) for ln in page.get_links() if ln.get("from") is not None]

    figs: list[tuple[float, float, str]] = []
    marks: list[tuple] = []
    for blk in raw_blocks:
        if blk.get("type") != 1:          # 只处理图片块（type 0 是文字块）
            continue
        bbox = tuple(blk.get("bbox") or (0.0, 0.0, 0.0, 0.0))
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if w <= 0 or h <= 0:
            continue
        # 行内注释徽章：渲染出来只有一个上标字符大小，且是可点击的内部引用
        if max(w, h) <= _INLINE_MARK_MAX_PT and _rect_intersects(bbox, link_rects):
            fname = ""
            if _INLINE_MARK_MODE == "image":
                got = _pdf_image_bytes(blk)
                if got:
                    fname = _register_pdf_image(got[0], got[1], images, digest) or ""
            marks.append((bbox, fname))
            continue
        if (blk.get("width") or 0) < _MIN_IMG_PX or (blk.get("height") or 0) < _MIN_IMG_PX:
            continue
        got = _pdf_image_bytes(blk)
        if not got:
            continue
        fname = _register_pdf_image(got[0], got[1], images, digest)
        if not fname:
            continue
        figs.append((float(bbox[1]), float(bbox[0]), fname))
    figs.sort(key=lambda t: (round(t[0], 1), t[1]))
    mark_total = len(marks)

    lines = _raw_lines(raw_blocks)
    # 先把每个徽章定位成"插进第几段、第几个字符"
    inserts: dict[int, list[tuple[int, str]]] = {}
    for mb, mb_fname in marks:
        cx = (mb[0] + mb[2]) / 2.0
        cy = (mb[1] + mb[3]) / 2.0
        target = None
        for bi, (bbox, text) in enumerate(text_blocks):
            # 纵向必须落在该段内；横向放宽到一个半行高——徽章常常排在行末的
            # 空白里，会略微超出文字块右边界
            pad = max(12.0, (bbox[3] - bbox[1]) * 1.5)
            if not (bbox[0] - pad <= cx <= bbox[2] + pad
                    and bbox[1] - 2 <= cy <= bbox[3] + 2):
                continue
            off, leading = _locate_mark(bbox, text, lines, mb)
            if leading and bi > 0:
                # 徽章落在段首缩进里（在第一个字左边）——排版上属于上一句句末
                prev_text = text_blocks[bi - 1][1]
                inserts.setdefault(bi - 1, []).append((len(prev_text), mb_fname))
            else:
                inserts.setdefault(bi, []).append(
                    (len(text) if off is None else off, mb_fname))
            target = bi
            break
        if target is None and text_blocks:      # 落在页面空白处 → 挂到本页末段
            inserts.setdefault(len(text_blocks) - 1, []).append(
                (len(text_blocks[-1][1]), mb_fname))

    items: list[tuple[str, str, str]] = []
    i = 0
    for bi, (bbox, text) in enumerate(text_blocks):
        hits = sorted(inserts.get(bi, ()), key=lambda t: t[0])
        html = ""
        for off, _fname in reversed(hits):     # 文本里留占位（预览/搜索用）
            text = text[:off] + f"〔{_INLINE_MARK_LABEL}〕" + text[off:]
        if hits:
            html = _para_html_with_marks(text, hits)
        while i < len(figs) and figs[i][0] <= float(bbox[1]):
            items.append(("image", figs[i][2], ""))
            i += 1
        items.append(("para", text, html))
    while i < len(figs):                  # 落在最后一段文字之后的图
        items.append(("image", figs[i][2], ""))
        i += 1
    return items, mark_total


def _para_html_with_marks(text: str, hits: list[tuple[int, str]]) -> str:
    """把段落里的〔注〕占位换成行内注释标记，返回 <p>…</p> 片段。

    image 模式输出 <img class="note-mark">（原徽章图，缩到 1em）；
    text  模式输出 <span class="note-mark">〔注〕</span>（比正文小一号的字）。
    两种模式共用同一个 class，样式统一在 builder.py 的 CSS 里定义。

    hits 是 (字符偏移, 图片文件名) 列表（按偏移升序），数量必须与占位一致；
    对不上时返回空串，调用方保留纯文本标记，避免生成错位的 HTML。
    """
    marker = f"〔{_INLINE_MARK_LABEL}〕"
    parts = text.split(marker)
    if len(parts) - 1 != len(hits) or len(parts) < 2:
        return ""
    out = [escape_html(parts[0])]
    for idx, seg in enumerate(parts[1:]):
        fname = hits[idx][1]
        if _INLINE_MARK_MODE == "image" and fname:
            out.append(
                f'<img class="note-mark" src="img:{fname}" '
                f'alt="{_INLINE_MARK_LABEL}"/>')
        else:
            # 取不到徽章字节时也走这里：退化成小一号的文字标记，不留空
            out.append(f'<span class="note-mark">{escape_html(marker)}</span>')
        out.append(escape_html(seg))
    return "<p>" + "".join(out) + "</p>"


def _rect_intersects(bbox, rects: list[tuple]) -> bool:
    """bbox 是否与任一矩形相交（用于判断小图是否被一个链接覆盖）。"""
    x0, y0, x1, y1 = bbox
    for r in rects:
        if x0 < r[2] and r[0] < x1 and y0 < r[3] and r[1] < y1:
            return True
    return False


def _raw_lines(raw_blocks) -> list[tuple[tuple, str, list[tuple[float, str]]]]:
    """rawdict 文字块 → [(行 bbox, 行文本, [(字符 x0, 字符), ...]), ...]。"""
    out: list[tuple[tuple, str, list[tuple[float, str]]]] = []
    for blk in raw_blocks:
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            chars: list[tuple[float, str]] = []
            for sp in ln.get("spans", []):
                for ch in sp.get("chars", []):
                    chars.append((float(ch["bbox"][0]), ch["c"]))
            out.append((tuple(ln.get("bbox") or (0, 0, 0, 0)),
                        "".join(c for _, c in chars), chars))
    return out


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _block_offset(block_text: str, joined: str, off: int) -> int | None:
    """把 joined 文本里的偏移换算到 block_text（两者空白切分不同：徽章把一行
    切成两行，块文本却把它们并成一行）。按"第几个非空白字符"对齐。"""
    if _norm_ws(joined) != _norm_ws(block_text):
        return None
    k = len(_norm_ws(joined[:off]))
    if k == 0:
        for idx, ch in enumerate(block_text):
            if not ch.isspace():
                return idx
        return 0
    seen = 0
    for idx, ch in enumerate(block_text):
        if not ch.isspace():
            seen += 1
            if seen == k:
                return idx + 1
    return len(block_text)


def _locate_mark(block_bbox, block_text: str, lines,
                 mark_bbox) -> tuple[int | None, bool]:
    """定位徽章在段落里的位置 → (字符偏移, 是否落在段首缩进里)。

    返回的 leading=True 表示徽章在第一个字的左边（排版上属于上一句句末，
    常见于「上一句正好排到行尾、注号悬挂在下一行行首缩进里」）。
    """
    x0, y0, x1, y1 = block_bbox
    inside = [ln for ln in lines
              if ln[0][0] >= x0 - 2 and ln[0][1] >= y0 - 2
              and ln[0][2] <= x1 + 2 and ln[0][3] <= y1 + 2]
    if not inside:
        return None, False
    joined = "\n".join(t for _, t, _ in inside)
    if _norm_ws(joined) != _norm_ws(block_text):
        return None, False
    cx = (mark_bbox[0] + mark_bbox[2]) / 2.0
    cy = (mark_bbox[1] + mark_bbox[3]) / 2.0
    offset = 0
    for li, (bbox, text, chars) in enumerate(inside):
        if bbox[1] - 2 <= cy <= bbox[3] + 2:
            if li == 0 and chars and cx < chars[0][0] - 2:
                return 0, True
            for idx, (ch_x, _c) in enumerate(chars):
                if ch_x >= cx:            # 徽章落在该字符之前 → 插在这里
                    return _block_offset(block_text, joined, offset + idx), False
            return _block_offset(block_text, joined, offset + len(text)), False
        offset += len(text) + 1           # +1 = 行间的 "\n"
    return None, False


def _page_full_image(page, images: dict[str, bytes],
                     digest: dict[str, str]) -> str | None:
    """取"无文字层页面"的整页图：封面、整页插图、图表页。

    优先取页内面积最大的嵌入图**原始字节**（保真、且比重新渲染更小）；
    没有覆盖页面的嵌入图时（矢量绘制的封面等）才整页渲染。
    """
    try:
        page_area = abs(page.rect.width * page.rect.height) or 1.0
    except Exception:
        page_area = 1.0
    best: dict | None = None
    best_area = 0.0
    for blk in page.get_text("dict").get("blocks", []):
        if blk.get("type") != 1:
            continue
        x0, y0, x1, y1 = blk.get("bbox") or (0, 0, 0, 0)
        area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        if area > best_area:
            best, best_area = blk, area
    # 该页没有文字层，页内最大的图基本就是这页的"内容本身"（封面、图表、
    # 插图）；即便它只占页面的两三成（图表上方留白），也优先用原图字节。
    if best is not None and best_area / page_area >= 0.2:
        got = _pdf_image_bytes(best)
        if got:
            fname = _register_pdf_image(got[0], got[1], images, digest)
            if fname:
                return fname
    return _render_page_image(page, images, digest)


def _render_page_image(page, images: dict[str, bytes],
                       digest: dict[str, str]) -> str | None:
    """把整页渲染成图片（矢量封面 / 无嵌入图的页面兜底）。"""
    try:
        try:
            import pymupdf as fitz
        except ImportError:  # pragma: no cover - 旧包名
            import fitz
        pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
        try:
            data = pix.tobytes("jpeg", jpg_quality=85)   # 扫描/照片页用 JPEG，避免体积失控
            return _register_pdf_image(data, "jpeg", images, digest)
        except Exception:
            return _register_pdf_image(pix.tobytes("png"), "png", images, digest)
    except Exception:
        return None


_TOC_PAGENUM_RE = re.compile(r"^\s*\d{1,4}\s*$")


def _filter_toc_page_numbers(toc: list) -> list:
    """过滤 FreePic2Pdf 等工具生成的「纯页码」书签（如 1..247），保留真实章节名。"""
    if not toc:
        return toc
    digits = [t for t in toc if _TOC_PAGENUM_RE.match(t[1] or "")]
    if digits and len(digits) / len(toc) > 0.5:
        return [t for t in toc if not _TOC_PAGENUM_RE.match(t[1] or "")]
    return toc


def _detect_pdf_headings(pages_sizes: list[list[tuple[str, float]]]) -> list[tuple[int, str]]:
    from collections import Counter

    # 正文字号 = 出现次数最多的字号（并列取较小者）；标题必须明显更大
    cnt = Counter(round(sz, 1) for page in pages_sizes for _, sz in page if sz > 0)
    if not cnt:
        return []
    body_size = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    threshold = body_size * 1.35
    out: list[tuple[int, str]] = []
    for pno, lines in enumerate(pages_sizes):
        for text, sz in lines:
            t = text.strip()
            if (sz >= threshold and 0 < len(t) <= 60
                    and not t.endswith(("。", "！", "？", "；", ".", "!", "?"))):
                out.append((pno, t))
    return out
