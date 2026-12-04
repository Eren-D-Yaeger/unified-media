"""安装/查看离线文本翻译语言包（Argos 或 opus-mt，可重复执行）。

两条安装路径，用 ``--engine`` 区分：

``--engine argos``（默认）
    本项目的文本翻译直接用 CTranslate2 加载 Argos 模型目录
    （``<models>/translate/<src>_<dst>/``），**不依赖 argostranslate 这个包**。
    所以"装一个语言包"= 把官方 ``.argosmodel``（本质是 zip）解到该目录。

``--engine opus``
    从 HuggingFace 取**已转好的 CTranslate2** opus-mt（Marian）模型，
    落到 ``<models>/translate/opus_<src>_<dst>/``，与 Argos 的 ``<src>_<dst>``
    **并存不覆盖**。opus-mt 用**两个** SentencePiece 词表（``source.spm`` +
    ``target.spm``），不是 Argos 那种单 ``sentencepiece.model``；目录是扁平的
    （``model.bin`` 与词表同级，没有 ``model/`` 子目录）。

用法（在仓库根执行）：

    # 看官方索引里有哪些中英方向
    .venv\\Scripts\\python.exe scripts\\ai\\install_translate_pair.py --list zh en

    # 装 Argos 英→中（会同时写 models\\ 与 dist\\models\\，供源码态与打包版共用）
    .venv\\Scripts\\python.exe scripts\\ai\\install_translate_pair.py --pair en zh

    # 装 opus-mt 中英双向（两个方向可分别装）
    .venv\\Scripts\\python.exe scripts\\ai\\install_translate_pair.py --engine opus --pair en zh
    .venv\\Scripts\\python.exe scripts\\ai\\install_translate_pair.py --engine opus --pair zh en

    # 只看会做什么，不下载
    .venv\\Scripts\\python.exe scripts\\ai\\install_translate_pair.py --engine opus --pair en zh --dry-run

设计要点：
- Argos **只从官方索引取包**，不碰第三方镜像；索引地址可被 ``--index`` 覆盖。
- opus **只从 HuggingFace 官方域名取文件**，仓库名固定在本文件内（可查可改）。
- 下载到临时目录、校验文件齐全、**最后才替换**目标目录（失败不会留下半截模型）。
- 缺必需文件（Argos: ``model/model.bin`` + ``sentencepiece.model``；
  opus: ``model.bin``/``shared_vocabulary.json``/``source.spm``/``target.spm``/``config.json``）
  一律视为无效，直接报错并保留原目录不动。
- 已装且校验通过则跳过（``--force`` 可强制重装）。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INDEX = "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json"
#: 目标目录：源码态与打包版各一份（打包版读的是 exe 同级的 models）
TARGETS = (REPO_ROOT / "models" / "translate", REPO_ROOT / "dist" / "models" / "translate")
#: 一个语言包必须具备的文件（缺任一即视为不完整）
REQUIRED = ("model/model.bin", "sentencepiece.model")

#: opus-mt（Marian）已转 CTranslate2 的 HuggingFace 仓库名（仅这两个，不存在回退镜像）
OPUS_REPOS: dict[tuple[str, str], str] = {
    ("en", "zh"): "gaudi/opus-mt-en-zh-ctranslate2",
    ("zh", "en"): "gaudi/opus-mt-zh-en-ctranslate2",
}
#: opus 模型目录**扁平**存放（没有 model/ 子目录），且用双 SentencePiece 词表
OPUS_REQUIRED = ("model.bin", "shared_vocabulary.json", "source.spm", "target.spm", "config.json")
#: 下载顺序：小文件先落（失败得快），大文件最后
OPUS_FILES = ("config.json", "shared_vocabulary.json", "source.spm", "target.spm", "model.bin")
OPUS_HF_BASE = "https://huggingface.co"


def _fetch_json(url: str, timeout: float = 60.0) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": "UnifiedMedia/1.1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 固定官方 https
        return json.loads(response.read().decode("utf-8"))


def _download(url: str, destination: Path, timeout: float = 600.0) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": "UnifiedMedia/1.1"})
    written = 0
    with urllib.request.urlopen(request, timeout=timeout) as response, destination.open("wb") as fh:  # noqa: S310
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            written += len(chunk)
    return written


def find_package(index: object, src: str, dst: str) -> dict | None:
    """在索引里找 ``src -> dst`` 的包（取版本号最大的一个）。"""
    if not isinstance(index, list):
        return None
    matches = [
        item
        for item in index
        if isinstance(item, dict)
        and item.get("from_code") == src
        and item.get("to_code") == dst
        and item.get("links")
    ]
    if not matches:
        return None
    matches.sort(key=lambda item: str(item.get("package_version", "")), reverse=True)
    return matches[0]


def pair_ok(directory: Path) -> bool:
    return all((directory / name).is_file() for name in REQUIRED)


def opus_pair_dir_name(src: str, dst: str) -> str:
    """opus 模型目录名：``opus_en_zh``（与 Argos 的 ``en_zh`` 并存）。"""
    return f"opus_{src}_{dst}"


def opus_pair_ok(directory: Path) -> bool:
    return all((directory / name).is_file() for name in OPUS_REQUIRED)


def install_opus_pair(
    src: str,
    dst: str,
    *,
    repo: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    targets: tuple[Path, ...] = TARGETS,
) -> int:
    """装一个 opus-mt（Marian，已转 CTranslate2）语言对。

    与 Argos 的差别（都在这里处理，后端侧只看结果）：

    * 目录名 ``opus_<src>_<dst>``，与 ``<src>_<dst>`` 并存；
    * **扁平**布局：``model.bin`` / ``shared_vocabulary.json`` 与两个 ``*.spm`` 同级；
    * 双词表：``source.spm``（编码输入）+ ``target.spm``（解码输出）。
    """
    name = opus_pair_dir_name(src, dst)
    chosen = repo or OPUS_REPOS.get((src, dst))
    print(f"== 目标 opus-mt 模型：{name} ==")
    if not chosen:
        print(
            f"[FAIL] 没有登记 {src}→{dst} 的 opus-mt 仓库（只登记了 "
            f"{'、'.join(f'{s}→{d}' for s, d in OPUS_REPOS)}）。"
            f"可用 --repo 指定 HuggingFace 仓库名。"
        )
        return 1
    print(f"   仓库 {chosen}")

    already = [t for t in targets if opus_pair_ok(t / name)]
    if already and not force:
        for target in already:
            print(f"[SKIP] 已安装且完整：{target / name}")
        if len(already) == len(targets):
            return 0
    if dry_run:
        print("[DRY-RUN] 不下载、不写入。")
        return 0

    with tempfile.TemporaryDirectory(prefix="opus-pair-") as tmp:
        staging = Path(tmp) / name
        staging.mkdir()
        total = 0
        for filename in OPUS_FILES:
            url = f"{OPUS_HF_BASE}/{chosen}/resolve/main/{filename}"
            destination = staging / filename
            try:
                written = _download(url, destination, timeout=1800.0)
            except Exception as exc:  # noqa: BLE001 - 网络/HTTP 都要给可读原因
                print(f"[FAIL] 下载 {filename} 失败：{type(exc).__name__}: {exc}")
                print("       已中止，目标目录未被修改（不会留下半截模型）。")
                return 1
            total += written
            print(f"   {filename}: {written / 1024 / 1024:.1f} MB")
        print(f"   合计 {total / 1024 / 1024:.1f} MB")

        missing = [n for n in OPUS_REQUIRED if not (staging / n).is_file()]
        if missing:
            print(f"[FAIL] 下载内容不完整，缺少：{', '.join(missing)}")
            return 1
        # model.bin 太小基本一定是错误页而不是权重（实测有效模型约 148 MB）
        blob = (staging / "model.bin").stat().st_size
        if blob < 10 * 1024 * 1024:
            print(f"[FAIL] model.bin 只有 {blob} 字节，明显不是真实权重，已放弃安装")
            return 1

        for target in targets:
            final = target / name
            final.parent.mkdir(parents=True, exist_ok=True)
            if final.exists():
                shutil.rmtree(final)
            shutil.copytree(staging, final)
            print(f"[OK] 已安装 -> {final}")
    return 0


def install_pair(
    src: str,
    dst: str,
    *,
    index_url: str = DEFAULT_INDEX,
    force: bool = False,
    dry_run: bool = False,
    targets: tuple[Path, ...] = TARGETS,
) -> int:
    name = f"{src}_{dst}"
    print(f"== 目标语言包：{name} ==")

    index = _fetch_json(index_url)
    package = find_package(index, src, dst)
    if package is None:
        print(f"[FAIL] 官方索引里没有 {name} 这个方向。可先用 --list 查看可用方向。")
        return 1

    version = package.get("package_version", "?")
    link = str(package["links"][0])
    print(f"   版本 {version}")
    print(f"   来源 {link}")

    already = [t for t in targets if pair_ok(t / name)]
    if already and not force:
        for target in already:
            print(f"[SKIP] 已安装且完整：{target / name}")
        if len(already) == len(targets):
            return 0

    if dry_run:
        print("[DRY-RUN] 不下载、不写入。")
        return 0

    with tempfile.TemporaryDirectory(prefix="argos-pair-") as tmp:
        archive = Path(tmp) / f"{name}.argosmodel"
        print("   下载中…")
        size = _download(link, archive)
        print(f"   已下载 {size / 1024 / 1024:.1f} MB")

        staging = Path(tmp) / "staging"
        staging.mkdir()
        with zipfile.ZipFile(archive) as zf:
            # 包内统一有一个顶层目录（如 translate-en_zh-1_9/），需要剥掉
            tops = {entry.split("/")[0] for entry in zf.namelist() if "/" in entry}
            prefix = f"{tops.pop()}/" if len(tops) == 1 else ""
            for entry in zf.namelist():
                if entry.endswith("/"):
                    continue
                relative = entry[len(prefix):] if prefix and entry.startswith(prefix) else entry
                if not relative:
                    continue
                destination = staging / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(entry) as src_fh, destination.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)

        if not pair_ok(staging):
            missing = [n for n in REQUIRED if not (staging / n).is_file()]
            print(f"[FAIL] 包内容不完整，缺少：{', '.join(missing)}")
            return 1

        for target in targets:
            final = target / name
            final.parent.mkdir(parents=True, exist_ok=True)
            if final.exists():
                shutil.rmtree(final)
            shutil.copytree(staging, final)
            print(f"[OK] 已安装 -> {final}")
    return 0


def list_pairs(index_url: str, languages: tuple[str, ...]) -> int:
    index = _fetch_json(index_url)
    if not isinstance(index, list):
        print("[FAIL] 索引格式异常")
        return 1
    rows = [
        (item.get("from_code"), item.get("to_code"), item.get("package_version"))
        for item in index
        if isinstance(item, dict)
        and (not languages or (item.get("from_code") in languages and item.get("to_code") in languages))
    ]
    rows.sort()
    for src, dst, version in rows:
        print(f"  {src}_{dst}  v{version}")
    print(f"共 {len(rows)} 个")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装离线翻译模型（Argos / opus-mt）")
    parser.add_argument("--engine", choices=("argos", "opus"), default="argos",
                        help="argos（默认，模型在 <models>/translate/<src>_<dst>）"
                             " / opus（模型在 <models>/translate/opus_<src>_<dst>）")
    parser.add_argument("--pair", nargs=2, metavar=("SRC", "DST"), help="要安装的方向，如 --pair en zh")
    parser.add_argument("--list", nargs="*", metavar="LANG", help="列出索引里的包，可限定语言，如 --list zh en")
    parser.add_argument("--index", default=DEFAULT_INDEX, help="Argos 索引 URL")
    parser.add_argument("--repo", default=None,
                        help="opus 专用：覆盖 HuggingFace 仓库名（默认按 OPUS_REPOS 表）")
    parser.add_argument("--force", action="store_true", help="已安装也重装")
    parser.add_argument("--dry-run", action="store_true", help="只检查，不下载")
    args = parser.parse_args(argv)

    if args.engine == "opus":
        if args.list is not None:
            print("opus-mt 已登记的仓库：")
            for (src, dst), repo in sorted(OPUS_REPOS.items()):
                print(f"  {opus_pair_dir_name(src, dst)}  <- {repo}")
            return 0
        if not args.pair:
            parser.print_help()
            return 2
        src, dst = args.pair
        return install_opus_pair(
            src, dst, repo=args.repo, force=args.force, dry_run=args.dry_run
        )

    if args.list is not None:
        return list_pairs(args.index, tuple(args.list))
    if args.pair:
        src, dst = args.pair
        return install_pair(src, dst, index_url=args.index, force=args.force, dry_run=args.dry_run)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())