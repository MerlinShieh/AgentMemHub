# -*- coding: utf-8 -*-
"""从 `agentmemhub.yaml` **原文**提取「键 → 值 + 注释」，供面板配置页只读展示。

为什么不用 `yaml.safe_load`
==========================
它把注释全丢了 —— 而本项目的 yaml 恰恰用注释承载了"这一项为什么这么配、
改了会怎样"，那才是配置页最该给人看的东西。只剩键和值的话，面板不过是把
文件内容换个地方重排，反而更难查。

为什么不用 ruamel.yaml
=====================
只为读注释引入一个新依赖不划算（它还会改变 round-trip 写盘行为，涉及数据
安全的依赖能不加就不加）。本项目 yaml 的结构足够简单，**行扫描**够用。

有意接受的局限（`tests/test_config_doc.py` 里写明）
==================================================
- 不解析锚点/别名（`&` / `*`）、多文档（`---`）、块标量（`|` / `>`）
- 注释归属：连续的 `#` 行归给其下方第一个键；行尾 `#` 归本行；
  两者都有时按"上方说明 + 行尾补充"拼接
- 空行会**清空**待归属注释 —— 否则上一节的说明会串到下一节第一个键上

实测本项目 `agentmemhub.yaml`（280 行）不含上述任何未支持结构，
`test_与_yaml_safe_load_叶子一致` 用真实文件做了交叉校验。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# 环境变量覆盖表：这些键在运行期的生效值可能**不是** yaml 里写的那个。
# 配置页必须标出来，否则用户改完 yaml 发现"没生效"会以为是 bug。
# 对应 `config.Config` 里各 property 的 `self._env.get(...)` 分支。
ENV_OVERRIDES: tuple[dict[str, str], ...] = (
    {"path": "web.port", "env": "AGENTMEMHUB_PORT"},
    {"path": "data_dir", "env": "AGENTMEM_HUB_DATA_DIR"},
    {"path": "db_path", "env": "AGENTMEMHUB_DB"},
)

_KEY_RE = re.compile(r"^(\s*)([^:#]+?)\s*:\s*(.*)$")


def _split_inline_comment(rest: str) -> tuple[str, str]:
    """把 `value   # 说明` 拆成 (value, 说明)。

    两种形态都算注释：
    - `value  # 说明` —— `#` 前有空白
    - `   # 仅注释` —— 值位是空的，只有注释。模板里常这样给"保留位"留说明，
      原先会被当成值 `# 仅注释`，于是配置页显示一个根本不存在的值，
      `diff_example` 还会拿它去和本地配置比对。

    `#` 紧跟非空白字符时视为值的一部分（URL 锚点 `http://x/#y` 不能拆）。
    """
    idx = -1
    # 只有**值本身以引号开头**才按引用标量扫描。YAML 普通标量里的撇号
    # （it's fine # 注释）不是引号段起点，否则尾注释会被错误留在值里。
    start = len(rest) - len(rest.lstrip())
    quoted = start < len(rest) and rest[start] in ("'", '"')
    if quoted:
        quote = rest[start]
        i = start + 1
        while i < len(rest):
            ch = rest[i]
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                # YAML 单引号内两个连续单引号表示字面单引号。
                if quote == "'" and i + 1 < len(rest) and rest[i + 1] == "'":
                    i += 2
                    continue
                i += 1
                break
            i += 1
        for j in range(i, len(rest)):
            if rest[j] == "#" and (j == 0 or rest[j - 1].isspace()):
                idx = j
                break
    else:
        for i, ch in enumerate(rest):
            if ch == "#" and (i == 0 or rest[i - 1].isspace()):
                idx = i
                break
    if idx < 0:
        return rest.rstrip(), ""
    head = rest[:idx]
    if not head.strip():
        return "", rest[idx + 1:].strip()
    return head.rstrip(), rest[idx + 1:].strip()


def parse_annotated(text: str) -> list[dict[str, Any]]:
    """把 yaml 原文解析成带注释的键清单（保序、含 section 行）。

    每条：`{path, key, depth, value_raw, comment, line, is_section}`。
    `path` 是点分路径（与 `Config._get("rag", {}).get("write")` 的读法一致），
    `value_raw` 保留 yaml 里**原样**写的文本 —— 面板直接显示它，
    比用 PyYAML 反序列化再 repr 更贴近用户实际看到的文件。
    """
    entries: list[dict[str, Any]] = []
    stack: list[tuple[int, str]] = []      # [(indent, key)]
    pending: list[str] = []                # 待归属的上方注释

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not line.strip():
            pending = []                   # 空行分节：不让注释跨节串味
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            txt = stripped.lstrip("#").strip()
            if txt:
                pending.append(txt)
            continue

        m = _KEY_RE.match(line)
        if not m:
            continue                       # 非键行（本项目 yaml 里没有，兜底跳过）
        indent = len(m.group(1))
        key = m.group(2).strip().strip("\"'")
        rest, inline = _split_inline_comment(m.group(3))

        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = ".".join([k for _, k in stack] + [key])

        comment = " ".join(pending).strip()
        if inline:
            comment = (comment + " " + inline).strip() if comment else inline
        pending = []

        # 只有"键后面真的什么都没有"才是 section 行。
        # `key:   # 说明` 是**值为空但带注释**的叶子 —— 若把它当 section，
        # 它就会从 `to_leaves()` 里消失，配置页与 example 比对都看不到这个键。
        is_section = (rest == "" and not inline)
        entries.append({
            "path": path,
            "key": key,
            "depth": len(stack),
            "value_raw": "" if is_section else rest,
            "comment": comment,
            "line": lineno,
            "is_section": is_section,
        })
        if is_section:
            stack.append((indent, key))
    return entries


def to_leaves(entries: list[dict[str, Any]]) -> dict[str, str]:
    """`{path: value_raw}`，只取叶子 —— 供测试与"改了哪些项"比对用。"""
    return {e["path"]: e["value_raw"] for e in entries if not e["is_section"]}


def set_value(text: str, path: str, raw_value: str) -> tuple[str, dict[str, Any]]:
    """把**某一行**的值换成 `raw_value`，其余一个字节都不动。

    为什么不用 `yaml.safe_dump`
    ==========================
    它会把这 280 行文件重排成 PyYAML 的风格：注释全丢、键顺序按字典序、
    缩进统一 —— 用户手写的分节说明与对齐全部消失。**注释是这份 yaml 的主要价值**
    （见模块 docstring），所以只能做「行内定点替换」。

    替换范围精确到 **值那一段**：`_split_inline_comment` 返回的 `value` 恒为
    `rest` 的 rstrip 前缀，于是 `m.start(3) + len(value)` 就是插入点，其右侧的
    行尾空白与 `# 注释` 原样留在原处 —— 不需要重建整行（重建会破坏对齐）。

    返回 `(new_text, meta)`；`meta` 里 `old_raw` 是替换前的原样文本。
    找不到键 → `KeyError`；键是 section（`web:` 这种）→ `ValueError`。

    换行风格：CRLF 文件改完仍是 CRLF —— 用**原文件**的分隔符重组。
    """
    entries = parse_annotated(text)
    hit = next((e for e in entries if e["path"] == path), None)
    if hit is None:
        raise KeyError(path)
    if hit["is_section"]:
        raise ValueError(f"{path} 是分节而不是键，只能改叶子键")

    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)              # 末尾空串会被 join 还原
    i = hit["line"] - 1
    line = lines[i]
    m = _KEY_RE.match(line)
    if not m:                           # parse_annotated 已保证能匹配，这里兜底
        raise ValueError(f"{path} 所在行无法解析：{line!r}")
    start = m.start(3)
    old_raw, _inline = _split_inline_comment(m.group(3))
    lines[i] = line[:start] + raw_value + line[start + len(old_raw):]
    return nl.join(lines), {
        "path": path,
        "line": hit["line"],
        "old_raw": old_raw,
        "new_raw": raw_value,
        "changed": old_raw != raw_value,
    }


def insert_subtree(text: str, path: str, key: str,
                   children: "list[tuple[str, str]]",
                   *, comment: str = "") -> tuple[str, dict[str, Any]]:
    """在分节 `path` 的末尾**追加**一段子树（`key:` + 若干 `k: v`），其余不动。

    这是 `set_value` 的补充：`set_value` 只能换「已有叶子键的值」，而
    注册一个新模型需要**整段新增**（`rag.models.<id>` 下有十个键），
    用 `set_value` 做不到，用 `yaml.safe_dump` 又会毁掉全部注释。

    插入位置：分节 `path` 之下的**最后一个子行之后**（跳过尾随空行）。
    缩进照抄该分节既有子行的缩进（路径 `rag` 下是 2 空格，`models` 的子项是 4）——
    不写死 2/4，因为用户可能用别的宽度。

    参数 `children` 是**已序列化好的 yaml 原文**列表 `[("dim", "512"), ...]`：
    本函数不猜类型、不加引号（引号策略属调用方，见 `config_write.model_entry`）。

    找不到 `path` → `KeyError`；`path` 不是分节 → `ValueError`。
    换行风格与 `set_value` 一致：按原文件的 CRLF/LF 重组。
    """
    entries = parse_annotated(text)
    parent = next((e for e in entries if e["path"] == path), None)
    if parent is None:
        raise KeyError(path)
    if not parent["is_section"]:
        raise ValueError(f"{path} 是键而不是分节，不能往里插入子项")
    if not key or ":" in key or key[0] in " -#":
        raise ValueError(f"子项名不合法：{key!r}")

    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    p_idx = parent["line"] - 1

    def indent_of(idx: int) -> int:
        raw = lines[idx]
        return len(raw) - len(raw.lstrip(" "))

    p_indent = indent_of(p_idx)
    child_indent = None
    for e in entries:
        if e["line"] > parent["line"] and e["depth"] == parent["depth"] + 1:
            child_indent = indent_of(e["line"] - 1)
            break
    if child_indent is None or child_indent <= p_indent:
        child_indent = p_indent + 2

    end = len(lines)
    for i in range(p_idx + 1, len(lines)):
        if not lines[i].strip():
            continue
        if indent_of(i) <= p_indent:
            end = i
            break
    while end > p_idx + 1 and not lines[end - 1].strip():
        end -= 1

    pad = " " * child_indent
    pad2 = " " * (child_indent + 2)
    block: list[str] = []
    if comment:
        block.append(f"{pad}# {comment.lstrip('# ')}")
    block.append(f"{pad}{key}:")
    for k, v in children:
        block.append(f"{pad2}{k}: {v}")
    lines[end:end] = block
    return nl.join(lines), {
        "path": f"{path}.{key}",
        "line": end + 1,
        "inserted": key,
    }


def default_config_path() -> Path:
    """面板「显示」与「写回」共用的那一个 yaml。

    **必须是同一个函数**。这里曾硬编码 `PROJECT_ROOT/agentmemhub.yaml`，而写回
    走 `Config._file_path`（会认 `AGENTMEMHUB_CONFIG` / `AGENTMEMHUB_CONFIG_DIR`）——
    于是设了环境变量时面板会**显示 A、写 B**：改完界面还是旧值，磁盘上却已变了
    一行。这类 bug 不报错、不崩溃，只让人怀疑自己。
    """
    from agentmemhub import config as hub_config
    from agentmemhub.config import PROJECT_ROOT

    p = getattr(hub_config.config(), "_file_path", None)
    return Path(p) if p else (PROJECT_ROOT / "agentmemhub.yaml")


def load_annotated(path: Path | str | None = None) -> dict[str, Any]:
    """读配置文件并返回面板要的全部信息；文件不存在时 `exists=False`（不抛）。

    `path=None` 时跟随**实际生效**的配置文件（见 `default_config_path`）。
    """
    from agentmemhub.config import PROJECT_ROOT

    p = Path(path) if path else default_config_path()
    if not p.exists():
        return {"file": str(p), "exists": False, "lines": 0,
                "entries": [], "env_overrides": list(ENV_OVERRIDES)}
    text = p.read_text(encoding="utf-8")
    entries = parse_annotated(text)
    return {
        "file": str(p),
        "exists": True,
        "lines": len(text.splitlines()),
        "entries": entries,
        "env_overrides": list(ENV_OVERRIDES),
    }


EXAMPLE_NAME = "agentmemhub.yaml.example"


def _norm_value(v: str) -> str:
    """比较用的值归一：去引号、`~`/`null` 视作空。**只用于判等，不用于展示**。

    否则 example 写 `port: "8080"`、本地写 `port: 8080` 会被误报成"值不同"，
    噪音会盖住真问题（面板展示始终用 `value_raw` 原文）。
    """
    s = (v or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
    if s.lower() in ("~", "null"):
        s = ""
    return s


def diff_example(
    local_path: Path | str | None = None,
    example_path: Path | str | None = None,
) -> dict[str, Any]:
    """对比 `agentmemhub.yaml.example` 与本地配置，找出「升级后没跟上的键」。

    解决的是**人做配置更新**时的真实痛点（不是程序写回）：项目加了新键 →
    example 跟着更新 → 而用户的本地 yaml 是手写维护的。整篇覆盖会把注释和
    自定义值一起丢掉，逐段手工对照又容易漏，漏了也不报错（那个键安静地取默认值）。
    这里**只报告，一个字都不改用户文件**。

    三类结果，语义各不相同：

    - `missing`：example 有、本地没有 —— 升级新增的键多半落在这里。
      **但不等于错**：example 里有些键本就是可选项，本地不配也正常，故只作提示。
    - `obsolete`：本地有、example 已没有 —— 可能是被改名/删除，
      也可能本地加过只对自己有用的键；报出来让人判断，不自动清理。
    - `changed`：两边都有但值不同 —— **多数是本机定制**（端口、路径、密钥、
      模型名），属正常差异，仅供参照，不要理解成"要同步成 example 的值"。

    `missing` / `obsolete` 的每项保留 `path` / `key` / `depth` / `value_raw` /
    `comment` / `line`，其中 `comment` 是 **example 里的原注释** ——
    决定"要不要跟、跟成什么值"时要的正是这段上下文。
    """
    from agentmemhub.config import PROJECT_ROOT

    # 与 load_annotated / write_key 读同一份：设了 AGENTMEMHUB_CONFIG 还拿
    # 生产根 yaml 去比会报出假的 missing/obsolete/changed。
    local_p = Path(local_path) if local_path else default_config_path()
    ex_p = Path(example_path) if example_path else (PROJECT_ROOT / EXAMPLE_NAME)

    if not ex_p.exists():
        return {"example_file": str(ex_p), "example_exists": False,
                "missing": [], "obsolete": [], "changed": [],
                "counts": {"missing": 0, "obsolete": 0, "changed": 0}}

    ex_entries = parse_annotated(ex_p.read_text(encoding="utf-8"))
    local_entries = (parse_annotated(local_p.read_text(encoding="utf-8"))
                     if local_p.exists() else [])

    ex_leaves = {e["path"]: e for e in ex_entries if not e["is_section"]}
    lo_leaves = {e["path"]: e for e in local_entries if not e["is_section"]}

    missing = [ex_leaves[p] for p in ex_leaves if p not in lo_leaves]
    obsolete = [lo_leaves[p] for p in lo_leaves if p not in ex_leaves]
    changed = []
    for path, ex in ex_leaves.items():
        lo = lo_leaves.get(path)
        if lo and _norm_value(lo["value_raw"]) != _norm_value(ex["value_raw"]):
            changed.append({"path": path, "local_raw": lo["value_raw"],
                            "example_raw": ex["value_raw"],
                            "comment": ex["comment"], "line": ex["line"]})

    return {
        "example_file": str(ex_p),
        "example_exists": True,
        "local_exists": local_p.exists(),
        "missing": missing,
        "obsolete": obsolete,
        "changed": changed,
        "counts": {"missing": len(missing), "obsolete": len(obsolete),
                   "changed": len(changed)},
    }
