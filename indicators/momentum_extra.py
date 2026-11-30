"""
indicators.momentum_extra — MACD / KDJ 的衍生信号：**背离** 与 **金叉**

为什么单独一个模块
------------------
`macd` / `kdj` 只算数值本身（DIF/DEA/K/D），而"背离"和"金叉"是它们的**派生判断**：
必须同时看价格与指标、并且要看**历史**（上穿那一刻）。放在这里可以独立测试，
也避免让 momentum.py 越堆越多。

口径
----
背离（divergence）
    把最近 ``recent + prior`` 根 K 线切成两段：近期 ``recent`` 根、更早 ``prior`` 根。

      底背离：近期最低价 < 更早最低价，但近期 DIF 低点 > 更早 DIF 低点
              （价创新低，指标没有创新低 —— 下跌动能在衰竭）
      顶背离：近期最高价 > 更早最高价，但近期 DIF 高点 < 更早 DIF 高点
              （价创新高，指标没有创新高 —— 上涨动能在衰竭）

    默认 ``recent=15`` / ``prior=45``（合计 60 根，约 3 个月）。

金叉（golden cross）
    记录"距最近一次金叉经过了几根 K 线"：

      MACD 金叉：DIF 上穿 DEA
      KDJ  金叉：K 上穿 D

    ``0`` = 当天金叉；``9999`` = 这段历史里从没出现过（数据不足或一直死叉）。

输出列
------
``divergence``           1 底背离 / -1 顶背离 / 0 无
``divergence_label``     "底背离" / "顶背离" / ""
``macd_gold_days``       距 MACD 金叉的根数
``kdj_gold_days``        距 KDJ 金叉的根数
``golden_cross_days``    两者中更近的那个
``golden_cross_label``   "双金叉" / "MACD金叉" / "KDJ金叉" / ""
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from indicators import register
from indicators._util import numeric, with_columns

#: 近期窗口 / 对照窗口（根）
RECENT_BARS = 15
PRIOR_BARS = 45

#: 金叉"还算新"的阈值（根）
FRESH_BARS = 3

#: 从未出现过的占位值
NEVER = 9999


def _ensure_macd_kdj(df: pd.DataFrame) -> pd.DataFrame:
    """缺 dif/dea 或 k/d 时自己补算，免依赖指标注册顺序。"""
    out = df
    if "dif" not in out.columns or "dea" not in out.columns:
        from indicators.momentum import macd as _macd

        out = _macd(out)
    if "k" not in out.columns or "d" not in out.columns:
        from indicators.momentum import kdj as _kdj

        out = _kdj(out)
    return out


def divergence(
    df: pd.DataFrame,
    recent: int = RECENT_BARS,
    prior: int = PRIOR_BARS,
) -> pd.DataFrame:
    """价格 vs DIF 的顶/底背离。"""
    work = _ensure_macd_kdj(df)
    low = numeric(work, "low")
    high = numeric(work, "high")
    dif = numeric(work, "dif")

    low_recent = low.rolling(recent, min_periods=recent).min()
    low_prior = low.shift(recent).rolling(prior, min_periods=prior).min()
    dif_low_recent = dif.rolling(recent, min_periods=recent).min()
    dif_low_prior = dif.shift(recent).rolling(prior, min_periods=prior).min()

    high_recent = high.rolling(recent, min_periods=recent).max()
    high_prior = high.shift(recent).rolling(prior, min_periods=prior).max()
    dif_high_recent = dif.rolling(recent, min_periods=recent).max()
    dif_high_prior = dif.shift(recent).rolling(prior, min_periods=prior).max()

    bottom = (low_recent < low_prior) & (dif_low_recent > dif_low_prior)
    top = (high_recent > high_prior) & (dif_high_recent < dif_high_prior)
    valid = low_prior.notna() & high_prior.notna() & dif_low_prior.notna() & dif_high_prior.notna()

    bottom = (bottom & valid).fillna(False).to_numpy()
    top = (top & valid).fillna(False).to_numpy()

    flag = np.select([bottom, top], [1, -1], default=0).astype("int64")
    label = np.select([bottom, top], ["底背离", "顶背离"], default="—")
    return with_columns(work, {"divergence": flag, "divergence_label": label})


def _bars_since(flags: pd.Series) -> np.ndarray:
    """每个位置距"最近一次 True"的根数（含当根，当天为 0；没出现过为 NEVER）。"""
    arr = flags.fillna(False).to_numpy(dtype=bool)
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype="int64")
    idx = np.flatnonzero(arr)
    if idx.size == 0:
        return np.full(n, NEVER, dtype="int64")
    pos = np.searchsorted(idx, np.arange(n), side="right") - 1
    out = np.full(n, NEVER, dtype="int64")
    hit = pos >= 0
    out[hit] = np.arange(n)[hit] - idx[pos[hit]]
    return out


def golden_cross(df: pd.DataFrame) -> pd.DataFrame:
    """距最近一次 MACD / KDJ 金叉的根数。"""
    work = _ensure_macd_kdj(df)
    dif = numeric(work, "dif")
    dea = numeric(work, "dea")
    k = numeric(work, "k")
    d = numeric(work, "d")

    macd_cross = (dif > dea) & (dif.shift(1) <= dea.shift(1))
    kdj_cross = (k > d) & (k.shift(1) <= d.shift(1))

    macd_days = _bars_since(macd_cross)
    kdj_days = _bars_since(kdj_cross)
    best = np.minimum(macd_days, kdj_days)

    label = np.full(len(work), "—", dtype=object)
    both = (macd_days <= FRESH_BARS) & (kdj_days <= FRESH_BARS)
    only_macd = (macd_days <= FRESH_BARS) & ~both
    only_kdj = (kdj_days <= FRESH_BARS) & ~both
    label[both] = "双金叉"
    label[only_macd] = "MACD金叉"
    label[only_kdj] = "KDJ金叉"

    return with_columns(
        work,
        {
            "macd_gold_days": macd_days,
            "kdj_gold_days": kdj_days,
            "golden_cross_days": best,
            "golden_cross_label": label,
        },
    )


@register("momentum_extra", "MACD/KDJ 衍生：顶底背离 + 距金叉根数", params={})
def _momentum_extra_indicator(df: pd.DataFrame, **params) -> pd.DataFrame:
    return golden_cross(divergence(df, **params))


__all__ = ["divergence", "golden_cross", "RECENT_BARS", "PRIOR_BARS", "FRESH_BARS", "NEVER"]
