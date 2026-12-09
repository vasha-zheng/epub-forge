# -*- coding: utf-8 -*-
"""回归测试：OCR 引擎不可用时，PDF 解析必须降级而不是整本失败。

复现的线上故障（打包版 exe，2026-12-09）:
    错误: [Errno 2] No such file or directory:
          '...\\_MEI000057302\\rapidocr_onnxruntime\\config.yaml'

成因: PyInstaller 只收集 .py，rapidocr_onnxruntime 的 config.yaml /
models/*.onnx 数据文件没进包 → 只要 PDF 里有一页没有文字层（封面、插页），
OCR 初始化就抛 FileNotFoundError，而 _parse_pdf 只捕获 RuntimeError，
异常一路抛到 GUI 线程 → 整本 PDF 转换失败。

本测试用「拷一份去掉 config.yaml / models 的 rapidocr 包」来模拟打包环境，
断言:
  1. parse_document 不抛异常；
  2. 有文字层的 PDF 仍能解析出正文（块数 > 0）；
  3. 产生可读的 OCR 失败警告（含页号与原因）。

用法: python tests/check_ocr_fallback.py
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DEPS = os.path.join(ROOT, ".deps")
if os.path.isdir(DEPS):
    sys.path.insert(0, DEPS)

RAPID = os.path.join(DEPS, "rapidocr_onnxruntime")


def _simulate_frozen_env() -> str:
    """造一个缺数据文件的 rapidocr 副本并放到 sys.path 最前面（模拟打包环境）。"""
    fake = tempfile.mkdtemp(prefix="epubforge_frozen_")
    shutil.copytree(RAPID, os.path.join(fake, "rapidocr_onnxruntime"),
                    ignore=shutil.ignore_patterns("*.yaml", "models", "__pycache__"))
    sys.path.insert(0, fake)
    for mod in [k for k in sys.modules if k.startswith("rapidocr_onnxruntime")]:
        del sys.modules[mod]
    return fake


def _make_pdf(path: str) -> None:
    """造一个「第 1 页有文字层、第 2 页无文字层」的 PDF（复现触发条件）。"""
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Chapter 1  Hello EPUB", fontsize=20, fontname="helv")
    page.insert_text((72, 140), "This page has a real text layer.", fontsize=12, fontname="helv")
    doc.new_page()          # 空白页：无文字层 → 会触发 OCR
    doc.save(path)
    doc.close()


def run() -> int:
    from epubforge.sources import parse_document

    if not os.path.isdir(RAPID):
        print("跳过: 未安装 rapidocr_onnxruntime（.deps 缺失），本用例不适用。")
        return 0

    pdf = os.path.join(ROOT, "samples", "manual.pdf")
    if not os.path.isfile(pdf):
        print(f"跳过: 缺少样例 {pdf}")
        return 0

    tmp_pdf = os.path.join(tempfile.mkdtemp(prefix="epubforge_case_"), "mixed.pdf")
    _make_pdf(tmp_pdf)

    fake = _simulate_frozen_env()
    failed = 0
    try:
        # 该 PDF 第 2 页无文字层 → 会触发 OCR 初始化（模拟打包环境必失败）
        doc = parse_document(tmp_pdf, ocr=True)
        if not doc.blocks:
            failed += 1
            print("!! 解析结果为空（降级失败，正文被 OCR 异常吞掉）")
        ocr_warn = [w for w in doc.warnings if "OCR" in w]
        if not ocr_warn:
            failed += 1
            print("!! 未给出 OCR 失败警告（用户无法判断为什么少了内容）")
        else:
            print(f"OCR 警告: {ocr_warn[0][:110]}")
        print(f"解析块数: {len(doc.blocks)}（有文字层的页面应正常提取）")

        # 纯扫描版 PDF：不崩即可（结果为空是预期）
        scan = os.path.join(ROOT, "test_out", "scan_subset.pdf")
        if os.path.isfile(scan):
            d2 = parse_document(scan, ocr=True)
            print(f"纯扫描版 PDF: {len(d2.blocks)} 块，警告 {len(d2.warnings)} 条（未抛异常）")
    except Exception as exc:
        failed += 1
        print(f"!! 解析抛出异常（应降级而非失败）: {type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(fake, ignore_errors=True)
        shutil.rmtree(os.path.dirname(tmp_pdf), ignore_errors=True)

    print("通过" if failed == 0 else f"{failed} 项失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
