# -*- coding: utf-8 -*-
"""配置**写回**：把面板改的一个键写进 `agentmemhub.yaml`，其余字节不动。

为什么写回而不是拆成多份配置
============================
拆文件能让"程序写"变得无痛（用户手写的部分留在另一个文件里），但代价是
配置继承从"一个文件自上而下"变成"多份按优先级合并" —— 而本项目已经有四种
继承形态（内置默认 / 集中式细分覆盖 / 就地覆盖 / 三层），再叠一层文件级合并，
排查"这个键到底哪来的"会彻底失控。所以保住 YAML 单一真相源，只做行内定点替换
（`config_doc.set_value`），注释与分节说明全部留在原地。

三层保护（缺一不可）
====================
1. **键白名单**：`config._CONFIG_META` 未登记 = 只读。防拼错（`llm.modle`）、
   防写坏（`db_path` / `api_key`）。
2. **值校验 + 规范化**：类型、范围、enum；值里的 `\\r\\n` 一律拒绝 ——
   否则一个换行就能往 yaml 里插任意键，这是**注入**而不是笔误。
3. **落盘前自检**：`yaml.safe_load` 能解析 + 改后的键读回来等于新值；
   任一不过就不写（原文件一个字节没动）。写入走临时文件 + `os.replace`，
   中途失败不留半截文件；改动前留 `.bak`。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any


class ConfigWriteError(ValueError):
    """写回被拒绝（只读键 / 值不合法 / 自检失败）。消息直接给用户看。"""


_BOOL_TRUE = {"1", "true", "yes", "on", "y", "t", "是", "开"}
_BOOL_FALSE = {"0", "false", "no", "off", "n", "f", "否", "关", ""}

_STR_MAX = 4096

# 词边界：`maxTokens` / `max_tokens` 是计数参数，不是密钥（服务端脱敏同口径）。
_SECRET_PATH_RE = re.compile(
    r"(?<![a-z])(api_key|token|secret|password|passwd|access_key)(?![a-z])", re.I)


def _shown_value(path: str, raw: Any) -> Any:
    """审计里展示的值：密钥类键打码，其余原样。

    与面板的 `cfgMask`（`web/static/index.html`）同口径。只读键本来写不进，
    但**被拒**的那次尝试往往带着真实密钥（有人把 key 粘进 `llm.api_key` 再点
    保存），审计要留下"有人试过"，不能留下密钥本身。
    """
    if _SECRET_PATH_RE.search(str(path or "")):
        return "***"
    return raw


def _audit(entry: dict, *, dest: str = "web") -> None:
    """写一条配置事实；日志坏掉不许影响写回（审计是旁路）。"""
    try:
        from agentmemhub import logs

        logs.audit_config(entry, dest=dest, depth=4)   # 4 = 跳过本中间层
    except Exception:  # noqa: BLE001
        pass


def validate_raw(meta: dict[str, Any], raw: Any) -> str:
    """把用户输入规范成**可直接写进 yaml 的标量文本**；不合法抛 `ConfigWriteError`。

    统一在这里做规范化还有个理由：面板是文本框，`8086` 与 `"8086"` 都会送进来，
    而 `port: "8086"` 在 yaml 里是**字符串** —— 读点 `int(...)` 恰好能转，
    但 `enabled: "false"` 是真值（非空字符串）就麻烦了。所以不让用户赌格式。
    """
    path = meta.get("path", "?")
    if meta.get("readonly"):
        raise ConfigWriteError(f"{path} 是只读键：{meta.get('desc') or '不通过面板修改'}")

    if isinstance(raw, (dict, list)):
        raise ConfigWriteError(f"{path} 只接受标量值，不接受 {type(raw).__name__}")
    s = "" if raw is None else str(raw)
    if "\n" in s or "\r" in s:
        raise ConfigWriteError(f"{path} 的值不能包含换行（那样等于往配置里插新键）")
    s = s.strip()

    typ = str(meta.get("type") or "str")

    if typ == "bool":
        low = s.lower()
        if low in _BOOL_TRUE:
            return "true"
        if low in _BOOL_FALSE:
            return "false"
        raise ConfigWriteError(f"{path} 只接受 true / false，收到 {raw!r}")

    if typ in ("int", "float"):
        try:
            num = int(s) if typ == "int" else float(s)
        except (TypeError, ValueError):
            raise ConfigWriteError(f"{path} 只接受{'整数' if typ == 'int' else '数字'}，收到 {raw!r}")
        lo, hi = meta.get("min"), meta.get("max")
        if lo is not None and num < lo:
            raise ConfigWriteError(f"{path} 不能小于 {lo}（收到 {num}）")
        if hi is not None and num > hi:
            raise ConfigWriteError(f"{path} 不能大于 {hi}（收到 {num}）")
        return str(num)

    # str：一律加双引号（JSON 编码，与 YAML 双引号标量兼容），
    # 这样 `#`、`:`、`{`、`- ` 开头都不会被 yaml 当成注释/结构。
    if len(s) > _STR_MAX:
        raise ConfigWriteError(f"{path} 的值过长（>{_STR_MAX} 字符）")
    allowed = meta.get("enum")
    if allowed and s not in allowed:
        raise ConfigWriteError(f"{path} 只接受 {sorted(allowed)} 之一，收到 {s!r}")
    return json.dumps(s, ensure_ascii=False)


def resolve_target(config_path: Path | str | None = None) -> Path:
    """要写的那个 yaml：显式传入 > 实际生效的配置（`config_doc.default_config_path`）。

    **必须与 `config_doc.load_annotated()` 的默认值同源** —— 否则面板显示的文件
    与写回的文件会是两个（见 `default_config_path` 的说明）。
    """
    if config_path:
        return Path(config_path)
    from agentmemhub import config_doc

    return config_doc.default_config_path()


def write_key(path: str, raw_value: Any,
              *, config_path: Path | str | None = None,
              source: str = "web") -> dict[str, Any]:
    """把 `path`（点分）写成 `raw_value`，返回写回结果。

    返回 `{ok, changed, path, old_raw, new_raw, restart_required, config_env, file}`。
    `changed=False` 表示新值与原值相同（**不**动文件）。

    `source` 只决定**审计去向**：`web` 进 `logs/web.log`（面板 PUT），
    `cli` 进 `logs/cli.log`（脚本）。审计覆盖成功 / 值未变 / 被拒 / 写盘失败
    四种结局 —— 配置写回能改端口与数据目录，又没有鉴权，只留一份会被覆盖的
    `.bak` 等于事后无从追查。
    """
    from agentmemhub import config as hub_config
    from agentmemhub import config_doc

    meta = hub_config.config_meta(path)
    try:
        new_raw = validate_raw(meta, raw_value)
    except ConfigWriteError as e:
        _audit({"level": "warn", "event": "config_change_rejected", "path": path,
                "raw": _shown_value(path, raw_value), "error": str(e)},
               dest=source)
        raise

    target = resolve_target(config_path)
    if not target.exists():
        _audit({"level": "warn", "event": "config_change_rejected", "path": path,
                "raw": _shown_value(path, raw_value),
                "error": "配置文件不存在：%s" % target}, dest=source)
        raise ConfigWriteError(f"配置文件不存在：{target}")

    # 必须按字节读：`Path.read_text()` 走 universal newlines，会把用户的 CRLF
    # **静默**转成 LF，然后 `set_value` 按 LF 重组写回 —— 文件语义没变，
    # 但 git diff 会整篇变红。配置文件是用户手写的，换行风格属于"用户的字节"。
    text = target.read_bytes().decode("utf-8")
    new_text, info = config_doc.set_value(text, path, new_raw)
    if not info["changed"]:
        _audit({"event": "config_change_noop", "path": path,
                "old_raw": info["old_raw"], "new_raw": new_raw,
                "file": str(target),
                "config_env": os.environ.get("AGENTMEMHUB_CONFIG", "")},
               dest=source)
        return {"ok": True, "changed": False, "path": path,
                "old_raw": info["old_raw"], "new_raw": new_raw,
                "restart_required": bool(meta.get("restart_required", True)),
                "config_env": _env_overrides_for(path), "file": str(target)}

    try:
        _self_check(text, new_text, path, new_raw)
        bak = _backup(target, text)
        _atomic_write(target, new_text)
    except Exception as e:                      # noqa: BLE001
        # 自检不过 / 备份或原子写失败：文件一个字节没动，但"有人试过"必须留痕。
        _audit({"level": "error", "event": "config_change_failed", "path": path,
                "old_raw": info["old_raw"], "new_raw": new_raw,
                "file": str(target),
                "raw": _shown_value(path, raw_value), "error": str(e)},
               dest=source)
        raise

    hub_config.reset()
    _audit({"event": "config_change", "path": path,
            "old_raw": info["old_raw"], "new_raw": new_raw,
            "file": str(target), "backup": str(bak),
            "restart_required": bool(meta.get("restart_required", True)),
            "config_env": os.environ.get("AGENTMEMHUB_CONFIG", "")},
           dest=source)
    return {"ok": True, "changed": True, "path": path,
            "old_raw": info["old_raw"], "new_raw": new_raw,
            "restart_required": bool(meta.get("restart_required", True)),
            "config_env": _env_overrides_for(path),
            "file": str(target), "backup": str(bak)}


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62})$")


def _yaml_scalar(v: Any) -> str:
    """把一个值序列化成**能直接写进 yaml 的一段文本**。

    只做最小必要的引号：空串必须引号（裸写是 `null` 之外的空值，读回来是 `None`
    或 `''` 看解析器，别赌）；含 `#`/`:` 或首字符是特殊符号时也加引号，
    其余裸写 —— 与文件里既有的写法（`source: Xenova/bge-base (HF, ONNX)`）保持一致。
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = "" if v is None else str(v)
    if s == "":
        return '""'
    if re.fullmatch(r"[A-Za-z0-9_./()+ ,=-]+", s) and s[0] not in " -?:#&*!|>'\"%@`":
        return s
    return "'" + s.replace("'", "''") + "'"


def model_entry(*, path: str, dim: int, repo: str, pooling: str = "cls",
                normalize: bool = True, quantized: bool = True,
                max_tokens: int = 512, language: str = "zh",
                query_prefix: str = "", family: str = "",
                verified: str = "") -> "list[tuple[str, str]]":
    """按 `agentmemhub.yaml` 里既有模型的**字段顺序**生成一组 `(键, yaml原文)`。

    字段顺序刻意与 `rag.models.<既有id>` 对齐（path/dim/pooling/normalize/
    quantized/maxTokens/language/queryPrefix/family/source），这样新增的模型段
    与既有段长得一样，人扫一眼就能对照。
    """
    rows: list[tuple[str, str]] = [
        ("path", _yaml_scalar(path)),
        ("dim", _yaml_scalar(int(dim))),
        ("pooling", _yaml_scalar(pooling)),
        ("normalize", _yaml_scalar(bool(normalize))),
        ("quantized", _yaml_scalar(bool(quantized))),
        ("maxTokens", _yaml_scalar(int(max_tokens))),
        ("language", _yaml_scalar(language)),
        ("queryPrefix", _yaml_scalar(query_prefix)),
    ]
    fam = family or (repo.split("/")[-1].split("-")[0].lower() if repo else "")
    if fam:
        rows.append(("family", _yaml_scalar(fam)))
    rows.append(("source", _yaml_scalar(f"{repo} (HF, quantized ONNX)"
                                       if repo else "")))
    if verified:
        rows.append(("verified", _yaml_scalar(verified)))
    return rows


def add_model(model_id: str, rows: "list[tuple[str, str]]", *,
              config_path: Path | str | None = None,
              comment: str = "", source: str = "cli") -> dict[str, Any]:
    """把一段模型注册表**追加**进 `rag.models`，返回 `{ok, added, path, file, backup}`。

    这是 [fetch_model.py](../scripts/fetch_model.py) 的落点：它原先写 `models.json`
    （第二份配置、第二个读取点），现在把模型直接注册进用户那份 yaml 的
    `rag.models` 段 —— 只有一个注册表，`rag/config.py` 也就不必再留一条
    「旧格式回退」的死路。

    **已存在则拒写**（不覆盖、不静默产生重复键）：yaml 里同名的重复映射键由
    解析器"后者胜"，写进去等于悄悄改了一个可能配得比这更好的段。

    与 `write_key` 共用审计通道：成功与被拒都落一条事实（`source` 决定去向，
    默认 `cli` —— 这个入口目前只有 `scripts/fetch_model.py` 在用）。
    """
    from agentmemhub import config as hub_config
    from agentmemhub import config_doc

    try:
        if not _MODEL_ID_RE.fullmatch(model_id or ""):
            raise ConfigWriteError(
                f"模型 id 不合法：{model_id!r}（只允许字母数字与 . _ -，长度 ≤ 63）")
        if not rows:
            raise ConfigWriteError("模型注册项为空，拒绝写入")
    except ConfigWriteError as e:
        _audit({"level": "warn", "event": "config_model_rejected",
                "path": f"rag.models.{model_id}", "error": str(e)}, dest=source)
        raise

    target = resolve_target(config_path)
    if not target.exists():
        _audit({"level": "warn", "event": "config_model_rejected",
                "path": f"rag.models.{model_id}",
                "error": "配置文件不存在：%s" % target}, dest=source)
        raise ConfigWriteError(f"配置文件不存在：{target}")

    text = target.read_bytes().decode("utf-8")
    existing = {e["path"] for e in config_doc.parse_annotated(text)}
    if f"rag.models.{model_id}" in existing:
        _audit({"level": "warn", "event": "config_model_rejected",
                "path": f"rag.models.{model_id}", "file": str(target),
                "error": "已存在，拒绝覆盖"}, dest=source)
        raise ConfigWriteError(
            f"rag.models.{model_id} 已存在，拒绝覆盖（要改维度请直接编辑该段）")

    try:
        new_text, info = config_doc.insert_subtree(
            text, "rag.models", model_id, rows, comment=comment)
        _self_check_insert(old_text=text, new_text=new_text, model_id=model_id,
                           rows=rows)
        bak = _backup(target, text)
        _atomic_write(target, new_text)
    except Exception as e:                      # noqa: BLE001
        _audit({"level": "error", "event": "config_change_failed",
                "path": f"rag.models.{model_id}", "file": str(target),
                "error": str(e)}, dest=source)
        raise

    hub_config.reset()
    _audit({"event": "config_model_added", "path": f"rag.models.{model_id}",
            "file": str(target), "backup": str(bak),
            "config_env": os.environ.get("AGENTMEMHUB_CONFIG", "")},
           dest=source)
    return {"ok": True, "added": model_id, "path": f"rag.models.{model_id}",
            "line": info["line"], "file": str(target), "backup": str(bak)}


def _self_check_insert(*, old_text: str, new_text: str, model_id: str,
                       rows: "list[tuple[str, str]]") -> None:
    """落盘前自检：整篇仍可解析 + 新模型**真的出现在 rag.models 下** + 行数只增不减。

    为什么必须查"读回来"：`insert_subtree` 按缩进找插入点。若缩进算错，新段可能
    插到了隔壁分节（或顶层），yaml 依然合法、`rag.models` 里却没有它 ——
    那会表现为"下载成功、注册了、但模型列表里没有"。
    """
    try:
        import yaml
        cfg = yaml.safe_load(new_text) or {}
    except Exception as e:                      # noqa: BLE001
        raise ConfigWriteError(f"写回后 yaml 无法解析，已放弃写入：{e}")

    got = ((cfg.get("rag") or {}).get("models") or {}).get(model_id)
    if not isinstance(got, dict):
        raise ConfigWriteError(
            f"写回自检失败：rag.models.{model_id} 读不到，已放弃写入")
    want = dict(rows)
    if str(got.get("path", "")) != want.get("path", "").strip("'\""):
        raise ConfigWriteError(
            f"写回自检失败：rag.models.{model_id}.path 读回 {got.get('path')!r} "
            f"≠ 期望 {want.get('path')!r}")
    grown = len(new_text.splitlines()) - len(old_text.splitlines())
    if grown < len(rows):
        raise ConfigWriteError(
            f"写回自检失败：只增加了 {grown} 行，少于 {len(rows)} 个字段")


def _self_check(old_text: str, new_text: str, path: str, new_raw: str) -> None:
    """落盘前两道自检：整篇仍可解析 + 那个键读回来就是新值。

    为什么必须查"读回来"：`set_value` 是文本替换，如果替换点算错（比如值里有
    `#` 被当成注释边界），文件可能在语法上完全合法，只是那个键**没变**或者
    **变成了别的值**。语法检查查不出这种情况。
    """
    from agentmemhub import config_doc

    try:
        import yaml
        yaml.safe_load(new_text)
    except Exception as e:                      # noqa: BLE001
        raise ConfigWriteError(f"写回后 yaml 无法解析，已放弃写入：{e}")

    try:
        got = config_doc.to_leaves(config_doc.parse_annotated(new_text)).get(path)
    except Exception as e:                      # noqa: BLE001
        raise ConfigWriteError(f"写回后无法重新解析，已放弃写入：{e}")
    if got != new_raw:
        raise ConfigWriteError(
            f"写回自检失败（{path} 读回 {got!r} ≠ 期望 {new_raw!r}），已放弃写入")
    if len(new_text.splitlines()) != len(old_text.splitlines()):
        raise ConfigWriteError("写回改变了行数（可能插入了新行），已放弃写入")


def _backup(target: Path, text: str) -> Path:
    bak = target.with_name(target.name + ".bak")
    bak.write_bytes(text.encode("utf-8"))     # 同理：按字节，保住 CRLF
    return bak


def _atomic_write(target: Path, text: str) -> None:
    """同目录临时文件 → `os.replace`：中途崩溃不会留下半截配置。"""
    fd = -1
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(prefix=".agentmemhub-cfg-",
                                   suffix=".tmp", dir=str(target.parent))
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        tmp = ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _env_overrides_for(path: str) -> list[str]:
    """这个键当前被哪个环境变量压着（面板要提示"改了不生效"）。"""
    from agentmemhub.config_doc import ENV_OVERRIDES

    return [e["env"] for e in ENV_OVERRIDES if e["path"] == path]
