# -*- coding: utf-8 -*-
"""PyInstaller 打包脚本：生成独立可执行程序。

用法:
    python build_exe.py              # onedir（默认，推荐）
    python build_exe.py --onefile    # 单文件（体积大、每次启动都要解包，慢）

产物:
    onedir  -> dist/EpubForge/EpubForge.exe（整个目录一起分发）
    onefile -> dist/EpubForge.exe

为什么默认 onedir：
    单文件模式每次启动都要把整个包解压到 %TEMP%\\_MEIxxxxxx，退出再删。
    包越大启动越慢，且杀软会把解压出来的上万个文件逐个扫描。onedir 直接
    从磁盘映射 DLL，不产生解包开销，冷启动通常 1~3 秒。

为什么需要这么长的排除清单：
    PyInstaller 会静态扫描每个模块里的 import 语句——包括函数体内、永远
    不会执行的调试代码。onnxruntime/__init__.py 的 print_debug_info() 里有
    一句 `from .transformers.machine_info import get_device_info`，而
    machine_info.py 里又有一句 `import torch`，于是整条链被拉进来：
        rapidocr -> onnxruntime -> onnxruntime.transformers.machine_info
                 -> torch(3.6GB, 含全部 CUDA DLL)
                 -> transformers -> diffusers
    实测这一步让产物从 ~0.5GB 膨胀到 4.18GB。下面的排除项就是切断这条链。
"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))

HERE = os.path.abspath(os.path.dirname(__file__))

# ---------------------------------------------------------------- 排除清单
# 分四组：每条都写清"为什么排"。加新项请沿用这个格式，别只写模块名。
EXCLUDES = [
    # --- 组 1：静态分析误报拖进来的深度学习/媒体栈（本应用完全不用）---
    # 触发链见文件头注释；torch 一个就 3.6GB（含 CUDA/cuDNN DLL），必须切。
    "torch", "torchgen", "torchvision", "torchaudio", "functorch",
    "triton", "xformers",
    # torch.testing._internal.common_distributed 会 import transformers，
    # 而 transformers.models.vibevoice 又 import diffusers，三级连带。
    "transformers", "diffusers", "accelerate", "peft", "bitsandbytes",
    "deepspeed",
    # transformers 的可选后端：分词器、权重格式、Hub 下载、音视频解码。
    # 本项目只做 EPUB 打包，不下载也不推理模型。
    "tokenizers", "safetensors", "huggingface_hub", "hf_xet", "datasets", "av",
    # 只被 torch 用到的数学/图论库，纯 Python 但体积不小。
    "sympy", "networkx",

    # --- 组 2：onnxruntime 的非推理子包 ---
    # 我们只用 InferenceSession 做 OCR 前向推理；transformers/quantization/
    # tools/training 是模型转换与量化工具链，占 30MB+ 且正是 torch 的入口。
    "onnxruntime.transformers", "onnxruntime.quantization",
    "onnxruntime.tools", "onnxruntime.training",

    # --- 组 3：PySide6 未使用的 Qt 模块 ---
    # 界面只有 Widgets：无 QML/Quick、无 3D、无多媒体、无 WebEngine、无图表。
    # 单个 QtWebEngineCore 就上百 MB，必须排。
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuick3D", "PySide6.Qt3DCore",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick", "PySide6.QtCharts",
    "PySide6.QtDataVisualization", "PySide6.QtBluetooth",
    "PySide6.QtPositioning", "PySide6.QtSerialPort", "PySide6.QtSql",
    "PySide6.QtTest", "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets",

    # --- 组 4：系统环境里与本项目无关的第三方包 ---
    # 打包用的是系统 Python，site-packages 里装了什么就可能被扫进来。
    # yt_dlp 带一套内置 PyInstaller hook，曾单独导致 145MB -> 2.6GB。
    "yt_dlp", "yt_dlp_ejs",
    # 无网络请求（PDF 解析、OCR、EPUB 生成全部本地完成）。
    "requests", "urllib3", "curl_cffi", "httpx", "aiohttp", "websockets",
    # 无加密/密钥存储需求。
    "Cryptodome", "Crypto", "secretstorage", "keyring",
    # 无音视频元数据处理。
    "mutagen", "brotli",
    # GUI 已用 PySide6，不需要 Tk。
    "tkinter", "_tkinter",
    # 测试/交互式环境，运行时用不到。
    "pytest", "_pytest", "IPython", "jupyter", "notebook",
    # 绘图库（只被已排除的 torch/transformers 用到）。
    "matplotlib", "seaborn", "plotly",
]


def main():
    try:
        import PyInstaller.__main__  # noqa: F401
    except ImportError:
        print("未安装 PyInstaller。请先执行: pip install pyinstaller")
        sys.exit(1)

    # 默认 onedir；显式给 --onefile 才回退到单文件
    onefile = "--onefile" in sys.argv
    icon = os.path.join(HERE, "assets", "app.ico")
    args = [
        os.path.join(HERE, "run.py"),
        "--name", "EpubForge",
        "--noconfirm",
        "--clean",
        "--windowed",                 # 不弹出控制台窗口
        "--icon", icon if os.path.exists(icon) else "NONE",
        "--collect-submodules", "ebooklib",
        # UPX 会把 DLL 再压一层，启动时逐个解压反而更慢，而且压过的 exe
        # 更容易被 Windows Defender 深度扫描/误报。明确关掉。
        "--noupx",
    ]
    # 图标打进包内, GUI 运行时通过 sys._MEIPASS/assets/app.ico 设窗口图标
    if os.path.exists(icon):
        args += ["--add-data", f"{icon};assets"]
    # .deps 依赖目录加入 PyInstaller 模块搜索路径：PySide6 等依赖由 .deps
    # 提供（run.py 的 sys.path.insert 只在运行时生效，Analysis 静态扫描看
    # 不到），不加会导致 exe 启动报 ModuleNotFoundError: No module named
    # 'PySide6'。
    deps_dir = os.path.join(HERE, ".deps")
    if os.path.isdir(deps_dir):
        args += ["--paths", deps_dir]
        # OCR 引擎（rapidocr_onnxruntime）的 config.yaml 与 models/*.onnx
        # 是运行时读取的数据文件，PyInstaller 不会自动收集 .py 以外的文件。
        # 缺了它们，扫描版 PDF / 含图片页的 PDF 在 OCR 初始化时会报
        # FileNotFoundError: .../rapidocr_onnxruntime/config.yaml
        rapid_dir = os.path.join(deps_dir, "rapidocr_onnxruntime")
        cfg = os.path.join(rapid_dir, "config.yaml")
        if os.path.isfile(cfg):
            args += ["--add-data", f"{cfg};rapidocr_onnxruntime"]
        models_dir = os.path.join(rapid_dir, "models")
        if os.path.isdir(models_dir):
            args += ["--add-data", f"{models_dir};rapidocr_onnxruntime/models"]

    args.append("--onefile" if onefile else "--onedir")

    for e in EXCLUDES:
        args += ["--exclude-module", e]

    print(f"打包模式: {'onefile（单文件）' if onefile else 'onedir（目录）'}")
    print(f"排除模块: {len(EXCLUDES)} 项")
    print("PyInstaller 参数:", " ".join(args))
    from PyInstaller.__main__ import run
    run(args)

    if onefile:
        out = os.path.join(HERE, "dist", "EpubForge.exe")
    else:
        out = os.path.join(HERE, "dist", "EpubForge", "EpubForge.exe")
    if os.path.exists(out):
        print("打包完成:", out)
        if not onefile:
            print("分发时请复制整个 dist/EpubForge 目录（不是单个 exe）。")
    else:
        print("打包失败：未生成", out)
        sys.exit(1)


if __name__ == "__main__":
    main()
