# -*- coding: utf-8 -*-
"""`index.html` 的**结构**守护：视图容器必须在 `#app` 里。

起因是一个真实 bug（2026-10-24）：新增「设置」页时把 `#viewSettings` 拼到了
`#app` 的闭合 `</div>` **之后**，于是它跑到 flex 布局之外，切过去整页空白 ——
而 `<div` 与 `</div>` 的**数量仍然平衡**，肉眼点不出问题，`node --check`
也只看 JS。同理，容器少包一层不会报错，只会"什么都没有"。

所以这里不数标签个数，而是**算祖先链**：不管中间怎么增删，只要某个视图的
祖先里没有 `app`，就是插错了位置。

实现上顺带处理两个坑：`#jobBar` 是 `<section>` 不是 `<div>`（按 div 扫会漏），
JS 模板串里也有一堆 `<div`（不剔掉会把栈搅乱）。
"""
from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "agentmemhub" / "web" / "static"

# 任意标签：闭合位、标签名、属性串、自闭合斜杠
_ANY_TAG = re.compile(r"<(/?)([a-zA-Z][\w:-]*)\b([^>]*?)(/?)>")
_ID = re.compile(r'\bid="([^"]+)"')
_VOID = {"br", "img", "input", "hr", "meta", "link", "source", "area",
         "base", "col", "embed", "param", "track", "wbr"}

VIEW_IDS = ("viewConvs", "viewMemories", "viewWiki", "viewSettings")


def _blank(m: re.Match) -> str:
    """按原长度替换成空格，保持后续位置计算不变。"""
    return " " * (m.end() - m.start())


def _html_stripped() -> str:
    """去掉 `<script>` 与 HTML 注释（JS 模板串里的 `<div` 会干扰栈式扫描）。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = re.sub(r"(?s)<script\b.*?</script>", _blank, html)
    return re.sub(r"(?s)<!--.*?-->", _blank, html)


def _ancestor_ids(html: str, target: str) -> list[str]:
    """返回 `#target` 所在元素的祖先 id（由内到外，无 id 的祖先跳过）。"""
    m = re.search(rf'\bid="{re.escape(target)}"', html)
    if not m:
        raise AssertionError(f"index.html 里找不到 #{target}")
    stack: list[tuple[str, str | None]] = []
    for t in _ANY_TAG.finditer(html, 0, m.start()):
        closing, name, attrs, selfclose = (t.group(1), t.group(2).lower(),
                                           t.group(3), t.group(4))
        if selfclose or name in _VOID:
            continue
        if closing:
            while stack:                      # 弹到同名标签，容忍轻微不闭合
                if stack.pop()[0] == name:
                    break
            continue
        i = _ID.search(attrs or "")
        stack.append((name, i.group(1) if i else None))
    return [i for _n, i in stack if i]


def test_所有视图容器都在_app_内():
    """每个视图都必须有 `#app` 祖先，否则切过去是一片空白。"""
    html = _html_stripped()
    for vid in VIEW_IDS:
        anc = _ancestor_ids(html, vid)
        assert "app" in anc, f"#{vid} 不在 #app 内，祖先链={anc}"


def test_任务条在_app_内且不属于任何视图():
    """全局任务条要跨标签页可见，所以必须在 `#app` 里、又在所有视图之外。"""
    html = _html_stripped()
    anc = _ancestor_ids(html, "jobBar")
    assert "app" in anc, f"#jobBar 不在 #app 内，祖先链={anc}"
    assert not (set(VIEW_IDS) & set(anc)), f"#jobBar 被包进了某个视图：{anc}"


def test_设置页与记忆溯源的关键节点齐全():
    """JS 里 `$('#id')` 拿不到元素会静默失败，这里先钉住。"""
    html = _html_stripped()
    for eid in ("cfgDrift", "cfgDriftSum", "cfgDriftToggle", "cfgDriftBody",
                "cfgList", "cfgFile", "cfgStats", "cfgSearch", "cfgFoldBtn",
                "memTimeline", "memTimelineBtn", "memoPeek", "memoPeekBody"):
        assert f'id="{eid}"' in html, f"缺少 #{eid}"


def test_设置页提示与可编辑能力一致():
    """设置页已支持 inline 编辑，不能再残留「本页只读」的旧文案。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "本页<b>只读</b>" not in html
    assert "点带「可编辑」标记的值" in html
    assert "自动备份" in html


def test_前端配置脱敏不误伤maxTokens():
    """前端 `cfgMask()` 与服务端词边界同口径，不能把 maxTokens 计数值打成 ***。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    m = re.search(r"const CFG_SENSITIVE = /(.+?)/i;", html)
    assert m, "找不到 CFG_SENSITIVE"
    rx = re.compile(m.group(1), re.I)
    assert not rx.search("rag.models.bge-small-zh-v1.5.maxTokens")
    assert rx.search("notify.pushplus.token")


def test_生命周期卡片的关键节点齐全():
    """JS 里 `$('#id')` 拿不到元素会**静默失败** —— 生命周期卡片同样要钉住。

    2026-11-19 加 M3.3 时新增：候选 / 冲突队列 / 已归档三块。
    """
    html = _html_stripped()
    for eid in ("lifecycleChips", "lifecycleCandidates", "lifecycleEmpty",
                "lifecycleConflicts", "lifecycleConflictCount",
                "lifecycleConflictEmpty", "lifecycleArchived",
                "lifecycleArchivedCount", "lifecycleArchivedToggle",
                "lifecycleRefreshBtn", "lifecycleArchiveBtn",
                "lifecycleArchiveBtnLabel"):
        assert f'id="{eid}"' in html, f"缺少 #{eid}"


def test_esc_必须转义引号():
    """`esc()` 被用在**属性内插值**上（`title="${esc(x)}"` 等十余处）。

    不转义 `"` 时，内容里一个引号就能闭合属性、注入事件处理器 —— 数据源包括
    会话标题（用户说的第一句话）与蒸馏记忆正文（LLM 从对话提炼）。而注入的
    脚本与面板**同源**，`_same_site_guard` 拦不住它，可直接调删除/回滚接口。

    所以这条守的是「escaping 函数定义里必须同时出现两个引号转义」——
    文本位置多转义两个字符无副作用（`&quot;` 仍渲染成 `"`）。
    """
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    at = html.find("const esc = s=>")
    assert at >= 0, "找不到 esc 定义"
    body = html[at:at + 400]
    assert "&quot;" in body, "esc 必须转义双引号（属性内插值的 XSS 面）"
    assert "&#39;" in body, "esc 必须转义单引号"


def test_视图顺序与标签顺序一致():
    """标签栏顺序（会话/记忆/知识库/设置）应与 DOM 中视图顺序一致，
    否则键盘与读屏顺序跟视觉顺序对不上。"""
    html = _html_stripped()
    pos = [html.index(f'id="{v}"') for v in VIEW_IDS]
    assert pos == sorted(pos), f"视图顺序与标签不一致：{list(zip(VIEW_IDS, pos))}"


NAV_IDS = ("tabConvs", "wkTabBrowse", "wkTabOps", "wkTabFeed", "tabSettings",
           "memTabList", "memTabSearch", "memTabWrite", "memTabHealth", "memTabLifecycle")


def test_侧栏导航节点在_app_内且入口齐全():
    """2026-12-15：顶部四标签 → 左侧可折叠层级侧栏。

    JS 按 id 绑事件（navInit），缺一个 id 就静默不响应；侧栏必须在 #app 内、
    且各入口在 #sideNav 里，否则 flex 布局把它挤出去/点不到。
    """
    html = _html_stripped()
    for nid in ("sideNav", "sideMenu", "sideMenuBtn", "sideCollapseBtn",
                "sideScrim", "mainCol"):
        assert f'id="{nid}"' in html, f"缺少 #{nid}"
    for nid in NAV_IDS:
        assert f'id="{nid}"' in html, f"缺少导航入口 #{nid}"
        anc = _ancestor_ids(html, nid)
        assert "sideNav" in anc and "app" in anc, f"#{nid} 不在侧栏 #sideNav 内：{anc}"
    assert "tab-btn" not in html, "旧顶部标签栏的样式残留"


def test_侧栏分组与深链路由存在():
    """层级：分组(data/wiki/settings) → 页面入口（data-tab / data-wiki-sub）。"""
    html = _html_stripped()
    for g in ("data", "wiki", "settings"):
        assert f'data-group="{g}"' in html, f"缺少分组 {g}"
    for sub in ("browse", "ops", "feed"):
        assert f'data-wiki-sub="{sub}"' in html, f"缺少知识库子页 {sub}"
    for tab in ("convs", "settings"):
        assert f'data-tab="{tab}"' in html, f"缺少一级页面 {tab}"
    # 路由/折叠逻辑在 <script> 里，_html_stripped() 会把脚本挖空 → 读原文
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "function applyRoute" in raw and "hashchange" in raw, "深链路由缺失"
    assert "function navSetRail" in raw and "NAV.rail" in raw, "侧栏折叠状态缺失"


def test_记忆操作子页入口与视图存在():
    """2026-12-15：统一会话 → 记忆操作（提取/清洗/蒸馏/写入）四个子页。

    入口在「统一会话」二级分组里（data-ops），四个 pane 与步骤条 id 必须齐全
    （JS 按 id 绑事件）；原记忆报表页的旧操作块 / 图表 / 日志块已瘦身移除。
    """
    html = _html_stripped()
    for oid in ("ingest", "clean", "distill", "push"):
        assert f'data-ops="{oid}"' in html, f"缺少记忆操作入口 {oid}"
    for v in ("viewOps", "opsPaneIngest", "opsPaneClean", "opsPaneDistill", "opsPanePush"):
        assert f'id="{v}"' in html, f"缺少记忆操作节点 #{v}"
    assert 'data-group="convs"' in html and "side-group-sub" in html, "统一会话二级分组缺失"
    for dead in ("adminSource", "adminIngestBtn", "adminPushBtn", "logsOut", "trendChart"):
        assert dead not in html, f"旧记忆操作/日志/图表残留：{dead}"
    assert 'id="convSummaryLine"' in html, "会话页一行摘要缺失"
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "/api/admin/overview" in raw and "function opsRender" in raw, "记忆操作数据渲染缺失"
    assert "function opsGo" in raw and "function gotoOps" in raw, "记忆操作路由缺失"


def test_记忆报表子页入口与视图存在():
    """2026-12-15：记忆报表 → 记忆列表 / 检索记忆 / 写入记忆 / 记忆库健康 / 生命周期 五个子页。

    和「统一会话 → 记忆操作」同款：侧栏子项 data-msub + #viewMemories 里五个 .mem-pane
    （缺一个 pane id，JS 的 memShowSub 就会把那个子页永远藏着）。
    """
    html = _html_stripped()
    assert 'data-group="mems"' in html, "记忆报表二级分组缺失"
    for mid in ("list", "search", "write", "health", "lifecycle"):
        assert f'data-msub="{mid}"' in html, f"缺少记忆报表子页入口 {mid}"
    for v in ("memPaneList", "memPaneSearch", "memPaneWrite", "memPaneHealth", "memPaneLifecycle"):
        assert f'id="{v}"' in html, f"缺少记忆报表子页节点 #{v}"
        anc = _ancestor_ids(html, v)
        assert "viewMemories" in anc and "app" in anc, f"#{v} 不在 #viewMemories 内：{anc}"
    assert 'id="tabMems"' not in html, "旧的单层「记忆报表」入口应已换成二级分组"
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "function memShowSub" in raw and "function gotoMemSub" in raw, "记忆报表子页切换缺失"
    assert "MEMS.sub" in raw and "memSubHref" in raw, "记忆报表子页路由状态缺失"


def test_检索记忆的筛选控件与列表渲染存在():
    """2026-12-15：检索记忆独立子页 = 语义检索 + 结果层筛选（层级/来源/性质/条数）+ 列表。"""
    html = _html_stripped()
    for cid in ("engineKw", "engineSearchBtn", "engineKind", "engineSource",
                "engineOrigin", "engineTop", "engineResetBtn", "engineMeta", "engineHits"):
        assert f'id="{cid}"' in html, f"缺少检索控件 #{cid}"
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    for fn in ("function engineSearch", "function engineHydrateFilters",
               "function engineReadFilters", "function engineHitHref"):
        assert fn in raw, f"缺少检索逻辑 {fn}"
    assert "p.set('kind'" in raw and "p.set('origin'" in raw and "p.set('source'" in raw, \
        "检索请求未携带筛选参数"
    assert "ENG.seq" in raw, "检索缺少竞态保护"


def test_写入记忆表单与两种写入方式存在():
    """2026-12-15：写入记忆子页 —— MCP 写入（同 memory_save）/ 手动写入（仅 units）。"""
    html = _html_stripped()
    for cid in ("memWriteSrcMcp", "memWriteSrcManual", "memWriteContent", "memWriteType",
                "memWriteImportance", "memWriteTopic", "memWriteTags", "memWriteTtl",
                "memWriteSubmit", "memWriteHint", "memWriteOut"):
        assert f'id="{cid}"' in html, f"缺少写入控件 #{cid}"
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "function memWriteSubmit" in raw and "function memWriteSyncSource" in raw, \
        "写入记忆逻辑缺失"
    assert "'/api/memories'" in raw, "写入请求未指向 POST /api/memories"
    assert "src === 'mcp'" in raw and "value: 'manual'" in raw or 'value="manual"' in raw, \
        "写入方式切换缺失"


def test_扫描器本身可信():
    """守测试自己：一个永远返回"没问题"的扫描器比没有测试更危险。"""
    assert "app" not in _ancestor_ids('<div id="app"></div><div id="vX"></div>', "vX")
    assert "app" in _ancestor_ids('<div id="app"><div id="vX"></div></div>', "vX")
    # 混用标签时也要对（#jobBar 就是 <section>）
    assert "app" in _ancestor_ids(
        '<div id="app"><section id="bar"><div id="vX"></div></section></div>', "vX")
    # 自闭合标签不该把栈带偏
    assert "app" in _ancestor_ids(
        '<div id="app"><br><img src="a"><div id="vX"></div></div>', "vX")
