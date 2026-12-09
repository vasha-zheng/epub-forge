# -*- coding: utf-8 -*-
"""回归测试：PDF → EPUB 必须保留页面里的全部图片。

覆盖的故障点（此前 _parse_pdf 完全不做图片处理）:
  * page.get_text("blocks") 只取 type==0 的文字块，图片块被直接丢掉；
  * 从不生成 kind="image" 的 Block，也不往 ParsedDocument.images 登记字节，
    所以 EPUB 里连 <img> 标签都没有。

断言:
  1. 每处图片都变成 image 块，且按纵向位置落回原位置（文-图-文 顺序不乱）；
  2. 同一张图在多页重复出现时只存一份文件，但每处引用都保留；
  3. 带透明通道的图转成 PNG（alpha 不丢），其余按原格式嵌入；
  4. 生成的 EPUB 内图片文件齐全，章节 <img src> 无失效引用；
  5. 行内「注」徽章（小图 + 内部链接）不当独立插图，而是插回原句的字符位置：
     text 模式生成纯文本〔注〕，image 模式生成行内 <img class="note-mark">。
     断言按 epubforge.sources._INLINE_MARK_MODE 的当前取值自适应。

用法: python tests/check_pdf_images.py
"""
import io
import os
import re
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DEPS = os.path.join(ROOT, ".deps")
if os.path.isdir(DEPS):
    sys.path.insert(0, DEPS)

OUT = os.path.join(ROOT, "test_out")


def _make_pdf(path: str, jpg: str, png: str, badge: str) -> None:
    """造一个含"文-图-文"结构、同一张图重复出现、且带行内「注」徽章的 PDF。"""
    import pymupdf as fitz

    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 90), "Before image paragraph.", fontsize=14, fontname="helv")
    p1.insert_image(fitz.Rect(72, 120, 272, 240), filename=jpg)
    p1.insert_text((72, 300), "After image paragraph.", fontsize=14, fontname="helv")

    p2 = doc.new_page()
    p2.insert_image(fitz.Rect(72, 72, 272, 192), filename=jpg)   # 同一张图，复用
    p2.insert_image(fitz.Rect(72, 220, 132, 280), filename=png)  # 带透明通道
    p2.insert_text((72, 340), "Second page text.", fontsize=14, fontname="helv")

    # 第 3 页：正文行内嵌一枚 8pt 的「注」徽章 + 指向本页的内部链接
    p3 = doc.new_page()
    p3.insert_text((72, 100), "Sentence with a note mark", fontsize=14, fontname="helv")
    p3.insert_image(fitz.Rect(246, 96, 254, 104), filename=badge)
    p3.insert_text((72, 130), "continues after the mark.", fontsize=14, fontname="helv")
    p3.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(246, 96, 254, 104),
                    "page": 2, "to": fitz.Point(72, 340)})

    doc.save(path)
    doc.close()


def _make_images(jpg_path: str, png_path: str, badge_path: str) -> None:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (300, 180), (200, 60, 60))
    ImageDraw.Draw(img).rectangle([20, 20, 280, 160], outline=(255, 255, 255), width=6)
    img.save(jpg_path, "JPEG", quality=90)

    rgba = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).ellipse([10, 10, 110, 110], fill=(30, 120, 220, 160))
    rgba.save(png_path, "PNG")

    # 「注」徽章：72×72 带透明通道的小圆章（实际排版只占 8pt）
    badge = Image.new("RGBA", (72, 72), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    d.ellipse([2, 2, 70, 70], fill=(120, 100, 100, 255), outline=(255, 255, 255, 255), width=4)
    d.text((22, 24), "Z", fill=(255, 255, 255, 255))
    badge.save(badge_path, "PNG")


def run() -> int:
    from epubforge.builder import BookMeta, build_epub
    from epubforge.chapter import SegmentOptions, segment
    from epubforge.sources import _INLINE_MARK_MODE, parse_document

    # image 模式：徽章作为图片进包，句内是 <img class="note-mark">
    # text  模式：徽章不进包，句内是纯文本 〔注〕
    img_mode = _INLINE_MARK_MODE == "image"
    n_pkg_imgs = 3 if img_mode else 2      # 2 张插图 + (image 模式下 1 枚徽章)
    n_refs = 4 if img_mode else 3          # 每张图 1 处引用

    tmp = tempfile.mkdtemp(prefix="epubforge_img_")
    jpg = os.path.join(tmp, "pic.jpg")
    png = os.path.join(tmp, "logo.png")
    badge = os.path.join(tmp, "note-badge.png")
    pdf = os.path.join(tmp, "with-images.pdf")
    _make_images(jpg, png, badge)
    _make_pdf(pdf, jpg, png, badge)

    failed = 0
    doc = parse_document(pdf, ocr=False)
    kinds = [b.kind for b in doc.blocks]

    # 1) 三处图片都解析出来了
    if kinds.count("image") != 3:
        failed += 1
        print(f"!! image 块数量应为 3，实际 {kinds.count('image')}；块序列={kinds}")
    # 2) 去重：两张插图（image 模式下再加一枚徽章）→ 每个文件只存一份
    if len(doc.images) != n_pkg_imgs:
        failed += 1
        print(f"!! 去重后应有 {n_pkg_imgs} 个图片文件，实际 {len(doc.images)}: {list(doc.images)}")
    # 3) 透明图必须是带 alpha 的 PNG
    alpha_ok = False
    from PIL import Image
    for name, data in doc.images.items():
        im = Image.open(io.BytesIO(data))
        if name.endswith(".png") and im.mode in ("RGBA", "LA"):
            alpha_ok = True
    if not alpha_ok:
        failed += 1
        print("!! 带透明蒙版的图未保留 alpha 通道")
    # 4) 位置：第 1 页应为 文 → 图 → 文
    if kinds[:3] != ["para", "image", "para"]:
        failed += 1
        print(f"!! 第 1 页顺序应为 文-图-文，实际 {kinds[:3]}")
    # 5) 第 2 页两张图 + 一段文
    if kinds[3:6] != ["image", "image", "para"]:
        failed += 1
        print(f"!! 第 2 页顺序应为 图-图-文，实际 {kinds[3:6]}")
    # 6) 行内「注」徽章 → 行内文本标记，且不占独立插图位
    note_paras = [b.text for b in doc.blocks if "〔注〕" in b.text]
    if not note_paras:
        failed += 1
        print("!! 行内注释徽章未转成〔注〕文本标记")
    elif "note mark〔注〕" not in note_paras[0]:
        failed += 1
        print(f"!! 〔注〕未落在原句位置: {note_paras[0]!r}")
    if kinds.count("image") != 3:
        failed += 1
        print(f"!! 徽章不应计入插图（应为 3 处插图），实际 {kinds.count('image')}")
    # 7) 行内标记的 HTML 形态随模式变化，位置都在原句字符位置上
    if img_mode:
        note_html = [b.html for b in doc.blocks
                     if '<img class="note-mark"' in (b.html or "")]
        if not note_html:
            failed += 1
            print("!! 徽章未生成行内 <img class=\"note-mark\">")
        elif 'note mark<img class="note-mark"' not in note_html[0]:
            failed += 1
            print(f"!! 行内徽章未落在原句位置: {note_html[0][:90]!r}")
    else:
        span = '<span class="note-mark">〔注〕</span>'
        note_html = [b.html for b in doc.blocks
                     if '<span class="note-mark"' in (b.html or "")]
        if not note_html:
            failed += 1
            print("!! 徽章未生成行内 <span class=\"note-mark\">〔注〕</span>")
        elif f'note mark{span}' not in note_html[0]:
            failed += 1
            print(f"!! 行内〔注〕未落在原句位置: {note_html[0][:90]!r}")

    chapters, _ = segment(doc, SegmentOptions(mode="no_split"))
    epub_path = os.path.join(tmp, "with-images.epub")
    build_epub(chapters, BookMeta(title="图片测试"), epub_path, images=doc.images)

    with zipfile.ZipFile(epub_path) as z:
        names = z.namelist()
        pkg_imgs = [n for n in names if n.startswith("EPUB/images/")]
        if len(pkg_imgs) != n_pkg_imgs:
            failed += 1
            print(f"!! EPUB 内应有 {n_pkg_imgs} 个图片文件，实际 {len(pkg_imgs)}: {pkg_imgs}")
        refs = []
        inline = 0
        for n in names:
            if re.search(r"text/chap\d+\.xhtml$", n):
                body = z.read(n).decode("utf-8")
                refs += re.findall(r'<img[^>]+src="([^"]+)"', body)
                inline += len(re.findall(r'<img class="note-mark"', body))
        # 每处插图 1 个 <img>；image 模式下再加 1 处行内徽章
        want_inline = 1 if img_mode else 0
        if len(refs) != n_refs or inline != want_inline:
            failed += 1
            print(f"!! EPUB 章节内应有 {n_refs} 处 <img>（含 {want_inline} 处 note-mark），"
                  f"实际 {len(refs)} 处、note-mark {inline} 处: {refs}")
        missing = [r for r in refs if "EPUB/" + r.replace("../", "") not in names]
        if missing:
            failed += 1
            print(f"!! 失效图片引用: {missing}")

    # 落一份产物方便人工核对
    try:
        os.makedirs(OUT, exist_ok=True)
        keep = os.path.join(OUT, "pdf_images.epub")
        with open(epub_path, "rb") as src, open(keep, "wb") as dst:
            dst.write(src.read())
        print(f"样例产物: {keep}（{os.path.getsize(keep)} B）")
    except OSError:
        pass

    print(f"块序列: {kinds}")
    print(f"图片文件: {sorted(doc.images)}")
    print("通过" if failed == 0 else f"{failed} 项失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
