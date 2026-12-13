# Strata 模型下载改走 hf-mirror.com 镜像 — 方案说明

> 目标机器：Windows（用户 `Yan`）· Strata Control 版本：`0.1.79`
> 完成时间：2026-12-13 · 当前状态：**已生效并通过全量校验**
> 配套工具：`strata_hfmirror_patch.py` + `strata_hfmirror_patch.bat`（双击入口）
>
> **当前状态已归一化**：两份副本的 3 个文件现在都是**脚本自身生成**的内容（非手工版本），
> 因此"跑一次脚本后与磁盘现状逐字节一致"，日后可用 md5 精确比对来确认补丁是否被动过。

---

## 1. 问题背景

Strata 桌面应用的模型下载全部指向 `huggingface.co`，而本机直连该站超时：

| 站点 | 实测结果 |
|---|---|
| `https://huggingface.co/` | 超时，curl 返回状态码 `000`（连不上） |
| `https://hf-mirror.com/` | 正常，且支持断点续传（`Range` 请求返回 `206`） |

因此需要把 Strata 的下载源整体切到镜像站。

**切换是安全的**，因为 Strata 的每个下载文件都 pin 到具体 commit 并做 SHA-256 校验 —— 镜像站服务的是字节相同的文件，校验不会失败。实测验证过：下载 `Qwen3.8-Flash-Next-DFlash2/config.json`，得到的 size 与 SHA-256 与代码内置 pin **完全一致**。

另一个有利条件：Strata 自己就把 `HF_ENDPOINT` 当一等公民支持 —— `transfer.py` 的 `_hf_host()` 显式把该环境变量指向的主机视为**受信 HF 源**（与 `huggingface.co` / `hf.co` 并列），`setup.py:hf_endpoint()`、`pictures.py`、`drafting.py`、host 侧 `image-models.mjs:45` 都会读它。源码注释还标了对应的 issue 号 **`#495`**，并写明 "a HF_ENDPOINT mirror chosen on purpose" —— 说明镜像是被官方认可的使用方式，这不是 hack，而是顺着既有设计的开关走。

补丁里加的 helper 也刻意沿用了官方同款写法与注释口径（`hy4_gguf.py` / `hy4_family.py` / `inkling_family.py` 中的注释均引用了 `setup.hf_endpoint`、`pictures.py` 与 `#495`），让改动读起来像原生代码而非外来补丁。

---

## 2. 关键前提：Strata 有两份 Control 副本

这是整套方案最容易踩空的地方。改错一份 = 白改。

| # | 路径 | 说明 |
|---|---|---|
| A | `%LOCALAPPDATA%\Programs\Strata\control` | 安装目录自带的副本 |
| B | `%LOCALAPPDATA%\Strata\components\control\0.1.79` | **应用实际运行的这一份** |

B 由 `%LOCALAPPDATA%\Strata\components\control\active.json` 指定（当前 = `0.1.79`）。同目录下还留着旧版本 `0.1.78`（未打补丁，可当"官方原始代码"参照）。

打补丁前 A 与 B 的这 3 个文件**字节完全相同**（md5 逐个比对过），所以两边都改、且改完再比对一次即可。脚本默认会自动定位并处理这两份，无需手工指定。

---

## 3. 方案总览：两层机制，缺一不可

```
┌──────────────────────────────────────────────────────────────┐
│  第 2 层  用户级环境变量（8 个，写入 HKCU\Environment）        │
│  Strata 启动时继承。                                          │
│  · HF_ENDPOINT              → 全局总开关，补丁层也靠它        │
│  · STRATA_{QWEN4,LING32,HY4}_SOURCE                          │
│      → 这三个 family 的【唯一】机制（源写死在 JSON 里）        │
│  · STRATA_INKLING_*_SOURCE（4 个）→ 双保险                    │
├──────────────────────────────────────────────────────────────┤
│  第 1 层  代码补丁（3 个 .py，两份副本共 6 个物理文件）        │
│  · Hy4 GGUF / Hy4 tokenizer fallback → 【唯一】机制            │
│  · Inkling 全套（pack/GGUF/GSQ/MTP/DFlash2）→ 【唯一】机制     │
│      （env 那 4 个是给它做窗口期兜底）                        │
└──────────────────────────────────────────────────────────────┘
```

两层各有一块"只有自己能管"的区域，所以**不能只做一层**。哪一层管什么，见下面的逐项拆解。

### 为什么两层都需要

各 family 的 `sources()` 返回的是一个**按尝试顺序排列的源列表**（不是"覆盖"），拼装顺序如下（源码 docstring 与实际实现均已核对）：

| Family | 顺序 | shipped JSON 是否有门禁 |
|---|---|---|
| Qwen4 | `cfg["qwen4_source"]` → `env STRATA_QWEN4_SOURCE` → shipped JSON | 仅当 `"released": true`（当前 = true） |
| Ling32 | `cfg["ling32_source"]` → `env STRATA_LING32_SOURCE` → shipped JSON | 仅当 `"released": true`（当前 = true） |
| Hy4 | `cfg["hy4_source"]` → `env STRATA_HY4_SOURCE` → shipped JSON | **无门禁**，总是读 |
| Inkling | `cfg["inkling_source"]` → `env STRATA_INKLING_SOURCE` → **代码内置 pinned 源** → shipped JSON 附加项 | JSON 三个数组**默认为空** |

关键点：**env 是"前置"而非"替换"**。设了 env 之后，官方的 `huggingface.co` 源仍然留在列表里，只是排到镜像**后面**成为兜底（本机连不上，但无害）。

由此得出两类 family 的不同处境：

- **Qwen4 / Ling32 / Hy4 —— env 是唯一机制，必需。**
  它们的内置源写在 `control/data/{qwen4,ling32,hy4}-sources.json` 里，**JSON 中硬编码了 `huggingface.co`**（每个文件各 1 处）。代码补丁没有去改 JSON，所以只有 env 能把镜像排到前面。实测：删掉 env，这三个 family 解析出的首个源立刻变回 `https://huggingface.co/...`。

- **Inkling —— 补丁直接生效，env 是双保险。**
  `data/inkling-sources.json` 的 `sources` / `gguf_sources` / `gsq_sources` 三个数组**都是空的**（JSON 里的 note 也写明 "Empty by default"），内置源来自**代码**（`pack_base()` / `hf_base()`），排在 JSON 附加项之前。代码补丁已让这些函数读 `HF_ENDPOINT`，所以 Inkling 不依赖 env。

- **Hy4 GGUF / Hy4 tokenizer fallback —— 必须打补丁。**
  纯代码里的写死常量（`hy4_gguf.BASE`、`hy4_family.TOKENIZER_HF_BASE`），没有对应的 env 开关。

> 一句话：**env 层管 JSON 里写死的三个 family，补丁层管代码里写死的部分**，两层互补，缺一处就有源会漏回官方站。

### 关于 config key（`cfg`）为什么没用上

表格里的 `cfg["*_source"]` 优先级虽然最高，但**绝大多数调用点根本不传 `cfg`**：`setup.py` 里的十来处 `qwen4_family.sources()` / `hy4_family.sources()` / `ling32_family.sources()` 以及 `download_files.py` 的两处都是空参调用，只有 `pictures.py:389` 传了 `cfg=cfg`。所以 config key 在实际下载路径上基本是惰性的 —— **env 才是可靠入口**。


### 一个重要的调查结论：补丁不会被拒载

`host/server/control-runtime.mjs` 的 `findControl()` **只检查文件是否存在，不校验 sha256**。`active.json` 里虽然记了 sha256，但运行时没有门禁。所以修改 `.py` 文件不会导致应用拒绝加载 Control。

---

## 4. 第 2 层：8 个用户级环境变量

写入位置：注册表 `HKCU\Environment`，类型均为 `REG_SZ`。
（脚本用 `winreg` 直写而非 `setx`，避开 `setx` 的 1024 字符截断问题；写完广播 `WM_SETTINGCHANGE`。）

| # | 变量名 | 完整值 |
|---|---|---|
| 1 | `HF_ENDPOINT` | `https://hf-mirror.com` |
| 2 | `STRATA_QWEN4_SOURCE` | `https://hf-mirror.com/strata-engine/Qwen4-35B-A3B-Strata/resolve/main` |
| 3 | `STRATA_LING32_SOURCE` | `parts+https://hf-mirror.com/strata-engine/Ling-3.2-Air-Strata/resolve/main` |
| 4 | `STRATA_HY4_SOURCE` | `https://hf-mirror.com/strata-engine/Hy4-Flash-Strata/resolve/main` |
| 5 | `STRATA_INKLING_SOURCE` | `https://hf-mirror.com/strata-engine/Inkling-2-Mini-Strata/resolve/5623ceb47d7a01db827460ce1c23e7818a75661b` |
| 6 | `STRATA_INKLING_GGUF_SOURCE` | `https://hf-mirror.com/unsloth/Inkling-2-Mini-GGUF/resolve/8078d149286eec7193795413b9e0643da6d11fa1` |
| 7 | `STRATA_INKLING_GSQ_SOURCE` | `https://hf-mirror.com/ISTA-DASLab/Inkling-2-Mini-GSQ-RCO-GGUF/resolve/357051619a8805c032e58a9976cea9bddb0832cd` |
| 8 | `STRATA_INKLING_DRAFTER_SOURCE` | `https://hf-mirror.com/thinkingmachines/Inkling-2-Mini/resolve/1fb4134b9a74f9681054f4ef82e4bf1f458a2337` |

### 逐项必要性

| 组 | 变量 | 删掉会怎样 | 定位 |
|---|---|---|---|
| ① | `HF_ENDPOINT` | 全局总开关失效，补丁层也读不到镜像主机 | **必需** |
| ② | `STRATA_QWEN4_SOURCE`<br>`STRATA_LING32_SOURCE`<br>`STRATA_HY4_SOURCE` | 立即回落 `huggingface.co`（JSON 硬编码） | **必需，唯一机制** |
| ③ | `STRATA_INKLING_SOURCE`<br>`_GGUF_SOURCE`<br>`_GSQ_SOURCE`<br>`_DRAFTER_SOURCE` | 仍走镜像（补丁已覆盖） | **双保险** |

第 ③ 组保留的价值：`strata update` 之后补丁失效、还没来得及重打的那段窗口期，env 层能兜住 Inkling 不回落官方站。

### `parts+` 前缀是什么

Ling-3.2-Air 的主模型文件 **86 GB**，按 `.part-aa` / `.part-ab` 分片托管。`parts+` 前缀告诉 family 的 `_normalise()` 把该源当作 `kind: http-parts` 处理（分片下载后拼接），而不是单个整文件。

镜像站的分片忠实度已验证：
```
Ling-3.2-Air-SQ-96.strata.part-aa = 45097156608
Ling-3.2-Air-SQ-96.strata.part-ab = 41748299776
                        合计      = 86845456384  ← 与代码内置 pin 完全吻合
```

---

## 5. 第 1 层：3 个文件的代码补丁

被改的文件（两份副本各一份，共 6 个物理文件）：

```
strata_control/hy4_gguf.py
strata_control/hy4_family.py
strata_control/inkling_family.py
```

三个文件**原本都已 `import os`**，所以补丁无需补导入。

### 5.1 `hy4_gguf.py` — 1 处

```python
# 改前
BASE = f"https://huggingface.co/{REPO}/resolve/{REVISION}"
LICENSE_URL = f"https://huggingface.co/{REPO}/blob/main/LICENSE"

# 改后（helper 插在 import 块之后；BASE 的主机改走 hf_host()，LICENSE_URL 原样保留）
HF_DEFAULT = "https://huggingface.co"

def hf_host() -> str:
    return (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_DEFAULT

BASE = f"{hf_host()}/{REPO}/resolve/{REVISION}"
LICENSE_URL = f"https://huggingface.co/{REPO}/blob/main/LICENSE"    # 未改动
```

**要点**：`LICENSE_URL` 是 `blob/main` 形式的**网页链接**（给人看的许可证页面），不参与下载，因此**故意保持官方站**。脚本的正则 `RE_FSTRING_RESOLVE` 只匹配含 `/resolve/` 的 URL，所以这类链接自动跳过、原样保留（连字面量都不动，比改写成 `{HF_DEFAULT}` 更贴近"最小改动"）。

### 5.2 `hy4_family.py` — tokenizer fallback

```python
# 改前
TOKENIZER_HF_BASE = "https://huggingface.co/tencent/Hy4-flash/resolve/main"

# 改后
HF_DEFAULT = "https://huggingface.co"
TOKENIZER_REPO = "tencent/Hy4-flash"

def tokenizer_hf_base(endpoint: str | None = None) -> str:
    base = (endpoint if endpoint is not None
            else (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/")) or HF_DEFAULT
    return f"{base}/{TOKENIZER_REPO}/resolve/main"

TOKENIZER_HF_BASE = tokenizer_hf_base()   # 保留该公开名字（详见下方要点 3）
```

同时改了 `tokenizer_sources()` 里的**去重比较**：

```python
# 改前 —— 比较用的常量和 append 用的常量必须一致
if not any((s.get("base") or "").rstrip("/") == TOKENIZER_HF_BASE for s in out):
    out.append({"kind": "http", "base": TOKENIZER_HF_BASE, "files": {}})

# 改后 —— 先求值一次，两处用同一个 base
base = tokenizer_hf_base()
if not any((s.get("base") or "").rstrip("/") == base for s in out):
    out.append({"kind": "http", "base": base, "files": {}})
```

**要点 1**：这里必须**两处一起改**。若只改 append 不改比较，去重逻辑会失效、产生重复源。脚本对此有专门校验项 `tokenizer_sources() has no duplicate base`。

**要点 2**：`tokenizer_hf_base()` 设计成**每次调用时读 env**（而非 import 时固定），这样即便 env 在模块导入之后才设置也能生效。

**要点 3（实现注记）**：改后 `TOKENIZER_HF_BASE` 这个模块级常量**在本仓库内已无引用**（全仓搜索仅定义处 1 次出现，也无 `getattr` 形式的动态访问），严格说是个死常量。仍然保留它，是因为：

- 它属于模块的公开表面，未来版本的代码或外部调用方可能引用它 —— 删掉会让补丁在未来版本上引发 `AttributeError`，这比留一个无用常量危险得多；
- 脚本的定位是**重打到未知的未来版本**，保守保留公开名字是正确的取舍。

需要注意它的语义陷阱：`TOKENIZER_HF_BASE` 在 **import 时**求值，会把当时的主机冻结下来；而 `tokenizer_sources()` 用的是**调用时**的 `tokenizer_hf_base()`。所以判断"当前走哪个源"要看后者，不要读前者。文件里已加注释说明这一点。

### 5.3 `inkling_family.py` — 4 处 + 1 个 helper

在 import 块之后插入 helper（必须在所有模块级常量之前，因为 `MTP_BASE`、`DFLASH2_URL` 在 import 时就会求值）：

```python
HF_DEFAULT = "https://huggingface.co"
HF_HOST = (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_DEFAULT

def hf_host() -> str:
    return HF_HOST
```

然后 4 处写死的 URL 全部改走 `hf_host()`：

| 位置 | 内容 |
|---|---|
| `hf_base()` | 所有 pack / GGUF / GSQ 源的**唯一收敛点** |
| `MTP_BASE` | `thinkingmachines/Inkling-2-Mini` 的 drafter |
| `DFLASH2_URL` | `incoai/Inkling-2-Mini-DFlash2/model.safetensors` |
| own-copy URL | `{DFLASH2_REPO}/resolve/{DFLASH2_OWN_COMMIT}/...` |

`hf_base()` 是关键：pack、GGUF、GSQ 三类源全部经过它，改一处即覆盖三处。

---

## 6. 脚本使用手册

### 6.1 命令一览

```bash
python strata_hfmirror_patch.py                 # 打补丁 + 校验（默认，幂等）
python strata_hfmirror_patch.py --check         # 只报告状态，不做任何修改
python strata_hfmirror_patch.py --dry-run       # 只显示会改什么，不写盘
python strata_hfmirror_patch.py --restore       # 还原代码补丁（第 1 层）
python strata_hfmirror_patch.py --unset-env     # 删除环境变量（第 2 层）
python strata_hfmirror_patch.py --restore --unset-env   # 彻底还原两层
python strata_hfmirror_patch.py --set-env       # 只重写环境变量
python strata_hfmirror_patch.py --all-versions  # 连 components 下旧版本一起处理
python strata_hfmirror_patch.py --no-verify     # 跳过导入校验（只做文本补丁）
python strata_hfmirror_patch.py --mirror https://其他镜像.example.com
python strata_hfmirror_patch.py --root "路径"    # 手动指定 Control 根目录（可重复）
```

Windows 下也可直接**双击 `strata_hfmirror_patch.bat`**（内含 `chcp 65001`，中文不乱码）。

### 6.2 退出码

| 码 | 含义 |
|---|---|
| `0` | 全部通过 |
| `1` | 有失败项 / 未打补丁（`--check` 下即为"需要重打"的信号） |
| `2` | 环境或路径问题（找不到 Control 目录、镜像地址格式错） |

`--check` 的退出码可靠，可直接当**健康检查**用在自动化里。

### 6.3 默认行为

不带参数运行时会依次：
1. 自动定位两份 Control 副本（读 `active.json` 决定 components 侧的活跃版本）
2. 检测 Strata 是否在运行（在运行则警告"需重启才生效"）
3. 逐个文件打补丁（首次修改前备份到 `<root>/.hfmirror-pristine/`）
4. 清理对应 `.pyc` 缓存
5. `py_compile` 语法检查
6. 用**该副本自带的 bundled Python** 导入模块、校验解析出的 URL 是否都在镜像站
7. 报告 8 个环境变量的现状

---

## 7. 设计上"耐升级"的三点

`strata update` 会写入新的版本目录并更新 `active.json`，官方未打补丁的副本会顶上。脚本为此做了三件事：

### ① 补丁基于正则锚点，不依赖行号

匹配的是 URL **形态**，例如：
```python
RE_FSTRING_RESOLVE = re.compile(r'f"https://huggingface\.co/([^"\n]*?/resolve/[^"\n]*)"')
```
只碰含 `/resolve/` 的下载链接 —— 所以 `LICENSE_URL`（`blob/main`）自动跳过。新版本代码只要 URL 写法不变就仍能命中。helper 的插入位置也是**动态定位**的（找 import 块末尾 / 第一条顶层语句），不是硬编码行号。

### ② 环境变量值从源码现读推导，不写死 commit

`derive_sources()` 在运行时从源码解析出 repo 与 commit 再拼 URL：

| 变量 | 推导来源 |
|---|---|
| `STRATA_QWEN4_SOURCE` | `qwen4_family.py` 的 `HF_REPO` 常量，回落 `data/qwen4-sources.json` |
| `STRATA_LING32_SOURCE` | `data/ling32-sources.json` 的 `base` + `kind`（自动决定要不要 `parts+`） |
| `STRATA_HY4_SOURCE` | `data/hy4-sources.json`，同上 |
| `STRATA_INKLING_SOURCE` | `inkling_family.py` 的 `STRATA_REPO` + `STRATA_PACK_COMMIT` |
| `STRATA_INKLING_GGUF_SOURCE` | `UNSLOTH_REPO` + `UNSLOTH_COMMIT` |
| `STRATA_INKLING_GSQ_SOURCE` | `GSQ_REPO` + `GSQ_COMMIT` |
| `STRATA_INKLING_DRAFTER_SOURCE` | `MTP_BASE` 那行解析出的 repo + `MTP_COMMIT` |

日后官方换了 pinned commit，脚本自动跟上，不需要改脚本。已验证：脚本自动推导出的 8 个值与手工设置的**逐项完全一致**（含 `parts+` 前缀和 drafter 仓库）。

### ③ 幂等 + 自动备份

- 靠标记识别已打补丁状态（`def hf_host(` / `def tokenizer_hf_base(`），重复运行只报 `SKIP`，不会叠加插入
- 首次修改前把原始内容存到 `<root>/.hfmirror-pristine/`，`--restore` 据此还原

---

## 8. 验证结果

### 8.1 `--check` 全量输出（当前状态，exit=0）

```
[....] components 活跃版本：0.1.79
[OK]   strata_control/hy4_gguf.py 已打补丁
[OK]   strata_control/hy4_family.py 已打补丁
[OK]   strata_control/inkling_family.py 已打补丁
-- 语法检查 --
[OK]   py_compile 通过（3 个文件）
-- 导入 + URL 校验 --
[OK]   hy4_gguf.BASE            = https://hf-mirror.com/AngelSlim/Hy4-flash-GGUF/resolve/c50d4dd3...
[OK]   hy4 tokenizer fallback   = https://hf-mirror.com/tencent/Hy4-flash/resolve/main
[OK]   inkling pack_base        = https://hf-mirror.com/strata-engine/Inkling-2-Mini-Strata/resolve/5623ceb4...
[OK]   inkling GGUF base        = https://hf-mirror.com/unsloth/Inkling-2-Mini-GGUF/resolve/8078d149...
[OK]   inkling GSQ base         = https://hf-mirror.com/ISTA-DASLab/Inkling-2-Mini-GSQ-RCO-GGUF/resolve/35705161...
[OK]   inkling MTP_BASE         = https://hf-mirror.com/thinkingmachines/Inkling-2-Mini/resolve/1fb4134b...
[OK]   inkling DFLASH2_URL      = https://hf-mirror.com/incoai/Inkling-2-Mini-DFlash2/resolve/4f9088ea.../model.safetensors
[OK]   hy4_gguf.LICENSE_URL stays canonical = https://huggingface.co/AngelSlim/Hy4-flash-GGUF/blob/main/LICENSE
[OK]   tokenizer_sources() has no duplicate base
-- 用户级环境变量 --  8/8 [OK]
==============================================================================
全部通过：3 个模块的写死主机已改走 HF_ENDPOINT，解析出的下载 URL 均在 https://hf-mirror.com
```

### 8.2 镜像站可达性与忠实度

所有相关仓库、pinned commit、真实文件在镜像站均返回 `200`，且 `x-linked-size` 与代码内置 pin 吻合：

| 仓库 | 用途 |
|---|---|
| `strata-engine/Qwen4-35B-A3B-Strata` | Qwen4 主模型 |
| `strata-engine/Ling-3.2-Air-Strata` | Ling 主模型（分片） |
| `strata-engine/Hy4-Flash-Strata` | Hy4 主模型 + tokenizer |
| `strata-engine/Inkling-2-Mini-Strata` | Inkling pack |
| `unsloth/Inkling-2-Mini-GGUF` | Inkling GGUF |
| `ISTA-DASLab/Inkling-2-Mini-GSQ-RCO-GGUF` | Inkling GSQ |
| `thinkingmachines/Inkling-2-Mini` | Inkling drafter（mtp） |
| `incoai/Inkling-2-Mini-DFlash2` | Inkling DFlash2 |
| `AngelSlim/Hy4-flash-GGUF` | Hy4 GGUF |
| `tencent/Hy4-flash` | Hy4 tokenizer fallback |

### 8.3 真实下载 + SHA-256 校验

下载 `config.json` 后比对代码内置 pin：size 一致、SHA-256 一致 → **镜像服务的是字节相同的文件**。

### 8.4 跨版本鲁棒性（沙箱实测）

在**官方未打补丁的 `0.1.78`**（代码与 0.1.79 有差异）上建沙箱实测完整周期：

| 步骤 | 结果 |
|---|---|
| `--dry-run` | 全部锚点命中，inkling 4 处 URL 与手工改的一致 |
| 真实打补丁 | 成功，校验 9 项全 PASS |
| 重跑一次 | 正确 `SKIP`（幂等） |
| 生成 diff 对比手工补丁 | **语义完全等价**，`LICENSE_URL` 被自动跳过 |
| `--restore` | 与官方 0.1.78 **字节一致**（md5 逐个比对） |
| `--dry-run` 对真实目录 | 未写盘（`hf_host` 计数仍为 0、未生成 pristine 目录） |

---

## 9. 还原

### 9.1 三种方式

```bash
python strata_hfmirror_patch.py --restore              # 只还原代码补丁（第 1 层）
python strata_hfmirror_patch.py --unset-env            # 只删环境变量（第 2 层）
python strata_hfmirror_patch.py --restore --unset-env  # 彻底还原两层
```

> **只跑 `--restore` 不算还原干净。** 那 8 个环境变量还在的话，Qwen4 / Ling32 / Hy4 会**继续走镜像**（env 是它们的唯一机制），Inkling 也仍然走镜像（env 排在内置源之前）。等于绝大部分下载行为没变。单独跑 `--restore` 时脚本会**明确警告**第 2 层仍存在并给出正确命令。

`--unset-env` 单独使用时，执行位置在路径定位**之前** —— 所以即便 Strata 已卸载、只剩残留变量，也能清掉。

删除名单固定写死在 `OWNED_ENV_VARS`（8 个），即使日后源码结构变了、`derive_sources()` 推不出值，也照样能删完。`--set-env` 与 `--unset-env` 互斥，同时给出会报错。

### 9.2 备份位置

| 位置 | 内容 |
|---|---|
| `<每个 Control 根>/.hfmirror-pristine/strata_control/` | 脚本还原用的原始文件（**两份真实副本都已种入**，`--restore` 对它们可用） |
| `strata-hfmirror-backup/` | 工作区里的手工备份，6 个文件：`*.py.orig`（安装目录副本）+ `*.py.components.orig`（components 副本） |

已验证：种入真实副本的 pristine 与当初的手工备份**全部 MATCH**，且内容为未打补丁的原始状态（`hf_host` 计数 = 0）。

### 9.3 还原的实测结果

沙箱内（不碰真实配置）：

- `--restore` 后 3 个文件与官方文件**字节一致**
- `--unset-env` 后代码补丁**完好未被误改**、8 个变量确认清空、重复删除正确报 `SKIP`（幂等）
- `--restore --unset-env` 组合路径正确

**真实两份副本上**（后续补齐的验证 —— 早期只在沙箱测过，这是缺口）：

- `--restore` 一次处理两个 root，6 个文件全部 `IDENTICAL` 还原到各自的 `.hfmirror-pristine` 备份
- 脚本正确输出警告：第 2 层（8 个环境变量）仍在，并给出 `--restore --unset-env` 提示
- 随后不带参数重跑，6 个文件重新打补丁、9 项导入校验全 PASS、exit=0 —— 完整还原↔重打往返在真实环境验证通过

> 测试环境变量有破坏用户配置的风险，因此测试流程是：**先把 8 个值 json dump 备份 → 测 unset → 用 `--set-env` 恢复 → 逐项比对**。最终比对结果 8/8 MATCH，配置未被测试改动。

### 9.4 关于"脚本输出 == 磁盘现状"这个不变量

真实副本最初的补丁是**手工**打的（脚本还不存在），与脚本自动生成的版本存在**纯排版差异**（helper 插入位置、空行、`LICENSE_URL` 写成 `f"{HF_DEFAULT}/..."` 还是保留原字面量 —— 求值结果完全相同），功能等价但字节不同。

已归一化：先 `--restore` 还原到 pristine，再用脚本重打。现在两份副本的 3 个文件**都是脚本自身生成的内容**，md5 为 `hy4_gguf.py` 8554 / `hy4_family.py` 10466 / `inkling_family.py` 31725 字节。

这样带来的好处是：日后想确认补丁有没有被动过，可以直接对比 md5，或在临时目录用 `--root` 重打一份做逐字节 diff，而不必先理解手工版与脚本版的排版差异。


---

## 10. 日常运维

### 场景 A：`strata update` 之后

```bash
python strata_hfmirror_patch.py --check    # exit=1 说明补丁被覆盖了
python strata_hfmirror_patch.py            # 重打 + 自动校验
```
然后**重启 Strata 桌面应用**。

`--all-versions` 可连 `components/control` 下的旧版本一起打（一般不需要，应用只跑 `active.json` 指定的那个）。

### 场景 B：环境变量丢了或被改坏

```bash
python strata_hfmirror_patch.py --set-env
```
脚本会从源码重新推导 8 个值并写入。

### 场景 C：换镜像站

```bash
python strata_hfmirror_patch.py --mirror https://其他镜像.example.com --set-env
```
注意：补丁层读的是 `HF_ENDPOINT`，所以换站必须**同时**更新 env（`--set-env`），否则代码层仍指向旧镜像。

### 场景 D：想确认现在到底走哪

```bash
python strata_hfmirror_patch.py --check
```
它会实际导入模块并打印每个源解析出的**首个下载 URL**。

---

## 11. 注意事项与已知限制

1. **改完必须重启 Strata 桌面应用**。环境变量在进程启动时继承，已运行的进程读不到新值。脚本检测到 Strata 在运行时会主动警告。

2. **`strata update` 会覆盖补丁层**（env 层不受影响）。这是本方案唯一的常态维护点，用 `--check` 巡检即可。

3. **清理沙箱时的坑（重要）**：测试沙箱里的 `python` / `third_party` 若用 junction 链到真实目录，直接 `rm -rf` 会**跟随链接删掉真实文件**（本次涉及 3350 个文件）。正确做法是先摘链接本身：
   ```powershell
   [System.IO.Directory]::Delete($path, $false)   # $false = 不递归，只删链接
   ```
   摘除前先用 `Get-Item -Force` 确认 `LinkType -eq 'Junction'`，删完再核对真实目录文件数与基线一致。

4. **`--unset-env` / `--set-env` 目前只支持 Windows**（走 `winreg`）。其他系统需自行写 shell profile。

5. **许可/文档类链接故意保持官方站**：`hy4_gguf.LICENSE_URL` 是给人读的网页，不下载，脚本不会改它。

### 调查中澄清的两点（未纳入补丁，因为不在下载路径上）

- **`host/server/catalog.mjs` 的 `downloadUrl()`** 确实硬编码 `huggingface.co`，但**只供 UI 展示**。真实模式（`REAL` 为真）下 `models.mjs:install()` 会直接抛 `409`，消息为常量 `LIST_DOWNLOAD_REFUSED`：
  > "The app downloads models from the Models screen of the native engine, not from this list."

  即这份 starter 列表**从不参与真实下载**（源码注释亦写明："it is never downloaded: the route refuses before any request is made"），真实下载全走 Control Python 路径 —— 也就是本方案覆盖的那条路。host 侧的 `image-models.mjs` 本身已尊重 `HF_ENDPOINT`。
- **`active.json` 里的 sha256 无运行时门禁**：`findControl()` 只检查文件存在性，所以补丁不会被拒载。

---

## 12. 文件清单

| 路径 | 说明 |
|---|---|
| `strata_hfmirror_patch.py` | 一键补丁 / 校验 / 还原脚本（约 900 行，纯标准库，无第三方依赖） |
| `strata_hfmirror_patch.bat` | Windows 双击入口，含 `chcp 65001` 防中文乱码 |
| `strata-hfmirror-backup/` | 6 个手工备份文件（两份副本各 3 个），是 `.hfmirror-pristine` 的来源 |
| `Strata_HF镜像下载方案说明.md` | 本文档 |
| `.workbuddy/memory/2026-12-13.md` | 工作区日志（含本次操作记录） |

被修改的 Strata 文件（每份副本各 3 个，共 6 个物理文件）：
```
%LOCALAPPDATA%\Programs\Strata\control\strata_control\{hy4_gguf,hy4_family,inkling_family}.py
%LOCALAPPDATA%\Strata\components\control\0.1.79\strata_control\{同上}.py
```

---

## 附：速查卡

```bash
# 平时只需要记住这三条
python strata_hfmirror_patch.py --check              # 巡检（升级后跑一次）
python strata_hfmirror_patch.py                      # 重打补丁
python strata_hfmirror_patch.py --restore --unset-env # 彻底还原
```
