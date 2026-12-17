"""
web.server — 把本地结果渲染成网页（纯标准库，零新增依赖）

为什么用 http.server 而不是 FastAPI/Flask
------------------------------------------
项目一直只有 3 个依赖（tushare / pandas / python-dotenv）。
个人看盘不需要框架：几个只读页面 + 几个 JSON 接口，标准库足够，
部署到服务器时也不用装额外的东西。

页面
----
    GET /                 总览：日线榜 + 盘中榜 + 行业强度 + 今日告警
    GET /api/ranking.json 日线榜（最近一次 --score 产物）
    GET /api/intraday.json 盘中榜（行业优先选股 + 15分钟指标）
    GET /api/industry.json 行业强度
    GET /api/alerts.json  今日告警
    GET /healthz          健康检查（部署用）

安全
----
- 默认只监听 127.0.0.1；
- 设了环境变量 ``WEB_USER`` / ``WEB_PASS`` 就启用 HTTP Basic 认证；
- 公网部署**务必**开认证或放在 Nginx + HTTPS 后面。
"""

from __future__ import annotations

import base64
import html
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import config

logger = logging.getLogger(__name__)

#: 统一用北京时间（GitHub runner 是 UTC，不处理会导致"8 小时前"这种错觉）
TZ_CN = timezone(timedelta(hours=8))

#: 页面自动刷新间隔（秒）
REFRESH_SECONDS = 60


# --------------------------------------------------------------------------
# 数据读取
# --------------------------------------------------------------------------
#: 各表只展示这些列（原始列名 -> 中文表头）；不在表里的列不显示，避免 100+ 列糊成一片
COLUMN_SPEC = {
    "ranking": [
        ("score", "评分"), ("tier", "档位"), ("signal", "信号"),
        ("ts_code", "代码"), ("name", "名称"),
        ("pct_chg", "涨幅"), ("close", "现价"), ("change", "涨跌"),
        ("turnover", "换手率"), ("volume_ratio_5", "量比"),
        ("macd_side", "MACD"), ("kdj_side", "KDJ"),
        ("divergence_label", "背离"),
        ("res_daily_label", "日线"), ("res_weekly_label", "周线"), ("res_monthly_label", "月线"),
        ("industry", "行业"), ("industry_rank", "行业排名"),
    ],
    "intraday": [
        # 与日线榜同构：名次/评分 → 代码/名称 → 涨幅/现价/涨跌 → 日内指标 → 行业 → 动量 → 背离/金叉
        ("rank", "#"), ("score", "盘中分"), ("ts_code", "代码"), ("name", "名称"),
        ("pct_chg", "涨幅"), ("price", "现价"), ("change_amount", "涨跌"),
        ("bar_pct", "15分%"), ("bar_close", "K线收"),
        ("dist_ma20_pct", "距MA20"), ("vr_15m", "量比"),
        ("macd_15m", "MACD"), ("kdj_15m", "KDJ"),
        ("divergence_15m", "背离"),
        ("week_label", "周线"), ("month_label", "月线"),
        ("golden_15m", "金叉"),
        ("dir_60m", "1H方向"), ("divergence_60m", "1H背离"),
        ("industry", "行业"), ("bucket", "来源"),
    ],
    "industry": [
        ("industry_rank", "#"), ("industry", "行业"), ("count", "家数"),
        ("avg_pct", "平均涨幅"), ("up_ratio", "上涨占比"), ("best", "领涨"),
        ("amount", "成交额(万)"),
    ],
    "alerts": [
        ("fired_at", "时间"), ("ts_code", "代码"), ("name", "名称"),
        ("rule_label", "规则"), ("level_label", "级别"), ("message", "说明"),
    ],
}


def _select(cols: list[str], rows: list[list[str]], key: str) -> tuple[list[str], list[list[str]]]:
    """按白名单裁剪列并翻译表头。"""
    spec = COLUMN_SPEC.get(key) or []
    if not spec or not cols:
        return cols, rows
    index = {c: i for i, c in enumerate(cols)}
    keep = [(c, label) for c, label in spec if c in index]
    if not keep:
        return cols, rows
    out_cols = [label for _, label in keep]
    out_rows = [[row[index[c]] for c, _ in keep] for row in rows]
    return out_cols, out_rows


def _sort_by_score(
    cols: list[str], rows: list[list[str]]
) -> tuple[list[str], list[list[str]]]:
    """按评分从高到低排序（列名可能是 score 或已发布的"评分"）。"""
    if not cols or not rows:
        return cols, rows
    idx = -1
    for key in ("score", "评分"):
        if key in cols:
            idx = cols.index(key)
            break
    if idx < 0:
        return cols, rows

    def key(row: list[str]) -> float:
        try:
            return -float(row[idx])
        except (TypeError, ValueError, IndexError):
            return 0.0

    return cols, sorted(rows, key=key)


def _latest_scored_csv() -> Path | None:
    d = Path(config.REPORT_DIR)
    # 兜底：GitHub runner 上如果 output/reports 为空（缓存没命中），
    # 就用上次发布时一起提交的 docs/data/ranking.csv，避免页面把榜单清空
    published = Path(config.BASE_DIR) / "docs" / "data" / "ranking.csv"
    if published.is_file():
        local = [p for p in d.glob("*.csv") if p.name.startswith(("screen_", "replay_"))] if d.is_dir() else []
        if not local:
            return published
    if not d.is_dir():
        return None
    for p in sorted([p for p in d.glob("*.csv") if p.name.startswith(("screen_", "replay_"))],
                    key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
        try:
            head = p.open(encoding="utf-8-sig").readline()
        except Exception:  # noqa: BLE001
            continue
        if "score" in head:
            return p
    return None


def _csv_quote_time(path: Path | None) -> str:
    """读盘中 CSV 里最大的 quote_time（"2026-12-08 15:00:00"），用作数据新旧判据。

    为什么不用文件 mtime：GitHub runner 上 ``output/reports`` 来自 Release 缓存，
    tar 解包会把 mtime 重置成本次解压时间，看起来"很新"，其实是上周的数据。
    CSV 里自带的时间戳才是真实的数据时刻。
    """
    if path is None or not path.is_file():
        return ""
    try:
        import csv as _csv

        with path.open(encoding="utf-8-sig", newline="") as fh:
            reader = _csv.DictReader(fh)
            if "quote_time" not in (reader.fieldnames or []):
                return ""
            values = [row.get("quote_time") or "" for row in reader]
    except Exception:  # noqa: BLE001
        return ""
    return max(values) if values else ""


def _newest_source(local: Path | None, published: Path) -> Path | None:
    """本地与"已发布副本"都在时，取 mtime 更新的那个。

    为什么需要：GitHub runner 上 ``output/reports`` 是从 Release 缓存恢复的，
    那是"上一次 rank 运行"保存的（可能是昨天的）。而 ``docs/data/`` 里的副本
    是每次发布时提交进仓库的（今天的）。直接读本地会把页面倒退回旧数据 ——
    尤其收盘选股那一次：它不产出盘中榜，却会用昨天的盘中 CSV 重新发布一遍。
    """
    local_ok = local is not None and local.is_file()
    pub_ok = published.is_file()
    if local_ok and pub_ok:
        return local if local.stat().st_mtime >= published.stat().st_mtime else published
    if local_ok:
        return local
    return published if pub_ok else None


def _published_json(key: str) -> tuple[list[str], list[list[str]], dict]:
    """读上次发布到 docs/api/ 的 JSON（列名已是中文，可直接复用）。"""
    path = Path(config.BASE_DIR) / "docs" / "api" / f"{key}.json"
    if not path.is_file():
        return [], [], {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return [], [], {}
    return list(payload.get("columns") or []), list(payload.get("rows") or []), payload


def _read_csv(path: Path | None, limit: int = 60) -> tuple[list[str], list[list[str]]]:
    if path is None or not path.is_file():
        return [], []
    try:
        import pandas as pd

        df = pd.read_csv(path).head(limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 %s 失败：%s", path, exc)
        return [], []
    return [str(c) for c in df.columns], [
        ["" if v != v else (f"{v:.2f}" if isinstance(v, float) else str(v)) for v in row]
        for row in df.itertuples(index=False, name=None)
    ]


def collect() -> dict:
    """汇总页面需要的全部数据。"""
    ranking_path = _newest_source(
        _latest_scored_csv(), Path(config.BASE_DIR) / "docs" / "data" / "ranking.csv")
    ranking_cols, ranking_rows = _read_csv(ranking_path, limit=60)
    ranking_cols, ranking_rows = _with_sides(ranking_cols, ranking_rows)
    ranking_cols, ranking_rows = _with_resonance(ranking_cols, ranking_rows)
    ranking_cols, ranking_rows = _select(ranking_cols, ranking_rows, "ranking")
    ranking_cols, ranking_rows = _sort_by_score(ranking_cols, ranking_rows)
    # 盘中榜/行业强度：以 CSV 内的 quote_time 为准选较新的一份
    data_dir = Path(config.BASE_DIR) / "docs" / "data"
    local_intra = Path(config.REPORT_DIR) / "intraday_rank_latest.csv"
    pub_intra = data_dir / "intraday.csv"
    use_published = _csv_quote_time(pub_intra) > _csv_quote_time(local_intra)
    intraday_path = pub_intra if use_published else local_intra
    intraday_cols, intraday_rows = _read_csv(intraday_path, limit=40)
    intraday_cols, intraday_rows = _select(intraday_cols, intraday_rows, "intraday")
    local_ind = Path(config.REPORT_DIR) / "intraday_industry_latest.csv"
    pub_ind = data_dir / "industry.csv"
    qi, qpi = _csv_quote_time(local_ind), _csv_quote_time(pub_ind)
    if qi and qpi:
        industry_path = pub_ind if qpi > qi else local_ind
    else:
        industry_path = _newest_source(local_ind, pub_ind)
    industry_cols, industry_rows = _read_csv(industry_path, limit=12)
    industry_cols, industry_rows = _select(industry_cols, industry_rows, "industry")

    alerts_path = Path(config.ALERT_DIR) / f"intraday_{datetime.now(TZ_CN):%Y%m%d}.csv"
    alert_cols, alert_rows = _read_csv(alerts_path, limit=80)
    alert_cols, alert_rows = _select(alert_cols, alert_rows, "alerts")

    ranking_ts = ""
    if ranking_path is not None:
        try:
            ranking_ts = datetime.fromtimestamp(
                ranking_path.stat().st_mtime, TZ_CN).isoformat(timespec="seconds")
        except Exception:  # noqa: BLE001
            pass
    intraday_ts = ""
    if intraday_path.is_file():
        try:
            intraday_ts = datetime.fromtimestamp(
                intraday_path.stat().st_mtime, TZ_CN).isoformat(timespec="seconds")
        except Exception:  # noqa: BLE001
            pass

    # 本次没产出的部分，沿用上次发布的 JSON：
    # scan 不会生成日线榜、rank 不会生成盘中榜，缺的那块不该被清空
    if not ranking_rows:
        c, r, _ = _published_json("ranking")
        if r:
            ranking_cols, ranking_rows = c, r
            ranking_ts = _published_json("all")[2].get("data_ts") or ranking_ts
    ranking_cols, ranking_rows = _sort_by_score(ranking_cols, ranking_rows)
    if not intraday_rows:
        c, r, _ = _published_json("intraday")
        if r:
            intraday_cols, intraday_rows = c, r
    if not industry_rows:
        c, r, _ = _published_json("industry")
        if r:
            industry_cols, industry_rows = c, r
    if not alert_rows:
        c, r, _ = _published_json("alerts")
        if r:
            alert_cols, alert_rows = c, r

    return {
        "generated_at": _now(),
        "data_ts": ranking_ts,
        "intraday_ts": intraday_ts,
        "ranking": {"file": ranking_path.name if ranking_path else None,
                    "columns": ranking_cols, "rows": ranking_rows},
        "intraday": {"columns": intraday_cols, "rows": intraday_rows},
        "industry": {"columns": industry_cols, "rows": industry_rows},
        "alerts": {"columns": alert_cols, "rows": alert_rows},
    }


def _with_sides(cols: list[str], rows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    """给日线榜派生 MACD/KDJ 方向（由 dif/dea、k/d 判断，NaN 给 "-"）。"""
    if not cols:
        return cols, rows
    idx = {c: i for i, c in enumerate(cols)}

    def side(a: str, b: str, up: str, down: str) -> str:
        try:
            va, vb = float(a), float(b)
        except (TypeError, ValueError):
            return "-"
        if va != va or vb != vb:
            return "-"
        return up if va > vb else down

    new_cols = list(cols) + ["macd_side", "kdj_side"]
    new_rows = []
    for row in rows:
        r = list(row)
        try:
            macd = side(r[idx["dif"]], r[idx["dea"]], "多头", "空头") if {"dif", "dea"} <= idx.keys() else "-"
            kdjv = side(r[idx["k"]], r[idx["d"]], "金叉", "死叉") if {"k", "d"} <= idx.keys() else "-"
        except Exception:  # noqa: BLE001
            macd = kdjv = "-"
        new_rows.append(r + [macd, kdjv])
    return new_cols, new_rows


def _with_resonance(
    cols: list[str], rows: list[list[str]]
) -> tuple[list[str], list[list[str]]]:
    """把 resonance_daily/weekly/monthly 三个布尔列派生成「多头/空头/—」标签列。

    这三列在 125 列的原始 CSV 里是 True/False/NaN，直接显示会看不懂，
    所以在这里统一翻译成中文，并区分"历史不足（—）"和"明确空头"。
    """
    if not cols:
        return cols, rows
    idx = {c: i for i, c in enumerate(cols)}
    keys = (
        ("resonance_daily", "res_daily_label"),
        ("resonance_weekly", "res_weekly_label"),
        ("resonance_monthly", "res_monthly_label"),
    )
    if not any(src in idx for src, _ in keys):
        return cols, rows

    def label(value: str) -> str:
        s = str(value).strip().lower()
        if s in ("true", "1", "1.0"):
            return "多头"
        if s in ("false", "0", "0.0"):
            return "空头"
        return "—"

    new_cols = list(cols) + [dst for _, dst in keys]
    new_rows = []
    for row in rows:
        r = list(row)
        for src, _ in keys:
            r.append(label(row[idx[src]]) if src in idx else "—")
        new_rows.append(r)
    return new_cols, new_rows


def _now() -> str:
    return datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
# HTML 渲染
# --------------------------------------------------------------------------
_CSS = """
:root{--bg:#0f1419;--card:#161d24;--line:#233040;--fg:#e6edf3;--dim:#8b9bab;
      --up:#f85149;--down:#3fb950;--gold:#d29922}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
     font:25.5px/1.3 -apple-system,"Microsoft YaHei UI","Segoe UI",sans-serif}
header{padding:7px 10px;border-bottom:1px solid var(--line);display:flex;
       align-items:baseline;gap:16px;flex-wrap:wrap}
h1{font-size:33px;margin:0}
.meta{color:var(--dim);font-size:23px}
section{margin:6px 8px;background:var(--card);border:1px solid var(--line);
        border-radius:8px;overflow:hidden}
h2{font-size:23px;margin:0;padding:3px 9px;border-bottom:1px solid var(--line);
   color:var(--gold);font-weight:600;letter-spacing:.5px}
summary{font-size:23px;padding:3px 9px;color:var(--gold);font-weight:600;
        letter-spacing:.5px;cursor:pointer;user-select:none;list-style:none;
        border-bottom:1px solid var(--line)}
summary::-webkit-details-marker{display:none}
summary::before{content:"▸ ";color:var(--dim)}
details[open] summary::before{content:"▾ "}
summary .hint{font-size:14px;color:var(--dim);font-weight:400;margin-left:10px}
details[open] summary .hint{display:none}
table{width:auto;border-collapse:collapse;font-size:21.5px}
th,td{padding:1px 6px;text-align:right;white-space:nowrap;line-height:1.12;
      border-bottom:1px solid rgba(35,48,64,.28)}
th{position:sticky;top:0;background:#1b242d;color:var(--dim);font-weight:500;
   text-align:right;z-index:1}
th:nth-child(-n+5),td:nth-child(-n+5){text-align:left}
th.c-ind,td.c-ind{width:138px;max-width:138px;padding-left:5px;padding-right:4px;text-align:left}
.ind{max-width:128px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
tbody tr:hover{background:rgba(35,48,64,.45)}
td.up{color:var(--up)}
td.down{color:var(--down)}
.empty{padding:18px 14px;color:var(--dim)}
.wrap{overflow-x:auto;text-align:left}
footer{color:var(--dim);font-size:21.5px;padding:6px 10px 12px}
.health{padding:4px 10px;font-size:23px;font-weight:600;border-bottom:1px solid var(--line)}
.health.ok{background:#12301c;color:#4ade80}
.health.warn{background:#3a2f10;color:#fbbf24}
.health.bad{background:#3a1414;color:#f87171}
.health .sub{font-weight:400;color:var(--dim);margin-left:8px}
.countdown{padding:3px 10px;font-size:23px;color:#9fb3c8;background:#111820;border-bottom:1px solid var(--line)}
.countdown b{color:#e6edf3;font-variant-numeric:tabular-nums}
.countdown .k{color:#6b7c8f;margin-right:8px;display:inline-block;min-width:150px}
.countdown .cd-row{padding:1px 0}
"""


def _cell_class(value: str) -> str:
    v = str(value).strip()
    if v.startswith("+"):
        return ' class="up"'
    if v.startswith("-"):
        return ' class="down"'
    return ""


#: 这些列内容短、但要占满一整列很浪费宽度 —— 单独收窄
_NARROW_COLS = {"行业"}


def _table(cols: list[str], rows: list[list[str]], limit: int = 60) -> str:
    if not cols:
        return '<div class="empty">暂无数据</div>'
    narrow = {i for i, c in enumerate(cols) if c in _NARROW_COLS}
    head = "".join(
        f'<th class="c-ind">{html.escape(c)}</th>' if i in narrow else f"<th>{html.escape(c)}</th>"
        for i, c in enumerate(cols)
    )
    body = []
    for row in rows[:limit]:
        cells = []
        for i, v in enumerate(row):
            text = html.escape(str(v))
            if i in narrow:
                cells.append(f'<td class="c-ind"><div class="ind">{text}</div></td>')
            else:
                cells.append(f"<td{_cell_class(v)}>{text}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return (
        '<div class="wrap"><table><thead><tr>'
        + head
        + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def render_index() -> str:
    data = collect()
    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="{REFRESH_SECONDS}">
<title>A股筛选器 · 看板</title><style>{_CSS}</style></head>
<body>
<div id="health" class="health">检查数据新鲜度…</div>
<div id="countdown" class="countdown">计算下次更新时间…</div>
<header>
  <h1>A股筛选器 · 看板</h1>
  <span class="meta">生成于 {data['generated_at']}（北京时间）· 每 {REFRESH_SECONDS} 秒自动刷新</span>
</header>

<section><details><summary>日线榜（每日收盘 · 日/周/月共振）{('· ' + data['ranking']['file']) if data['ranking']['file'] else ''}<span class="hint">点击展开</span></summary>
{_table(data['ranking']['columns'], data['ranking']['rows'])}</details></section>

<section><details><summary>盘中榜（每 15 分钟刷新 · 15分/1H/周/月 多周期评分）<span class="hint">点击展开</span></summary>
{_table(data['intraday']['columns'], data['intraday']['rows'], limit=40)}</details></section>

<section><details><summary>行业强度<span class="hint">点击展开</span></summary>
{_table(data['industry']['columns'], data['industry']['rows'], limit=12)}</details></section>

<section><h2>今日盘中告警</h2>
{_table(data['alerts']['columns'], data['alerts']['rows'], limit=80)}</section>

<footer>本页仅展示本地计算结果，不构成投资建议。数据：Tushare（日线）+
腾讯/新浪（实时快照）+ 东财（15分钟K线）。</footer>
</body></html>"""
    return html.replace("</body>", _health_script(data.get("data_ts") or "") + "\n</body>", 1)


#: 健康条脚本：数据新鲜度在**浏览器端**计算，静态页放几天也能判断是否过期
_HEALTH_JS = """
<script>
(function () {
  var dataTs = "__TS__";
  var el = document.getElementById("health");
  if (!el) return;
  function human(h) {
    if (h < 1) return "不到 1 小时";
    if (h < 48) return Math.round(h) + " 小时";
    return Math.round(h / 24) + " 天";
  }
  function render() {
    if (!dataTs) {
      el.className = "health bad";
      el.innerHTML = "\u26a0 还没有榜单数据<span class='sub'>去 GitHub Actions 看是否跑过 rank 模式</span>";
      return;
    }
    var t = new Date(dataTs);
    var h = (Date.now() - t.getTime()) / 3600000;
    var when = t.toLocaleString("zh-CN", {month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit"});
    if (h <= 30) {
      el.className = "health ok";
      el.innerHTML = "\u2713 数据正常<span class='sub'>榜单更新于 " + when + "（" + human(h) + "前）</span>";
    } else if (h <= 80) {
      el.className = "health warn";
      el.innerHTML = "\u25b3 数据可能未更新<span class='sub'>最后更新 " + when + "（" + human(h) + "前）\u00b7 若今天是交易日且已过 22:30，检查 GitHub Actions</span>";
    } else {
      el.className = "health bad";
      el.innerHTML = "\u2715 数据已过期<span class='sub'>最后更新 " + when + "（" + human(h) + "前）\u00b7 多半是定时任务挂了</span>";
    }
  }
  render();
  setInterval(render, 60000);

  // 折叠区块的展开状态跨自动刷新保持（60 秒刷新一次，不然刚展开就被收起）
  try {
    var boxes = document.querySelectorAll("details");
    for (var bi = 0; bi < boxes.length; bi++) {
      (function (box, idx) {
        var key = "det-" + idx;
        if (sessionStorage.getItem(key) === "1") box.open = true;
        box.addEventListener("toggle", function () {
          sessionStorage.setItem(key, box.open ? "1" : "0");
        });
      })(boxes[bi], bi);
    }
  } catch (e) {}

  // ---------------- 更新倒计时（客户端计算，静态页也准） ----------------
  var cd = document.getElementById("countdown");
  function bjNow() {
    // 把本机时间换算成北京时间（UTC+8），手机在任何时区都对
    var d = new Date();
    return new Date(d.getTime() + (d.getTimezoneOffset() + 480) * 60000);
  }
  function hm(mm) {
    var h = Math.floor(mm / 60), m = mm % 60;
    return (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m;
  }
  function dur(ms) {
    var s = Math.max(0, Math.floor(ms / 1000));
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (h > 0) return h + " 小时 " + m + " 分";
    if (m > 0) return m + " 分 " + sec + " 秒";
    return sec + " 秒";
  }
  function candidates(bj) {
    var out = [];
    for (var off = 0; off <= 3; off++) {
      var d = new Date(bj.getTime() + off * 86400000);
      var wd = d.getDay();
      if (wd === 0 || wd === 6) continue;         // 周末不更新
      var y = d.getFullYear(), mo = d.getMonth(), da = d.getDate();
      var marks = [];
      for (var t = 9 * 60 + 45; t <= 11 * 60 + 30; t += 15) marks.push(t);
      for (var u = 13 * 60 + 15; u <= 15 * 60; u += 15) marks.push(u);
      for (var i = 0; i < marks.length; i++) {
        var ts = new Date(y, mo, da, Math.floor(marks[i] / 60), marks[i] % 60).getTime();
        if (ts > bj.getTime() + 20000) {
          out.push({ ts: ts, label: (off === 0 ? "盘中榜 " : "明日盘中 ") + hm(marks[i]), kind: "intra" });
        }
      }
      var tsd = new Date(y, mo, da, 22, 30).getTime();
      if (tsd > bj.getTime() + 20000) {
        out.push({ ts: tsd, label: "日线榜 " + (off === 0 ? "今晚" : "明晚") + " 22:30", kind: "daily" });
      }
    }
    out.sort(function (a, b) { return a.ts - b.ts; });
    return out;
  }
  function inSession(bj) {
    var wd = bj.getDay();
    if (wd === 0 || wd === 6) return false;
    var mins = bj.getHours() * 60 + bj.getMinutes();
    return (mins >= 570 && mins <= 690) || (mins >= 780 && mins <= 900);
  }
  var dataDate = (dataTs || "").slice(0, 10);
  function tick() {
    var bj = bjNow();
    var c = candidates(bj);
    if (!c.length) { cd.innerHTML = '<div class="cd-row">下个交易日开盘前无更新</div>'; return; }
    var intra = c.filter(function (x) { return x.kind === "intra"; })[0];
    var daily = c.filter(function (x) { return x.kind === "daily"; })[0];
    var rows = [];

    if (intra) {
      var open = inSession(bj);
      var label = intra.label.replace("盘中榜 ", "").replace("明日盘中 ", "明日 ");
      rows.push('<div class="cd-row"><span class="k">盘中榜 · 每 15 分钟</span>'
        + (open ? "下次 " : '<span style="color:#6b7c8f">休市中</span> ')
        + "<b>" + label + "</b>（还有 " + dur(intra.ts - bj.getTime()) + "）</div>");
    }
    if (daily) {
      var dd = dataDate ? dataDate.slice(5).replace("-", "/") : "";
      rows.push('<div class="cd-row"><span class="k">日线榜 · 每晚 22:30</span>'
        + (dd ? "当前数据 <b>" + dd + "</b>（供下一交易日开盘）· " : "")
        + "下次刷新 <b>" + daily.label.replace("日线榜 ", "") + "</b>（还有 "
        + dur(daily.ts - bj.getTime()) + "）</div>");
    }
    cd.innerHTML = rows.join("");
  }
  tick();
  setInterval(tick, 1000);
})();
</script>
"""


def _health_script(data_ts: str) -> str:
    """生成健康条脚本，注入数据时间戳。"""
    import json as _json
    safe = _json.dumps(data_ts or "")[1:-1]      # 转义为 JS 字符串内容
    return _HEALTH_JS.replace("__TS__", safe)


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------
def _auth_ok(header: str | None) -> bool:
    user = os.getenv("WEB_USER", "").strip()
    pwd = os.getenv("WEB_PASS", "").strip()
    if not user or not pwd:
        return True                      # 未配置 = 不启用认证
    if not header or not header.startswith("Basic "):
        return False
    try:
        raw = base64.b64decode(header[6:]).decode("utf-8")
        got_user, _, got_pwd = raw.partition(":")
    except Exception:  # noqa: BLE001
        return False
    return got_user == user and got_pwd == pwd


class Handler(BaseHTTPRequestHandler):
    server_version = "cn-stock-screener"

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _deny(self) -> None:
        self._send(401, b"auth required", "text/plain; charset=utf-8",
                   {"WWW-Authenticate": 'Basic realm="cn-stock-screener"'})

    def do_GET(self) -> None:  # noqa: N802
        if not _auth_ok(self.headers.get("Authorization")):
            self._deny()
            return
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/healthz":
                self._send(200, b"ok", "text/plain; charset=utf-8")
            elif path == "/api/all.json":
                self._send(200, json.dumps(collect(), ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            elif path in ("/api/ranking.json", "/api/intraday.json",
                          "/api/industry.json", "/api/alerts.json"):
                key = path.split("/")[2].split(".")[0]
                payload = json.dumps(collect().get(key, {}), ensure_ascii=False)
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/":
                self._send(200, render_index().encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.exception("请求失败 %s", path)
            self._send(500, f"error: {type(exc).__name__}: {exc}".encode("utf-8"),
                       "text/plain; charset=utf-8")

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        logger.debug("%s - %s", self.address_string(), fmt % args)


def serve(host: str = "127.0.0.1", port: int = 8000, background: bool = False):
    """启动网页服务（默认阻塞）。返回 (server, thread)。"""
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    logger.info("网页看板：http://%s:%d/  （认证：%s）",
                host, port, "开" if os.getenv("WEB_PASS") else "关")
    if not background:
        try:
            thread.join()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.shutdown()
    return httpd, thread


__all__ = ["serve", "render_index", "collect", "REFRESH_SECONDS"]
