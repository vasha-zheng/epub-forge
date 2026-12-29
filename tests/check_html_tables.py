# -*- coding: utf-8 -*-
"""从 Markdown / HTML 生成 EPUB，核对章节里的表格结构及图片归属。"""
import posixpath
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if (ROOT / ".deps").is_dir():
    sys.path.insert(0, str(ROOT / ".deps"))

from epubforge.builder import BookMeta, build_epub  # noqa: E402
from epubforge.chapter import SegmentOptions, segment  # noqa: E402
from epubforge.sources import parse_document  # noqa: E402


class TableExportTest(unittest.TestCase):
    def export(self, source):
        doc = parse_document(source)
        chapters, _ = segment(doc, SegmentOptions(no_split=True))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "book.epub"
            build_epub(chapters, BookMeta(title=doc.title), output, images=doc.images)
            with zipfile.ZipFile(output) as book:
                chapter = next(n for n in book.namelist() if "/text/chap" in n)
                root = ET.fromstring(book.read(chapter))
                for img in root.findall(".//{*}img"):
                    target = posixpath.join(posixpath.dirname(chapter), img.get("src"))
                    self.assertIn(posixpath.normpath(target), book.namelist())
        return doc, root

    def test_markdown_guide_table(self):
        doc, root = self.export(ROOT / "samples" / "guide.md")
        self.assertEqual(doc.fmt, "md")
        table = root.find(".//{*}table")
        self.assertIsNotNone(table)
        headers = [cell.text for cell in table.findall(".//{*}th")]
        self.assertEqual(headers, ["格式", "扩展名", "分章依据"])
        self.assertEqual(len(table.findall("./{*}tbody/{*}tr")), 5)
        self.assertIsNotNone(root.find(".//{*}figure/{*}img"))

    def test_markdown_table_preserves_image_order_and_alt_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "demo.png").write_bytes((ROOT / "samples/assets/demo.png").read_bytes())
            source = folder / "book.md"
            source.write_text(
                "![表前](demo.png)\n\n"
                "| 项目 | 插图 |\n| --- | --- |\n"
                "| 本地 | ![表内](demo.png) |\n"
                "| 远程 | ![未下载](https://example.invalid/pic.png) |\n\n"
                "![表后](demo.png)\n",
                encoding="utf-8",
            )
            doc, root = self.export(source)
        self.assertEqual([img.get("alt") for img in root.findall(".//{*}img")],
                         ["表前", "表内", "表后"])
        self.assertIsNotNone(root.find(".//{*}td/{*}img"))
        self.assertEqual(root.findall(".//{*}td")[-1].text, "未下载")
        self.assertTrue(any("跳过网络图片" in warning for warning in doc.warnings))

    def test_html_images_stay_in_their_cells(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            picture = (ROOT / "samples" / "assets" / "demo.png").read_bytes()
            (folder / "demo.png").write_bytes(picture)
            source = folder / "book.html"
            source.write_text("""
                <table>
                  <caption>对照</caption>
                  <tr><th colspan="2">示例</th></tr>
                  <tr><td>左图</td><td><img src="demo.png" alt="插图"></td></tr>
                  <tr><td>右图</td><td><img src="missing.png" alt="待补"></td></tr>
                </table>
            """, encoding="utf-8")
            doc, root = self.export(source)
        self.assertEqual(list(doc.images.values()), [picture])
        self.assertTrue(any("missing.png" in warning for warning in doc.warnings))
        table = root.find(".//{*}table")
        self.assertIsNotNone(table)
        self.assertEqual(table.findtext("{*}caption"), "对照")
        self.assertEqual(table.find(".//{*}th").get("colspan"), "2")
        cells = table.findall(".//{*}td")
        self.assertEqual(cells[1].find("{*}img").get("alt"), "插图")
        self.assertEqual(cells[3].text, "待补")
        self.assertEqual(len(root.findall(".//{*}img")), 1)


if __name__ == "__main__":
    unittest.main()
