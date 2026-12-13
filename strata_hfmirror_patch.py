#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
strata_hfmirror_patch.py -- 一键把 Strata 的模型下载重定向到 Hugging Face 镜像站（默认 https://hf-mirror.com）

为什么需要这个脚本
------------------
Strata 原生尊重 HF_ENDPOINT 环境变量，且 strata_control/transfer.py 显式把该主机视为受信 HF 源，
所以「环境变量层」是主要机制，它存在注册表里、不会因 Control 升级而丢失。

但有 3 个模块把 huggingface.co 写死在 f-string / 常量里，环境变量覆盖不到：

    strata_control/hy4_gguf.py        BASE（Hy4 GGUF + vision 投影）
    strata_control/hy4_family.py      TOKENIZER_HF_BASE（tokenizer 回退源）
    strata_control/inkling_family.py  MTP_BASE / DFLASH2_URL / _own_url / hf_base
                                      （Inkling 的 pack、GGUF、GSQ、drafter 全部经 hf_base）

`strata update` 会用官方未打补丁的副本覆盖 components/control/<新版本>/，这 3 处补丁随之失效
（环境变量层仍然有效）。升级后重跑本脚本即可恢复。

安全性
------
* 每个下载都 pin 到 Hugging Face commit 并做 SHA-256 校验，镜像提供的是字节相同的文件，
  因此改主机不会导致校验失败（与 setup.hf_endpoint()、pictures.py 同一规则）。
* 许可证 / 文档类链接（hy4_gguf.LICENSE_URL，blob/main 而非 resolve/）保持指向官方站：
  那是给人读的页面，不是下载。
* 首次修改前自动备份原文件到 <root>/.hfmirror-pristine/，可用 --restore 还原。
* 幂等：已打补丁的文件会被识别并跳过，重复运行安全。
* 补丁基于正则锚点（URL 形态、常量名），不依赖行号，因此对新版本 Control 仍然适用。

用法
----
    python strata_hfmirror_patch.py                 # 打补丁 + 校验（默认）
    python strata_hfmirror_patch.py --dry-run       # 只看会改什么，不写盘
    python strata_hfmirror_patch.py --check         # 只报告当前状态，不改动
    python strata_hfmirror_patch.py --set-env       # 同时（重新）写入用户级环境变量
    python strata_hfmirror_patch.py --restore       # 从备份还原这 3 个文件
    python strata_hfmirror_patch.py --all-versions  # 连 components 下的旧版本一起打
    python strata_hfmirror_patch.py --mirror https://其他镜像.example.com

还原（本方案有两层，还原时分清）
------------------------------
    第 1 层 = 代码补丁（3 个 .py）        ->  --restore
    第 2 层 = 用户级环境变量（8 个）      ->  --unset-env
    两层全部还原                          ->  --restore --unset-env

    python strata_hfmirror_patch.py --restore              # 只还原代码补丁
    python strata_hfmirror_patch.py --unset-env            # 只删环境变量（Strata 已卸载时也能用）
    python strata_hfmirror_patch.py --restore --unset-env  # 彻底还原

    注意：单独 --restore 时，那 8 个环境变量仍在，Strata 依然会走镜像（env 层才是主要机制）。
    脚本会明确提示这一点，不会让人误以为已经全部还原。

退出码：0 成功 / 1 有失败项 / 2 环境或路径问题
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_MIRROR = "https://hf-mirror.com"

#: 需要打补丁的 3 个模块（相对 Control 根目录）
TARGETS = (
    "strata_control/hy4_gguf.py",
    "strata_control/hy4_family.py",
    "strata_control/inkling_family.py",
)

#: 已打补丁的判定标记（存在即视为已完成，保证幂等）
PATCH_MARKERS = {
    "strata_control/hy4_gguf.py": "def hf_host(",
    "strata_control/hy4_family.py": "def tokenizer_hf_base(",
    "strata_control/inkling_family.py": "def hf_host(",
}

PRISTINE_DIR = ".hfmirror-pristine"


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

class Out:
    ok = "  [OK]   "
    skip = "  [SKIP] "
    warn = "  [WARN] "
    fail = "  [FAIL] "
    info = "  [....] "


def say(mark: str, msg: str) -> None:
    print(mark + msg, flush=True)


# ---------------------------------------------------------------------------
# 定位 Control 副本
# ---------------------------------------------------------------------------

def default_roots() -> list[Path]:
    """Strata 的 Control 副本：安装目录一份，组件更新器装的活跃版本一份（应用实际运行后者）。"""
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    roots: list[Path] = []

    install = local / "Programs" / "Strata" / "control"
    if install.is_dir():
        roots.append(install)

    components = Path(os.environ.get("STRATA_COMPONENTS_DIR") or (local / "Strata" / "components"))
    control_dir = components / "control"
    active = _active_version(control_dir)
    if active is not None:
        roots.append(control_dir / active)

    # 去重，保序
    seen, uniq = set(), []
    for r in roots:
        try:
            key = r.resolve()
        except OSError:
            key = r
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq


def all_version_roots() -> list[Path]:
    """components/control 下的每个版本目录（含非活跃的旧版本）。"""
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    control_dir = Path(os.environ.get("STRATA_COMPONENTS_DIR") or (local / "Strata" / "components")) / "control"
    if not control_dir.is_dir():
        return []
    return sorted((p for p in control_dir.iterdir() if p.is_dir() and (p / "strata_control").is_dir()),
                  key=lambda p: p.name)


def _active_version(control_dir: Path) -> str | None:
    """读 components/control/active.json 的 folder 字段（应用真正加载的那一份）。"""
    pointer = control_dir / "active.json"
    try:
        data = json.loads(pointer.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    folder = data.get("folder") if isinstance(data, dict) else None
    if isinstance(folder, str) and re.fullmatch(r"[\w.+-]+", folder) and (control_dir / folder).is_dir():
        return folder
    return None


def looks_like_control(root: Path) -> bool:
    return (root / "strata_control").is_dir() and (root / "strata.py").is_file()


def bundled_python(root: Path) -> Path | None:
    """Control 自带的 Python（校验时用它，保证依赖齐全）。"""
    for name in ("python/python.exe", "python/bin/python3", "python/bin/python"):
        p = root / name
        if p.is_file():
            return p
    return None


# ---------------------------------------------------------------------------
# 补丁规则
# ---------------------------------------------------------------------------

#: 规则 A：把「含 /resolve/ 的 huggingface.co f-string」的主机换成 hf_host()。
#: 只匹配下载 URL，因此 LICENSE_URL（blob/main）不受影响。
RE_FSTRING_RESOLVE = re.compile(r'f"https://huggingface\.co/([^"\n]*?/resolve/[^"\n]*)"')

#: 仅用于「还剩几处写死」的计数：涵盖 f-string 与普通字符串常量（hy4_family 的 TOKENIZER_HF_BASE 属于后者）。
RE_ANY_RESOLVE = re.compile(r'"https://huggingface\.co/[^"\n]*?/resolve/')

#: 模块头部最后一条 import 的位置（helper 插在其后）
RE_IMPORT = re.compile(r"^\s*(?:import|from)\s+\S")
#: 第一条顶层语句（赋值 / def / class），import 块到此为止
RE_FIRST_STMT = re.compile(r"^(?:[A-Za-z_][A-Za-z_0-9]*\s*[:=]|def\s|class\s|@)")

INKLING_HELPER = '''#: The Hugging Face host every download below is built on: HF_ENDPOINT (a mirror, e.g. https://hf-mirror.com) if set, else huggingface.co.
#: Every Inkling download is pinned to a commit and checked by SHA-256, so a mirror serves the same bytes (the same rule as setup.hf_endpoint()
#: and strata_control/pictures.py, #495). Read once at import; set HF_ENDPOINT in the environment before Strata starts.
HF_DEFAULT = "https://huggingface.co"
HF_HOST = (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_DEFAULT


def hf_host() -> str:
    """The Hugging Face host (HF_ENDPOINT mirror or huggingface.co). Kept a function so the pinned-commit helpers below read the one place."""
    return HF_HOST


'''

GENERIC_HELPER = '''HF_DEFAULT = "https://huggingface.co"


def hf_host() -> str:
    """The Hugging Face host, read once at import: HF_ENDPOINT (a mirror, e.g. https://hf-mirror.com) else huggingface.co.
    The pinned revision and every file's SHA-256 are the same whichever host serves them (the same rule as setup.hf_endpoint)."""
    return (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_DEFAULT


'''

#: hy4_family：TOKENIZER_HF_BASE 是普通字符串常量，改成「每次调用时读 HF_ENDPOINT」的函数，
#: 这样即使镜像是在 import 之后才设置的也能生效；同时 TOKENIZER_HF_BASE 保留为官方站，供去重比较。
RE_TOKENIZER_CONST = re.compile(
    r'^TOKENIZER_HF_BASE = "https://huggingface\.co/([^"\n]+)/resolve/main"\s*$', re.M)

TOKENIZER_HELPER_TMPL = '''HF_DEFAULT = "https://huggingface.co"
TOKENIZER_REPO = "{repo}"


def tokenizer_hf_base(endpoint: str | None = None) -> str:
    """Tencent's public repository, on the host HF_ENDPOINT names (a mirror, e.g. https://hf-mirror.com) or huggingface.co. Read at each call,
    as setup.hf_endpoint() and strata_control/pictures.py read it: the tokenizer files are pinned by SHA-256, so a mirror serves the same bytes."""
    base = (endpoint if endpoint is not None else (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/")) or HF_DEFAULT
    return f"{{base}}/{{TOKENIZER_REPO}}/resolve/main"


TOKENIZER_HF_BASE = tokenizer_hf_base()      # kept defined so this module's public surface is unchanged; note it freezes the host at import,
                                             # whereas tokenizer_sources() below calls tokenizer_hf_base() per call (so a mirror set after
                                             # import is still honoured there). The dedup check uses that call-time value, not this constant.'''

#: tokenizer_sources() 里的去重与追加必须用「调用时」的 base，否则和上面追加的 base 不一致，会重复添加源。
RE_TOKENIZER_SOURCES_BODY = re.compile(
    r'(?P<indent>[ \t]+)if not any\(\(s\.get\("base"\) or ""\)\.rstrip\("/"\) == TOKENIZER_HF_BASE for s in out\):\n'
    r'(?P=indent)[ \t]+out\.append\(\{"kind": "http", "base": TOKENIZER_HF_BASE, "files": \{\}\}\)\n')


def _insert_after_imports(text: str, block: str) -> str | None:
    """把 block 插到模块头部 import 块之后；找不到锚点返回 None（不做半截修改）。"""
    lines = text.split("\n")
    last_import = None
    for i, line in enumerate(lines):
        if RE_IMPORT.match(line):
            last_import = i
        elif RE_FIRST_STMT.match(line):
            break
    if last_import is None:
        return None
    out = lines[: last_import + 1] + ["", ""] + block.rstrip("\n").split("\n") + lines[last_import + 1:]
    return "\n".join(out)


def patch_hy4_gguf(text: str) -> tuple[str, list[str]]:
    notes: list[str] = []
    if "def hf_host(" not in text:
        if "import os" not in text:
            raise RuntimeError("hy4_gguf.py 缺少 `import os`，无法注入 hf_host()；请人工检查该版本")
        new = _insert_after_imports(text, GENERIC_HELPER)
        if new is None:
            raise RuntimeError("hy4_gguf.py 找不到 import 锚点，无法注入 hf_host()")
        text = new
        notes.append("注入 hf_host() helper")
    text, n = RE_FSTRING_RESOLVE.subn(r'f"{hf_host()}/\1"', text)
    if n:
        notes.append("BASE 改走 hf_host()（LICENSE_URL 保持官方站）")
    return text, notes


def patch_hy4_family(text: str) -> tuple[str, list[str]]:
    notes: list[str] = []

    m = RE_TOKENIZER_CONST.search(text)
    if m and "def tokenizer_hf_base(" not in text:
        if "import os" not in text:
            raise RuntimeError("hy4_family.py 缺少 `import os`，无法注入 tokenizer_hf_base()")
        text = text[: m.start()] + TOKENIZER_HELPER_TMPL.format(repo=m.group(1)) + text[m.end():]
        notes.append("TOKENIZER_HF_BASE 改为 tokenizer_hf_base()（调用时读 HF_ENDPOINT）")

    m2 = RE_TOKENIZER_SOURCES_BODY.search(text)
    if m2 and "base = tokenizer_hf_base()" not in text:
        ind = m2.group("indent")
        repl = (ind + "base = tokenizer_hf_base()\n"
                + ind + 'if not any((s.get("base") or "").rstrip("/") == base for s in out):\n'
                + ind + '    out.append({"kind": "http", "base": base, "files": {}})\n')
        text = text[: m2.start()] + repl + text[m2.end():]
        notes.append("tokenizer_sources() 去重改用调用时的 base")

    return text, notes


def patch_inkling_family(text: str) -> tuple[str, list[str]]:
    notes: list[str] = []
    if "def hf_host(" not in text:
        if "import os" not in text:
            raise RuntimeError("inkling_family.py 缺少 `import os`，无法注入 hf_host()")
        new = _insert_after_imports(text, INKLING_HELPER)
        if new is None:
            raise RuntimeError("inkling_family.py 找不到 import 锚点，无法注入 hf_host()")
        text = new
        notes.append("注入 HF_HOST / hf_host() helper")
    text, n = RE_FSTRING_RESOLVE.subn(r'f"{hf_host()}/\1"', text)
    if n:
        notes.append("%d 处 resolve URL 改走 hf_host()（MTP_BASE / DFLASH2_URL / _own_url / hf_base）" % n)
    return text, notes


PATCHERS = {
    "strata_control/hy4_gguf.py": patch_hy4_gguf,
    "strata_control/hy4_family.py": patch_hy4_family,
    "strata_control/inkling_family.py": patch_inkling_family,
}


# ---------------------------------------------------------------------------
# 应用补丁
# ---------------------------------------------------------------------------

def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def backup_pristine(root: Path, rel: str, text: str) -> Path:
    """首次修改前存一份原始内容，供 --restore 使用。"""
    dest = root / PRISTINE_DIR / rel.replace("/", os.sep)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        dest.write_bytes(text.encode("utf-8"))
    return dest


def apply_patch(root: Path, rel: str, dry: bool) -> str:
    """返回状态：patched / already / dry / fail。"""
    path = root / rel.replace("/", os.sep)
    if not path.is_file():
        say(Out.warn, "%s 不存在（该版本可能已重构，跳过）" % rel)
        return "skip"

    try:
        text = read_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        say(Out.fail, "%s 读取失败：%s" % (rel, exc))
        return "fail"

    marker = PATCH_MARKERS[rel]
    if marker in text:
        say(Out.skip, "%s 已打补丁" % rel)
        return "already"

    if "https://huggingface.co" not in text:
        say(Out.warn, "%s 未发现 huggingface.co（结构已变？请人工确认）" % rel)
        return "skip"

    try:
        new_text, notes = PATCHERS[rel](text)
    except RuntimeError as exc:
        say(Out.fail, "%s：%s" % (rel, exc))
        return "fail"

    if new_text == text:
        say(Out.warn, "%s 规则未命中任何位置（版本差异？请人工确认）" % rel)
        return "skip"

    if not notes:
        notes = ["已改写"]
    for note in notes:
        say(Out.info, "%s -> %s" % (rel, note))

    if dry:
        say(Out.ok, "%s [dry-run] 将写入 %d 字节（原 %d）" % (rel, len(new_text.encode()), len(text.encode())))
        return "dry"

    backup_pristine(root, rel, text)
    path.write_bytes(new_text.encode("utf-8"))
    say(Out.ok, "%s 已打补丁" % rel)
    return "patched"


def restore(root: Path) -> bool:
    ok = True
    for rel in TARGETS:
        src = root / PRISTINE_DIR / rel.replace("/", os.sep)
        dst = root / rel.replace("/", os.sep)
        if not src.is_file():
            say(Out.warn, "%s 无备份可还原" % rel)
            continue
        if not dst.is_file():
            say(Out.warn, "%s 目标不存在，跳过还原" % rel)
            continue
        shutil.copy2(src, dst)
        say(Out.ok, "%s 已从备份还原" % rel)
        ok = ok and True
    clear_pycache(root)
    return ok


def clear_pycache(root: Path) -> None:
    """清掉这 3 个模块的字节码缓存，避免加载到旧编译结果。"""
    cache = root / "strata_control" / "__pycache__"
    if not cache.is_dir():
        return
    removed = 0
    for stem in ("hy4_gguf", "hy4_family", "inkling_family"):
        for pyc in cache.glob(stem + "*.pyc"):
            try:
                pyc.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        say(Out.info, "清理了 %d 个 .pyc 缓存" % removed)


def _run(cmd: list[str], cwd: Path | None = None, env: dict | None = None,
         timeout: int = 120) -> tuple[int, str, str]:
    """跑子进程并按 utf-8 宽松解码：中文 Windows 的控制台输出常是 GBK，text=True 会直接抛 UnicodeDecodeError。"""
    try:
        proc = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None,
                              env=env, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", "无法启动 %s：%s" % (cmd[0] if cmd else "?", exc)
    dec = lambda b: (b or b"").decode("utf-8", errors="replace")  # noqa: E731
    return proc.returncode, dec(proc.stdout), dec(proc.stderr)


def strata_running() -> bool:
    if os.name != "nt":
        return False
    code, out, _ = _run(["tasklist", "/FI", "IMAGENAME eq Strata.exe", "/NH"], timeout=25)
    return code == 0 and "strata.exe" in out.lower()


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def verify(root: Path, mirror: str) -> bool:
    """用 Control 自带的 Python 编译并导入这 3 个模块，断言解析出的下载 URL 都在镜像上。"""
    py = bundled_python(root) or Path(sys.executable)
    probe = r'''
import sys
sys.path.insert(0, ".")
mirror = sys.argv[1]
from strata_control import hy4_gguf as HG, hy4_family as H, inkling_family as I

checks = {
    "hy4_gguf.BASE":            HG.BASE,
    "hy4 tokenizer fallback":   H.tokenizer_sources()[-1].get("base", ""),
    "inkling pack_base":        I.pack_base(),
    "inkling GGUF base":        I.hf_base(I.UNSLOTH_REPO, I.UNSLOTH_COMMIT),
    "inkling GSQ base":         I.hf_base(I.GSQ_REPO, I.GSQ_COMMIT),
    "inkling MTP_BASE":         I.MTP_BASE,
    "inkling DFLASH2_URL":      I.DFLASH2_URL,
}
bad = 0
for name, url in checks.items():
    good = bool(url) and str(url).startswith(mirror.rstrip("/") + "/")
    if not good:
        bad += 1
    print(("PASS " if good else "FAIL ") + name + " = " + str(url))

lic = getattr(HG, "LICENSE_URL", "")
print(("PASS " if lic.startswith("https://huggingface.co/") else "FAIL ") + "hy4_gguf.LICENSE_URL stays canonical = " + str(lic))
if not lic.startswith("https://huggingface.co/"):
    bad += 1

# tokenizer 源不应因镜像/官方不一致而重复追加
bases = [ (s.get("base") or "").rstrip("/") for s in H.tokenizer_sources() ]
dup = len(bases) != len(set(bases))
print(("FAIL " if dup else "PASS ") + "tokenizer_sources() has no duplicate base")
if dup:
    bad += 1

sys.exit(1 if bad else 0)
'''
    env = dict(os.environ)
    env["HF_ENDPOINT"] = mirror
    env.pop("STRATA_HY4_SOURCE", None)   # 探针要看内置回退源，不能被环境变量遮住
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        code, out, err = _run([py, "-c", probe, mirror], cwd=root, env=env, timeout=180)
    except Exception as exc:  # noqa: BLE001
        say(Out.fail, "校验进程无法启动：%s" % exc)
        return False

    for line in (out or "").splitlines():
        if line.startswith("PASS "):
            say(Out.ok, line[5:])
        elif line.startswith("FAIL "):
            say(Out.fail, line[5:])
        elif line.strip():
            say(Out.info, line)
    if code != 0:
        if code == -1:
            say(Out.fail, err.strip() or "校验进程启动失败")
        for line in (err or "").strip().splitlines()[-8:]:
            say(Out.fail, line)
        return False
    return True


def compile_check(root: Path) -> bool:
    py = bundled_python(root) or Path(sys.executable)
    files = [str((root / rel.replace("/", os.sep))) for rel in TARGETS
             if (root / rel.replace("/", os.sep)).is_file()]
    if not files:
        return True
    code, _out, err = _run([py, "-m", "py_compile"] + files, timeout=120)
    if code == -1:
        say(Out.fail, err.strip() or "py_compile 无法启动")
        return False
    if code != 0:
        say(Out.fail, "py_compile 失败：\n" + (err or "").strip())
        return False
    say(Out.ok, "py_compile 通过（%d 个文件）" % len(files))
    return True


# ---------------------------------------------------------------------------
# 环境变量层
# ---------------------------------------------------------------------------

#: 各 family 的 env 覆盖名 -> (仓库, revision) 的推导来源。
#: 从源码 / shipped JSON 里现读，因此新版本换了 commit 也能自动跟上，不用改脚本。
def derive_sources(root: Path, mirror: str) -> dict[str, str]:
    m = mirror.rstrip("/")
    out: dict[str, str] = {}

    def read(rel: str) -> str:
        p = root / rel.replace("/", os.sep)
        try:
            return read_text(p)
        except (OSError, UnicodeDecodeError):
            return ""

    def const(text: str, name: str) -> str:
        mm = re.search(r'^%s = "([^"]+)"' % re.escape(name), text, re.M)
        return mm.group(1) if mm else ""

    def json_base(rel: str) -> tuple[str, str, str]:
        """从 shipped sources JSON 取 (repo, revision, kind)。"""
        p = root / rel.replace("/", os.sep)
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return "", "", ""
        items = data.get("sources") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return "", "", ""
        for item in items:
            if not isinstance(item, dict):
                continue
            base = str(item.get("base") or "")
            mm = re.search(r"huggingface\.co/([^/]+/[^/]+)/resolve/([^/?#]+)", base)
            if mm:
                return mm.group(1), mm.group(2), str(item.get("kind") or "http")
        return "", "", ""

    # Qwen4
    q = read("strata_control/qwen4_family.py")
    repo = const(q, "HF_REPO")
    jrepo, jrev, _ = json_base("data/qwen4-sources.json")
    repo = repo or jrepo
    if repo:
        out["STRATA_QWEN4_SOURCE"] = "%s/%s/resolve/%s" % (m, repo, jrev or "main")

    # Ling-3.2-Air（大文件分片托管，需要 parts+ 前缀）
    jrepo, jrev, jkind = json_base("data/ling32-sources.json")
    if jrepo:
        prefix = "parts+" if jkind == "http-parts" else ""
        out["STRATA_LING32_SOURCE"] = "%s%s/%s/resolve/%s" % (prefix, m, jrepo, jrev or "main")

    # Hy4-Flash
    jrepo, jrev, jkind = json_base("data/hy4-sources.json")
    if jrepo:
        prefix = "parts+" if jkind == "http-parts" else ""
        out["STRATA_HY4_SOURCE"] = "%s%s/%s/resolve/%s" % (prefix, m, jrepo, jrev or "main")

    # Inkling：pack / GGUF / GSQ / drafter，全部 pin 到 commit
    ik = read("strata_control/inkling_family.py")
    pack_repo = const(ik, "STRATA_REPO")
    pack_commit = const(ik, "STRATA_PACK_COMMIT")
    if pack_repo and pack_commit:
        out["STRATA_INKLING_SOURCE"] = "%s/%s/resolve/%s" % (m, pack_repo, pack_commit)

    gguf_repo = const(ik, "UNSLOTH_REPO")
    gguf_commit = const(ik, "UNSLOTH_COMMIT")
    if gguf_repo and gguf_commit:
        out["STRATA_INKLING_GGUF_SOURCE"] = "%s/%s/resolve/%s" % (m, gguf_repo, gguf_commit)

    gsq_repo = const(ik, "GSQ_REPO")
    gsq_commit = const(ik, "GSQ_COMMIT")
    if gsq_repo and gsq_commit:
        out["STRATA_INKLING_GSQ_SOURCE"] = "%s/%s/resolve/%s" % (m, gsq_repo, gsq_commit)

    # drafter（mtp.safetensors）：仓库写死在 MTP_BASE 那一行，commit 是常量
    mtp_commit = const(ik, "MTP_COMMIT")
    mm = re.search(r"^MTP_BASE = f\"[^\"]*?/([^/{}\s\"]+/[^/{}\s\"]+)/resolve/", ik, re.M)
    if mm and mtp_commit:
        out["STRATA_INKLING_DRAFTER_SOURCE"] = "%s/%s/resolve/%s" % (m, mm.group(1), mtp_commit)

    return out


def report_env(mirror: str, root: Path) -> tuple[bool, dict[str, str]]:
    """报告用户级环境变量现状；返回 (是否齐全, 期望值)。"""
    want = {"HF_ENDPOINT": mirror.rstrip("/")}
    want.update(derive_sources(root, mirror))

    missing, differ = [], []
    for key, val in sorted(want.items()):
        cur = _user_env(key)
        if cur is None:
            missing.append(key)
            say(Out.warn, "%-32s 未设置（期望 %s）" % (key, val))
        elif cur != val:
            differ.append(key)
            say(Out.warn, "%-32s 当前 %s" % (key, cur))
            say(Out.info, "%-32s 期望 %s" % ("", val))
        else:
            say(Out.ok, "%-32s %s" % (key, cur))
    return (not missing and not differ), want


def _user_env(name: str) -> str | None:
    if os.name != "nt":
        return os.environ.get(name)
    try:
        import winreg
    except ImportError:
        return os.environ.get(name)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
        return str(value)
    except OSError:
        return None


#: 本脚本（或它取代的手工操作）会写的用户级环境变量。--unset-env 按这个名单清理，
#: 名单固定，因此即使源码结构变了、derive_sources() 推不出值，也照样能删干净。
OWNED_ENV_VARS = (
    "HF_ENDPOINT",
    "STRATA_QWEN4_SOURCE",
    "STRATA_LING32_SOURCE",
    "STRATA_HY4_SOURCE",
    "STRATA_INKLING_SOURCE",
    "STRATA_INKLING_GGUF_SOURCE",
    "STRATA_INKLING_GSQ_SOURCE",
    "STRATA_INKLING_DRAFTER_SOURCE",
)


def _broadcast_env_change() -> None:
    """广播 WM_SETTINGCHANGE，让新进程尽快看到（已运行的 Strata 仍需重启）。"""
    HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x001A, 0x0002
    try:
        import ctypes
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 5000,
            ctypes.byref(ctypes.c_ulong()))
    except Exception:  # noqa: BLE001 - 广播失败不影响已写入的注册表值
        pass


def set_env(values: dict[str, str]) -> bool:
    """写入用户级环境变量（注册表 HKCU\\Environment）并广播，避免 setx 的 1024 字符截断。"""
    if os.name != "nt":
        say(Out.fail, "--set-env 目前只支持 Windows（其他系统请写入 shell profile）")
        return False
    try:
        import winreg
    except ImportError as exc:
        say(Out.fail, "无法导入 winreg：%s" % exc)
        return False

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
            for name, value in sorted(values.items()):
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
                say(Out.ok, "写入 %s = %s" % (name, value))
    except OSError as exc:
        say(Out.fail, "写注册表失败：%s" % exc)
        return False

    _broadcast_env_change()
    return True


def unset_env(names: tuple[str, ...] = OWNED_ENV_VARS) -> bool:
    """删除用户级环境变量（--unset-env / --restore --unset-env 用）。不存在的项跳过，不算失败。"""
    if os.name != "nt":
        say(Out.fail, "--unset-env 目前只支持 Windows（其他系统请自行清理 shell profile）")
        return False
    try:
        import winreg
    except ImportError as exc:
        say(Out.fail, "无法导入 winreg：%s" % exc)
        return False

    removed = 0
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            for name in names:
                try:
                    current, _ = winreg.QueryValueEx(key, name)
                except OSError:
                    say(Out.skip, "%-32s 本来就不存在" % name)
                    continue
                winreg.DeleteValue(key, name)
                removed += 1
                say(Out.ok, "删除 %-28s （原值 %s）" % (name, current))
    except OSError as exc:
        say(Out.fail, "操作注册表失败：%s" % exc)
        return False

    if removed:
        _broadcast_env_change()
        say(Out.info, "共删除 %d 个环境变量" % removed)
    else:
        say(Out.info, "没有需要删除的环境变量")
    return True


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="一键把 Strata 的模型下载重定向到 Hugging Face 镜像站（重打补丁用）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="典型场景：执行过 `strata update` 之后，跑一次本脚本恢复那 3 处补丁。")
    ap.add_argument("--mirror", default=DEFAULT_MIRROR, help="镜像站根地址（默认 %(default)s）")
    ap.add_argument("--root", action="append", default=[], metavar="DIR",
                    help="指定 Control 根目录（含 strata.py 与 strata_control/）；可重复。默认自动定位")
    ap.add_argument("--dry-run", action="store_true", help="只显示会改什么，不写盘")
    ap.add_argument("--check", action="store_true", help="只报告状态（补丁 + 环境变量），不做任何修改")
    ap.add_argument("--set-env", action="store_true", help="同时写入用户级环境变量（HF_ENDPOINT 与各 family 源）")
    ap.add_argument("--unset-env", action="store_true", help="删除本方案写入的用户级环境变量")
    ap.add_argument("--restore", action="store_true", help="从 .hfmirror-pristine 备份还原这 3 个文件")
    ap.add_argument("--all-versions", action="store_true", help="连 components/control 下的旧版本一起处理")
    ap.add_argument("--no-verify", action="store_true", help="跳过导入校验（只做文本补丁）")
    args = ap.parse_args(argv)

    mirror = args.mirror.rstrip("/")
    if not re.match(r"^https?://[^/\s]+$", mirror):
        print("镜像地址格式不对：%s（应形如 https://hf-mirror.com）" % args.mirror)
        return 2

    if args.set_env and args.unset_env:
        print("--set-env 与 --unset-env 互相矛盾，请只选一个。")
        return 2

    # ---- 只删环境变量（不碰代码）----
    # 放在 roots 定位之前：Strata 可能已卸载，但残留的变量仍需清掉。
    if args.unset_env and not args.restore:
        print("=" * 78)
        print("删除 Strata HF 镜像的用户级环境变量")
        print("=" * 78)
        if not unset_env():
            return 1
        print("\n环境变量已删除。代码补丁未改动；如需一并还原，运行：--restore --unset-env")
        print("提醒：重启 Strata 桌面应用，还原才会生效。")
        return 0

    roots = [Path(r) for r in args.root] if args.root else default_roots()
    if args.all_versions:
        extra = all_version_roots()
        for r in extra:
            if r not in roots:
                roots.append(r)

    if not roots:
        print("没找到 Strata 的 Control 目录。用 --root 指定，例如：")
        print('  --root "%LOCALAPPDATA%/Programs/Strata/control"')
        return 2

    bad_roots = [r for r in roots if not looks_like_control(r)]
    for r in bad_roots:
        print("这不是 Control 目录（缺 strata.py 或 strata_control/）：%s" % r)
        roots.remove(r)
    if not roots:
        return 2

    print("=" * 78)
    print("Strata HF 镜像补丁  ->  %s" % mirror)
    print("=" * 78)

    if strata_running():
        say(Out.warn, "检测到 Strata 正在运行：补丁会写入，但要重启应用才生效。")

    failed = False

    # ---- 还原模式 ----
    if args.restore:
        for root in roots:
            print("\n--- 还原 %s ---" % root)
            if not restore(root):
                failed = True

        # 第 2 层（环境变量）默认不动：--restore 只还原第 1 层（代码补丁）。
        # 加 --unset-env 才是彻底还原两层。这里把话说清楚，避免用户以为已经全部还原。
        if args.unset_env:
            print("\n--- 删除用户级环境变量 ---")
            if not unset_env():
                failed = True
        else:
            present = [n for n in OWNED_ENV_VARS if _user_env(n) is not None]
            print("\n--- 用户级环境变量 ---")
            if present:
                say(Out.warn, "第 2 层仍在：还有 %d 个镜像环境变量未删除（%s ...）"
                    % (len(present), ", ".join(present[:3])))
                say(Out.info, "代码补丁已还原，但这些变量仍会让 Strata 走镜像（env 层是主要机制）。")
                say(Out.info, "要彻底还原两层，请运行：--restore --unset-env")
            else:
                say(Out.ok, "没有镜像环境变量，第 2 层本来就是干净的。")

        print("\n还原完成。" if not failed else "\n还原过程中有警告，请查看上面输出。")
        print("提醒：重启 Strata 桌面应用，还原才会生效。")
        return 1 if failed else 0

    # ---- 补丁 ----
    for root in roots:
        print("\n--- Control: %s ---" % root)
        active = _active_version(root.parent) if root.parent.name == "control" else None
        if active:
            say(Out.info, "components 活跃版本：%s" % active)

        if args.check:
            for rel in TARGETS:
                path = root / rel.replace("/", os.sep)
                if not path.is_file():
                    say(Out.warn, "%s 不存在" % rel)
                    continue
                try:
                    text = read_text(path)
                except (OSError, UnicodeDecodeError):
                    say(Out.fail, "%s 读取失败" % rel)
                    failed = True
                    continue
                if PATCH_MARKERS[rel] in text:
                    say(Out.ok, "%s 已打补丁" % rel)
                else:
                    n = len(RE_ANY_RESOLVE.findall(text))
                    say(Out.warn, "%s 未打补丁（含 %d 处写死的 huggingface.co 下载 URL）" % (rel, n))
                    failed = True
        else:
            touched = False
            for rel in TARGETS:
                status = apply_patch(root, rel, args.dry_run)
                if status == "fail":
                    failed = True
                elif status in ("patched", "dry"):
                    touched = True
            if touched and not args.dry_run:
                clear_pycache(root)

        # ---- 校验 ----
        if not args.dry_run and not args.no_verify:
            print("  -- 语法检查 --")
            if not compile_check(root):
                failed = True
            else:
                print("  -- 导入 + URL 校验 --")
                if not verify(root, mirror):
                    failed = True
                    if args.check:
                        say(Out.info, "以上 FAIL 表示这些源仍指向官方站；去掉 --check 运行本脚本即可打补丁。")
                    else:
                        say(Out.warn, "校验未通过。可用 --restore 还原后人工检查该版本。")

    # ---- 环境变量 ----
    print("\n--- 用户级环境变量 ---")
    probe_root = roots[0]
    complete, want = report_env(mirror, probe_root)
    if args.set_env:
        print("  -- 写入 --")
        if not set_env(want):
            failed = True
        else:
            say(Out.ok, "已写入 %d 个环境变量" % len(want))
    elif not complete:
        say(Out.info, "加 --set-env 可以一次性写入/纠正上面这些变量。")

    print("\n" + "=" * 78)
    if failed:
        print("完成，但有失败或警告项，请查看上面输出。")
        return 1
    print("全部通过：3 个模块的写死主机已改走 HF_ENDPOINT，解析出的下载 URL 均在 %s" % mirror)
    print("提醒：重启 Strata 桌面应用，环境变量与新补丁才会被加载。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断。")
        sys.exit(130)
