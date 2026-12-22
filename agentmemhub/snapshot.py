# -*- coding: utf-8 -*-
"""快照与回滚：索引库在线备份 + wiki 产物目录备份。

为什么必须有
============
wiki 产物与蒸馏表都是 **LLM 产物**：重编要花钱花时间，且 LLM 非确定性意味着
重编结果与原版**不会逐字一致**（域结构、标题都可能漂移）；unit_values 里的
反馈演化值更是完全不可重建。实测事故：测试污染导致 79 个 L1 会话产物丢失，
只能靠重编恢复（¥1.61 + 10 分钟）。有快照就是一次目录拷贝。

快照内容（全部可独立回滚）：
  · 索引库 session_rag.db 整库（sqlite backup API，WAL 安全，含蒸馏表/
    units/unit_values/向量/FTS——一份备份覆盖全部记忆数据）
  · wiki 产物目录（L1 + L2 整目录拷贝，含 manifest/failures/_domains）

存放：`<data_dir>/backups/<时间戳id>/`——data_dir 被测试沙箱覆盖
（AGENTMEM_HUB_DATA_DIR），备份随测试自动隔离，绝不污染真实数据。

保留策略：默认最多 5 份（超出删最旧），由配置 `snapshot.keep` 调整——见
`keep_count()`。一份约 190 MB（索引库 + 两级 wiki 产物），磁盘紧就调小。

回滚语义：restore 前会**先把当前状态做成快照**（防误恢复不可逆），
再整体覆盖。任何时刻都有一级后悔药。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from agentmemhub import config as hub_config
from agentmemhub.config import DEFAULT_SNAPSHOT

#: 快照保留份数内置默认（配置 `snapshot.keep` 覆盖；见 keep_count）。
#: 单一来源：直接取 config 层的默认值，避免同一默认值在两处各写一遍。
KEEP = DEFAULT_SNAPSHOT["keep"]


def keep_count() -> int:
    """生效的保留份数：配置 `snapshot.keep` > 内置默认 KEEP。

    非法值（非整数 / 小于 1）一律回退默认——本函数的产物是**删目录**的依据，
    配置里一个笔误不该把历史快照清空；宁可多留几份。
    """
    raw = hub_config.config().snapshot.get("keep", KEEP)
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return KEEP
    return v if v >= 1 else KEEP


def backups_dir() -> Path:
    return Path(hub_config.config().data_dir) / "backups"


def _wiki_dirs() -> tuple[Path | None, Path | None]:
    w = hub_config.config().wiki
    l1 = (w.get("out_l1") or "").strip()
    l2 = (w.get("out_l2") or "").strip()
    return (Path(l1) if l1 else None, Path(l2) if l2 else None)


def _index_db() -> Path:
    from agentmemhub.paths import index_db
    return index_db()


def create(reason: str = "手动", *,
           protect: "tuple[str, ...]" = ()) -> dict[str, Any]:
    """创建一份快照（索引库整库 + wiki 产物目录）。"""
    # id 精确到毫秒——同秒多次 create（如 restore 保护快照）不能互相覆盖
    ts = time.strftime("%Y%m%d_%H%M%S")
    sid = ts
    root = backups_dir() / sid
    n = 0
    while root.exists():                        # 同毫秒冲突时加序号
        n += 1
        sid = f"{ts}_{n}"
        root = backups_dir() / sid
    root.mkdir(parents=True, exist_ok=True)

    # ① 索引库在线备份（backup API 处理 WAL，无需停写）
    src_db = _index_db()
    parts = []
    if src_db.exists():
        dst = root / src_db.name
        src = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
        try:
            dst_conn = sqlite3.connect(str(dst))
            try:
                src.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src.close()
        parts.append(src_db.name)

    # ② wiki 产物目录
    for key, d in (("wiki_l1", _wiki_dirs()[0]), ("wiki_l2", _wiki_dirs()[1])):
        if d and d.exists():
            shutil.copytree(d, root / key, dirs_exist_ok=True)
            parts.append(key)

    meta = {
        "id": sid, "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason, "parts": parts,
    }
    (root / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    _prune(protect)
    return {**meta, "path": str(root), "keep": keep_count(),
            "size_mb": round(sum(f.stat().st_size for f in root.rglob("*")
                                 if f.is_file()) / 1e6, 1)}


def _prune(protect: "set[str] | tuple[str, ...]" = ()) -> list[str]:
    """保留最近 keep_count() 份，删最旧。返回被删的 id。

    `protect` 里的 id **绝不删**。`restore()` 会先做一份"当前状态"保护快照，
    而按名字排序删最旧时，可能正好把**正在恢复的那份**（通常就是最旧的）删掉：
    之后每个 part 都找不到、循环静默跳过，调用方却拿到成功 —— 用户以为回滚完成
    （2026-10-26 审计实测）。
    """
    root = backups_dir()
    keep = set(protect or ())
    snaps = sorted([d for d in root.iterdir() if d.is_dir()],
                   key=lambda d: d.name)
    removable = [d for d in snaps if d.name not in keep]
    excess = len(removable) - keep_count()
    removed = []
    for d in (removable[:excess] if excess > 0 else []):
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d.name)
    return removed


def list_snapshots() -> list[dict[str, Any]]:
    root = backups_dir()
    if not root.exists():
        return []
    out = []
    for d in sorted((x for x in root.iterdir() if x.is_dir()),
                    key=lambda d: d.name, reverse=True):
        meta = {}
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            pass
        out.append({
            "id": d.name,
            "created_at": meta.get("created_at"),
            "reason": meta.get("reason"),
            "parts": meta.get("parts") or [],
            "path": str(d),
            "size_mb": round(sum(f.stat().st_size for f in d.rglob("*")
                                 if f.is_file()) / 1e6, 1),
        })
    return out


def _safe_sid(sid: str) -> str:
    """快照 id 必须是一段名字。

    它会被拼进 `backups_dir()` 之后参与 `copy2` / `rmtree+copytree`，而
    `../..` 或绝对路径能直接越出备份根（`Path(root)/"/x"` 会丢弃 root）。
    网关层对 `snapshot_id` 只做透传，所以校验必须落在这一层。
    """
    s = str(sid or "").strip()
    if not s or s in (".", "..") or any(ch in s for ch in ("/", "\\", ":")):
        raise ValueError(f"快照 id 非法：{sid}")
    return s


def _restore_unlocked(sid: str, *, wiki_only: bool = False, db_only: bool = False,
                      ) -> dict[str, Any]:
    """回滚到指定快照。**先给当前状态做一份快照**（防误恢复不可逆），再覆盖。

    索引库恢复使用 SQLite 在线 backup API，由 SQLite 自己协调锁与 WAL；
    不再删除主文件后用 `copy2` 覆盖正在被别的连接使用的库，也不再存在
    可绕过安全边界的 `force`。存在 `-wal/-shm` 本身不是拒绝条件，SQLite
    会在真正冲突时返回 BUSY；这是有意的语义变化。
    """
    if wiki_only and db_only:
        raise ValueError("wiki_only 与 db_only 互斥；二者都 False 才表示全部回滚")
    sid = _safe_sid(sid)
    root = backups_dir().resolve()
    src = (root / sid).resolve()
    try:
        src.relative_to(root)             # 双保险：真被绕过也出不去
    except ValueError:
        raise ValueError(f"快照 id 越界：{sid}") from None
    if not (src / "meta.json").exists():
        raise ValueError(f"快照不存在：{sid}")
    bak_db = src / "session_rag.db"
    wiki_parts = [(key, src / key) for key in ("wiki_l1", "wiki_l2")]
    has_wiki = any(p.is_dir() for _, p in wiki_parts)
    wiki_dirs = dict(zip(("wiki_l1", "wiki_l2"), _wiki_dirs()))
    # 在创建保护快照和做任何覆盖之前，先把“到底能不能恢复”查清楚。旧实现
    # 把缺失部件静默跳过，最后拿 restored=[] 当成功返回。
    if not wiki_only and not db_only:
        if not bak_db.is_file():
            raise ValueError("快照缺少索引库部件（session_rag.db），无法整库回滚")
        if not has_wiki:
            raise ValueError("快照缺少 wiki 产物部件，无法整库回滚")
    elif db_only and not bak_db.is_file():
        raise ValueError("快照缺少索引库部件（session_rag.db）")
    elif wiki_only and not has_wiki:
        raise ValueError("快照缺少 wiki 产物部件")
    if not db_only:
        missing_targets = [key for key, bak in wiki_parts
                           if bak.is_dir() and wiki_dirs.get(key) is None]
        if missing_targets:
            raise ValueError(
                "当前未配置快照中 wiki 部件的输出目录：%s；请先配置 wiki.%s"
                % ("、".join(missing_targets),
                   " / wiki.".join("out_l1" if k == "wiki_l1" else "out_l2"
                                   for k in missing_targets)))
    if bak_db.is_file():
        _validate_db_backup(bak_db)
    # 保护快照必须**排除正在恢复的这一份**：按名字删最旧时它可能正好被删掉，
    # 之后每个 part 都找不到、静默跳过，调用方却看到成功。
    guard = create(reason=f"restore {sid} 前的当前状态保护快照", protect=(sid,))

    restored: list[str] = []

    # ① 索引库：先在线恢复到现有库（不是替换文件）。另一个连接持有 WAL 时
    # SQLite 会串行化或返回 BUSY；无论哪种结果都不会产生“混合页”。
    db_restored = False
    live_db = _index_db()
    live_existed_before = live_db.exists()
    if not wiki_only:
        try:
            _restore_db_online(src_db=bak_db, live_db=live_db)
        except sqlite3.Error as e:
            raise RuntimeError(
                "索引库恢复失败（可能正被占用；未强制覆盖，可稍后重试）：%s" % e
            ) from e
        restored.append(live_db.name)
        db_restored = True

    # ② wiki 产物：先完整复制到同盘暂存目录，再逐个换名。任何一步失败都不
    # 留下“删了旧目录、新目录只拷一半”的状态。
    if not db_only:
        pairs = [(bak, wiki_dirs.get(key)) for key, bak in wiki_parts
                 if bak.is_dir() and wiki_dirs.get(key) is not None]
        try:
            _swap_wiki_dirs(pairs)
        except Exception as e:                  # noqa: BLE001
            if db_restored:
                # wiki 换名失败时把刚恢复的 DB 用保护快照回写，避免“库已回滚、
                # 产物没回滚”的半状态。保护快照本身不参与 _prune(protect)。
                guard_db = backups_dir() / guard["id"] / "session_rag.db"
                if not live_existed_before:
                    # 恢复前 live 本就不存在：保护快照里也没有 DB 可回写。
                    # 自动回退到“原本不存在”，而不是留下快照库的半成品。
                    for p in (live_db, Path(str(live_db) + "-wal"),
                              Path(str(live_db) + "-shm")):
                        try:
                            p.unlink(missing_ok=True)
                        except OSError as e2:
                            e = RuntimeError("%s；删除新建 DB 失败：%s" % (e, e2))
                            break
                elif guard_db.is_file():
                    try:
                        _restore_db_online(src_db=guard_db, live_db=_index_db())
                    except Exception as e2:     # noqa: BLE001
                        e = RuntimeError("%s；DB 自动回退也失败，请用保护快照 %s：%s"
                                         % (e, guard["id"], e2))
                        raise RuntimeError("wiki 产物恢复失败：%s" % e) from e
            raise RuntimeError("wiki 产物恢复失败（旧目录已尽量回滚）：%s" % e) from e
        restored.extend(key for key, _ in wiki_parts
                        if (src / key).is_dir() and wiki_dirs.get(key) is not None)

    if not restored:
        raise ValueError("没有恢复任何部件，拒绝把空结果当作成功")
    return {"restored": restored, "snapshot": sid, "guard_snapshot": guard["id"]}


def _validate_db_backup(path: Path) -> None:
    """确认备份确实是一个完整可读的 SQLite 库，再进入任何写操作。"""
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise ValueError(f"索引库备份无法打开：{e}") from e
    if [str(r[0]).lower() for r in rows] != ["ok"]:
        raise ValueError("索引库备份自检失败：" + "；".join(str(r[0]) for r in rows[:3]))


def _restore_db_online(*, src_db: Path, live_db: Path) -> None:
    """用在线 backup API 把快照写进现有库。

    不能 unlink `-wal/-shm` 后 copy2：别的进程仍握有旧页缓存，它下一次
    checkpoint 会把恢复结果覆盖成混合状态。backup API 走正常 SQLite 锁与
    WAL 协议，失败会回滚自己的写入事务。
    """
    live_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(live_db), timeout=15.0)
        try:
            dst.execute("PRAGMA busy_timeout=15000")
            # 目标为空时也走同一路径：backup API 会建出完整文件。
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()


def _swap_wiki_dirs(pairs: list[tuple[Path, Path]]) -> None:
    """先全部暂存，再换名；换名中途失败时把已换的恢复回去。"""
    staged: list[tuple[Path, Path, Path, bool]] = []
    try:
        for i, (bak, dest) in enumerate(pairs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            tag = "%s-%d-%d" % (os.getpid(), time.time_ns(), i)
            stage = dest.parent / (".restore-new-%s" % tag)
            old = dest.parent / (".restore-old-%s" % tag)
            # 先登记再拷：copytree 可能在建出目录后中途失败，此时 finally
            # 也必须知道这个 stage 需要清理（旧实现 append 在成功之后会漏）。
            staged.append((stage, dest, old, dest.exists()))
            shutil.copytree(bak, stage)
        done: list[tuple[Path, Path, bool]] = []
        try:
            for stage, dest, old, existed in staged:
                if existed:
                    # 旧目录换到旁边的备份名，不用 rmtree：新目录换名失败时还
                    # 能完整换回来。名字里带 pid+ns，避免并发恢复互相撞。
                    os.replace(dest, old)
                try:
                    os.replace(stage, dest)
                except Exception:
                    if existed and old.exists():
                        os.replace(old, dest)
                    raise
                done.append((dest, old, existed))
        except Exception:
            for dest, old, existed in reversed(done):
                try:
                    shutil.rmtree(dest, ignore_errors=True)
                    if existed and old.exists():
                        os.replace(old, dest)
                except OSError:
                    pass
            raise
        for _, old, existed in done:
            if existed:
                shutil.rmtree(old, ignore_errors=True)
    finally:
        for stage, _, _, _ in staged:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)


def restore(sid: str, *, wiki_only: bool = False, db_only: bool = False,
            ) -> dict[str, Any]:
    """回滚入口：wiki 目录与 wiki.update 共用跨进程写锁。"""
    if wiki_only and db_only:
        raise ValueError("wiki_only 与 db_only 互斥；二者都 False 才表示全部回滚")
    if db_only:
        return _restore_unlocked(sid, wiki_only=False, db_only=True)
    from agentmemhub.run_lock import exclusive, wiki_key
    d1, d2 = _wiki_dirs()
    with exclusive(wiki_key(d1 or "", d2 or "")) as got:
        if not got:
            raise RuntimeError("已有 wiki 更新/回滚正在写产物，拒绝并发覆盖；请稍后重试")
        return _restore_unlocked(sid, wiki_only=wiki_only, db_only=False)
