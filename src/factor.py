# -*- coding: utf-8 -*-
"""
因子计算模块
  - 提供 FACTOR_REGISTRY 因子字典注册表（因子元数据，供上层计算逻辑参考）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import func, or_, update

from database import (
    StockFactor,
    StockDailyBasic,
    StockDividend,
    StockWeeklyIndicator,
    upsert_stock_factor,
    get_all_date,
    get_all_stocks,
    get_session,
    get_daily_basic_by_trade_date,
    get_weekly_by_trade_date,
    get_weekly_indicator_by_trade_date,
    get_fina_indicator_by_ann_date,
    get_cashflow_by_ann_date,
    get_balancesheet_by_ann_date,
    get_income_by_ann_date,
)

# ======================================================================
# 1. 截面归一化函数（纯计算，输入 Series -> 输出同索引 Series，值域 [-100,100]）
# ======================================================================

def rank_to_score(x: pd.Series, alpha: float = 0.0) -> pd.Series:
    """
    截面排名百分比映射到 [-100, 100]。

    将输入 Series 在同截面内按 rank(pct=True) 转化为百分比，再按对称截断区间
    [alpha, 1 - alpha] 重映射到 [0, 1]（超出截断区间的尾部被 clip 到 0/1，对应
    触达 -100/+100 极值），最后做线性映射 (pct * 2 - 1) * 100，使得分可触达
    [-100, 100] 极值。排名越高（值越大）得分越高；缺失值保持 NaN。

    alpha 控制尾部截断比例：下限 lo = pct.quantile(alpha)，上限 hi = pct.quantile(1 - alpha)；
    默认 alpha=0.0 对应原全量范围（lo=min、hi=max），不传则行为与旧实现一致。
    """
    pct = x.rank(pct=True, method="average")
    lo, hi = pct.quantile(alpha), pct.quantile(1 - alpha)
    if lo == hi:
        # 退化（有效值全相等 / 整组缺失）：仅对"有值行"给 0，缺失行保持 NaN，
        # 避免把整组（含无数据的股票）都填成 0.0 而凭空造出因子值。
        return pd.Series(0.0, index=x.index).where(x.notna())
    pct = ((pct - lo) / (hi - lo)).clip(0, 1)
    return (pct * 2 - 1) * 100


def tanh_to_score(x: pd.Series) -> pd.Series:
    """
    tanh 映射到 [-100, 100]。

    先对原始值做标准化（减均值除标准差，std 为 0 置 0），再经 tanh 压到 [-1, 1]，
    最后 *100 映射到 [-100, 100]。对极端值较鲁棒、过渡平滑。
    缺失值保持 NaN。
    """
    mean = x.mean()
    std = x.std(ddof=0)
    if std is None or std == 0 or pd.isna(std):
        scaled = pd.Series(0.0, index=x.index)
    else:
        scaled = (x - mean) / std
    return np.tanh(scaled) * 100


def robust_z_to_score(x: pd.Series, alpha: float = 0.01) -> pd.Series:
    """
    稳健 z-score（中位数/MAD 标准化）后按对称分位数**分别**重映射到 [-100, 100]。

    采用正负尾部各自独立缩放（正向用 hi、负向用 |lo|），而非取单侧最大绝对值做
    单边缩放，可避免对市值/资产/收入等右偏数据造成的左尾压缩问题（否则最高易达
    +100、最低只到约 -70），保证极端大/小值在两侧对称触达 ±100。

    alpha 控制尾部截断比例：下限 lo = z.quantile(alpha)，上限 hi = z.quantile(1 - alpha)，
    即对称截断区间 [alpha, 1 - alpha]；默认 alpha=0.01 对应原写死的 [1%, 99%]，不传则
    行为与旧实现一致。

    步骤：
      0. 先把 ±inf 置为 NaN（见下"防御性处理"）；
      1. med = x.median()，mad = (x - med).abs().median()；
      2. z = (x - med) / (1.4826 * mad)；mad 为 0（或整组缺失）时，
         "有值行"记为 0、缺失行保持 NaN（不做整组填充）；
      3. lo, hi = z.quantile(alpha), z.quantile(1 - alpha)；
      4. 正向 clip(0, hi)/hi*100，负向 clip(lo, 0)/(-lo)*100，二者相加。
    缺失值保持 NaN。

    防御性处理：输入中的 ±inf 会先被置为 NaN 再参与统计。否则当 ±inf 的占比达到
    alpha（默认 1%）时，`Series.quantile` 的线性插值会出现 (-inf) - (-inf) = NaN，
    使 lo/hi 为 NaN，进而触发下面的兜底分支把**整列置 0**（曾导致 size 因子值域由
    ±100 塌陷为 ±75）。置 NaN 后该行按缺失处理，不再污染分位数。
    """
    x = x.replace([np.inf, -np.inf], np.nan)
    med = x.median()
    mad = (x - med).abs().median()
    if mad == 0 or pd.isna(mad):
        # 退化（有效值全相等 / 整组缺失）：仅对"有值行"给 0，缺失行保持 NaN，
        # 否则整列全 NaN 时会把全市场股票都填成 0.0，凭空造出因子值。
        return pd.Series(0.0, index=x.index).where(x.notna())
    z = (x - med) / (1.4826 * mad)
    lo, hi = z.quantile(alpha), z.quantile(1 - alpha)
    if pd.isna(lo) or pd.isna(hi):
        return pd.Series(0.0, index=x.index).where(x.notna())
    hi = hi if hi != 0 else 1.0
    lo = lo if lo != 0 else -1.0
    pos = (z.clip(0, hi) / hi * 100).clip(0, 100)
    neg = (z.clip(lo, 0) / (-lo) * 100).clip(-100, 0)
    return pos + neg


# ======================================================================
# 2. 因子字典注册表
# ======================================================================

# 每个元素：(factor_name, factor_field, factor_type, factor_source)
# factor_type: 规模、估值、波动率、反转、盈利、成长、现金
# factor_field 为计算因子所需的对应底层数据表的列名；factor_source 为来源表。
FACTOR_REGISTRY = [
    # 规模因子
    ("总市值", "total_mv", "规模", "stock_daily_basic"),
    ("流通市值", "circ_mv", "规模", "stock_daily_basic"),
    ("总收入", "total_revenue", "规模", "stock_fina_indicator"),
    ("营业利润", "operate_profit", "规模", "stock_fina_indicator"),

    # 估值因子（来源 stock_daily_basic）
    ("股息率因子", "dv_ttm", "估值", "stock_daily_basic"),
    ("市盈率因子", "pe_ttm", "估值", "stock_daily_basic"),
    ("市净率因子", "pb", "估值", "stock_daily_basic"),
    ("市销率因子", "ps_ttm", "估值", "stock_daily_basic"),

    # 波动率因子（来源 stock_daily_basic / stock_weekly）
    ("周换手率因子", "turnover_rate_f", "波动率", "stock_daily_basic"),
    ("周涨跌幅因子", "pct_chg", "波动率", "stock_weekly"),
    ("周成交额因子", "amount", "波动率", "stock_weekly"),

    # 反转因子（来源 stock_weekly_indicator / stock_weekly）
    ("MACD深度(水下/水上)", "macd_bar", "反转", "stock_weekly_indicator"),
    ("CCI超卖", "cci", "反转", "stock_weekly_indicator"),

    # 盈利因子（来源 stock_fina_indicator）
    ("年化净资产收益率", "roe_yearly", "盈利", "stock_fina_indicator"),
    ("销售毛利率（单季度）", "q_gsprofit_margin", "盈利", "stock_fina_indicator"),
    ("销售净利率", "netprofit_margin", "盈利", "stock_fina_indicator"),
    ("总资产周转率", "assets_turn", "盈利", "stock_fina_indicator"),
    ("应付/应收款", "ap_to_ar", "盈利", "stock_fina_indicator"),

    # 成长因子（来源 stock_fina_indicator）
    ("总收入同比", "tr_yoy", "成长", "stock_fina_indicator"),
    ("营业利润同比", "op_yoy", "成长", "stock_fina_indicator"),
    ("经营现金净流量同比", "ocf_yoy", "成长", "stock_fina_indicator"),

    # 现金因子（来源 stock_fina_indicator）
    ("现金收入比", "salescash_to_or", "现金", "stock_fina_indicator"),
    ("净现金利润比", "opincome_of_ebt", "现金", "stock_fina_indicator"),
    ("带息债务/全部投入资本", "int_to_talcap", "现金", "stock_fina_indicator"),
]


# ======================================================================
# 3. 因子计算框架（仅搭骨架，暂不实现具体计算逻辑）
# ======================================================================
# 约定：
#   - 每个 cal_*_factor 接收截面 DataFrame（df: pd.DataFrame），返回 pd.Series（同索引）。
#   - 子函数内部应先基于底层字段（见 FACTOR_REGISTRY 的 factor_field / factor_source）
#     计算原始值，再调用截面归一化函数（rank_to_score / tanh_to_score /
#     robust_z_to_score，值域 [-100, 100]）得到最终分数。
#   - 框架阶段函数体以 ... 占位，后续逐项填充计算逻辑即可，不影响导入与聚合调用。

def cal_size_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """
    规模因子（自包含流程函数，逐交易周计算）。

    定位：size 仅作为**风险暴露**控制，不贡献选股收益。故采用单一、可解释的
    口径——近 4 周平均总市值的 log10 全市场稳健标准化；不引入营收/利润等
    经营体量，也不做行业中性化（绝对规模本身就是需要控制的暴露）。

    逐交易日截面计算并落库到 StockFactor.size：
      1. 取统一周频截面序列（get_all_date），按起止日期确定落库目标；
      2. 遍历截面，每个截面仅查询当日 total_mv，与内存中最近
         SIZE_MV_WEEKS(=4) 期一起按 ts_code 求算术平均（非正/缺失周不参与）；
      3. 对 4 周均值取 log10，全市场 robust_z_to_score(alpha=0.01)
         映射到 [-100, 100]，向下取整为 int 落库；
      4. 方向保持不变：分数越高 = 总市值越大。

    用 4 周均值而非单日值，可抑制单周停牌、异动或数据毛刺带来的分数跳动。
    前视偏差防护：窗口只含 td 及之前的截面；指定 start_date 做增量重算时，
    自动向前预热 SIZE_MV_WEEKS-1 期，保证第一个目标截面也用足 4 周数据。

    start_date / end_date 限定计算范围（如某周），默认 None 时为全量。
    """
    size_mv_weeks = 4

    # ---- 1. 周频截面序列 + 增量预热窗口 ----
    all_dates = sorted(get_all_date() or [])
    if not all_dates:
        return
    target_dates = [
        t for t in all_dates
        if (start_date is None or t >= start_date)
        and (end_date is None or t <= end_date)
    ]
    if not target_dates:
        return
    first_idx = all_dates.index(target_dates[0])
    warm_idx = max(0, first_idx - (size_mv_weeks - 1))
    loop_dates = [
        t for t in all_dates[warm_idx:]
        if end_date is None or t <= end_date
    ]
    target_set = set(target_dates)

    # ---- 2. 股票清单：ts_code -> (name, industry) ----
    stocks = get_all_stocks()
    stock_info = {
        s.ts_code: (s.name, s.industry if s.industry else "未知")
        for s in stocks
    }

    # 滚动窗口：每项为当周 [ts_code, total_mv]，仅保留最近 size_mv_weeks 期
    history: list[pd.DataFrame] = []

    for td in loop_dates:
        # ---- 3.1 当日市值截面（唯一一次 DB 查询，仅取 3 列）----
        mv_df = get_daily_basic_by_trade_date(
            trade_date=td, fields=["ts_code", "trade_date", "total_mv"]
        )
        if mv_df is None or mv_df.empty:
            continue
        cur = mv_df[["ts_code", "total_mv"]].copy()
        cur = cur[cur["ts_code"].isin(stock_info)]
        cur["total_mv"] = pd.to_numeric(cur["total_mv"], errors="coerce")
        # 非正值置 NaN：不参与均值，避免 0/负值把 4 周均值拉低
        cur["total_mv"] = cur["total_mv"].where(cur["total_mv"] > 0)
        cur = cur.drop_duplicates(subset=["ts_code"], keep="first")
        history.append(cur)
        history = history[-size_mv_weeks:]

        if td not in target_set:
            continue  # 预热期只滚动窗口，不落库

        # ---- 3.2 近 4 周（不足则按实际有效周数）平均总市值 ----
        stacked = pd.concat(history, ignore_index=True)
        mv_mean = stacked.groupby("ts_code", as_index=False)["total_mv"].mean()

        # ---- 3.3 log10 + 全市场稳健标准化 -> [-100, 100] ----
        with np.errstate(divide="ignore", invalid="ignore"):
            ln_mv = np.log10(mv_mean["total_mv"])
        score = robust_z_to_score(ln_mv, alpha=0.01)

        # ---- 3.4 向下取整为 int（对齐 StockFactor.size 的 Integer 类型）----
        size_int = score.apply(
            lambda v: int(np.floor(v)) if pd.notna(v) else None
        )

        # ---- 3.5 组装落库 DataFrame（用 .values 规避索引不对齐）----
        out_df = pd.DataFrame({
            "ts_code": mv_mean["ts_code"].values,
            "name": mv_mean["ts_code"].map(lambda c: stock_info[c][0]).values,
            "industry": mv_mean["ts_code"].map(lambda c: stock_info[c][1]).values,
            "trade_date": td,
            "size": size_int.values,
        })
        out_df = out_df[out_df["size"].notna()]
        if out_df.empty:
            continue
        out_df["size"] = out_df["size"].astype(int)
        upsert_stock_factor(out_df)
        print(
            f"[cal_size_factor] trade_date={td} 写入规模因子 {len(out_df)} 条 "
            f"(近{len(history)}周市值均值)"
        )


# ======================================================================
# 估值因子：无状态私有辅助（cal_val_dv_factor / cal_val_ebs_factor 共用）
# ======================================================================


def _val_window(start_date, end_date):
    """返回 (周频截面序列, 起止下标)；窗口内无有效截面时序列为 None。"""
    trade_date = get_all_date()
    if trade_date is not None and (
        len(trade_date) < 2 or trade_date != sorted(trade_date)
    ):
        trade_date = sorted(trade_date)
    if not trade_date:
        return None, 0, 0
    start_idx, end_idx = 0, len(trade_date) - 1
    if start_date is not None:
        start_idx = next(
            (i for i, t in enumerate(trade_date) if t >= start_date),
            len(trade_date),
        )
    if end_date is not None:
        end_idx = max(
            (i for i, t in enumerate(trade_date) if t <= end_date), default=-1
        )
    if start_idx >= len(trade_date) or start_idx > end_idx:
        return None, 0, 0
    return trade_date, start_idx, end_idx


def _val_stock_info():
    """ts_code -> (name, industry, list_date)。"""
    info = {}
    for s in get_all_stocks():
        ld = getattr(s, "list_date", None)
        info[s.ts_code] = (
            s.name,
            s.industry if s.industry else "未知",
            str(ld).replace("-", "") if ld is not None else "",
        )
    return info


def _val_pull(table, td_key, cs, size):
    """按 (截面日 -> ts_code 索引 Series) 映射当期向量；缺表返回全 NaN。"""
    m = table.get(td_key)
    if m is None:
        return np.full(size, np.nan)
    return pd.Series(cs).map(m).to_numpy(dtype=float)


def _val_rolling_pct(trade_date, stock_info, specs, weeks, min_periods):
    """
    一次性预加载周频截面估值字段并计算滚动百分位。

    specs: [(输出名, StockDailyBasic 源列名, 是否取倒数)]
    返回 {输出名: {截面日 YYYYMMDD: 以 ts_code 为索引的百分位 Series}}。
    窗口只含当前及历史截面，天然无前视；当期原值缺失显式置 NaN。
    """
    src_cols = sorted({src for _, src, _ in specs})
    frames = []
    with get_session() as session:
        for i in range(0, len(trade_date), 400):
            chunk = trade_date[i:i + 400]
            q = session.query(
                StockDailyBasic.ts_code, StockDailyBasic.trade_date,
                *[getattr(StockDailyBasic, c) for c in src_cols],
            ).filter(StockDailyBasic.trade_date.in_(chunk))
            frames.append(pd.read_sql(q.statement, session.bind))
    hist = (
        pd.concat(frames, ignore_index=True)
        if frames else
        pd.DataFrame(columns=["ts_code", "trade_date", *src_cols])
    )
    out = {name: {} for name, _, _ in specs}
    if hist.empty:
        return out
    hist = hist[hist["ts_code"].isin(stock_info)].copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        for name, src, inverse in specs:
            v = pd.to_numeric(hist[src], errors="coerce").to_numpy(dtype=float)
            hist[name] = np.where(v > 0, 1.0 / v, np.nan) if inverse else v
    hist = hist.sort_values(["ts_code", "trade_date"])
    grp = hist.groupby("ts_code", sort=False)
    for name, _, _ in specs:
        pct_col = f"_{name}_pct"
        hist[pct_col] = grp[name].transform(
            lambda s: s.rolling(weeks, min_periods=min_periods).rank(pct=True)
        )
        hist.loc[hist[name].isna(), pct_col] = np.nan
    for d, g in hist.groupby("trade_date"):
        gi = g.set_index("ts_code")
        for name, _, _ in specs:
            out[name][str(d)] = gi[f"_{name}_pct"]
    return out


def _val_to_int(values):
    """因子浮点分转入库整数（向下取整），缺失转 None。"""
    return np.array(
        [int(np.floor(v)) if np.isfinite(v) else None for v in values],
        dtype=object,
    )


def cal_val_dv_factor(
    start_date: str | None = None,
    end_date: str | None = None,
    return_df: bool = False,
) -> "pd.DataFrame | None":
    """
    股息率因子 val_dv（可独立运行/测试，逐周频截面计算并单独落库）。

    R1 股息率百分位：dv_ttm 过去 3 年（156 个周频截面、至少 104 个有效值）
      的滚动百分位，映射 (pct*2-1)*100 到 [-100,100]，权重 1。
    R2 静态股息率：当期 dv_ttm，全市场 robust_z_to_score(alpha=0.05)，权重 1。
    R3 行业内股息率：当期 dv_ttm 行业内（全部股票，含 0 值）
      robust_z_to_score(alpha=0.05)，权重 1。
    R4 分红稳定性：StockDividend 取 div_proc='实施'、ann_date<=td，按
      end_date 年份归属年度加总 cash_div_tax（同年多次分红合并）。
      Y 为截至截面日最近一个已公告年报（end_date 年末）的完整年度，
      取近三年 {Y-2, Y-1, Y} 两次同比：>+10% 有效增长(+1)、<-10% 有效
      下降(-1)、其余持平(0)。组合打分：
        两次增长 100；一次增长一次持平 60；两次持平 20；
        一次增长一次下滑 0；一次持平一次下滑 -20；两次下滑 -60；
        两年或三年未分红 -100（仅一年为 0 时，分母为 0 的该次同比
        记为有效下降，按分档处理而不直接 -100）。权重 1。
    合成：按权重加权平均、缺项按有效权重归一（全项有效即
      (R1+R2+R3+R4)/4），值域 [-100,100]。

    前视偏差：三年窗口只含当前及历史周频截面；分红仅用 ann_date<=td
    的记录；行业统计量取当日截面。

    参数:
        start_date / end_date : 限定写入/输出窗口，默认 None 为全量。
        return_df : True 时不落库，返回 ts_code/trade_date/industry/
          val_dv/val_dv_raw；False 时写入 StockFactor.val_dv。
    """
    DV_W = (1.0, 1.0, 1.0, 1.0)
    DV_ROLL_WEEKS = 156            # 过去三年 ≈ 3*52 个周频截面
    DV_ROLL_MIN_PERIODS = 104      # 窗口内至少约 2 年有效值
    DIV_GROWTH_THRESHOLD = 0.10    # 同比 ±10% 判定有效增长/下降
    SCORE_ALPHA = 0.05

    trade_date, start_idx, end_idx = _val_window(start_date, end_date)
    if trade_date is None:
        print("[cal_val_dv_factor] 窗口内无截面，跳过")
        return pd.DataFrame() if return_df else None
    stock_info = _val_stock_info()

    # ---- 预加载 A：分红「实施」记录（逐条保留，按 ann_date 排序做 PIT）----
    with get_session() as session:
        div_q = session.query(
            StockDividend.ts_code, StockDividend.end_date,
            StockDividend.ann_date, StockDividend.div_proc,
            StockDividend.cash_div_tax,
        )
        div_raw = pd.read_sql(div_q.statement, session.bind)
    if div_raw is None or div_raw.empty:
        div_raw = pd.DataFrame(
            columns=["ts_code", "end_date", "ann_date", "div_proc",
                     "cash_div_tax"]
        )
    div_raw = div_raw[
        div_raw["div_proc"].astype(str).str.strip() == "实施"
    ].copy()
    div_raw["ann_date"] = (
        div_raw["ann_date"].astype(str).str.replace("-", "", regex=False)
    )
    _valid = div_raw["ann_date"].map(
        lambda v: isinstance(v, str) and len(v) == 8 and v.isdigit()
    )
    div_raw = div_raw[_valid].copy()
    div_raw["year"] = (
        div_raw["end_date"].astype(str)
        .str.replace("-", "", regex=False).str[:4]
    )
    div_raw["is_annual"] = (
        div_raw["end_date"].astype(str)
        .str.replace("-", "", regex=False).str[-4:] == "1231"
    )
    div_raw["cash_div_tax"] = pd.to_numeric(
        div_raw["cash_div_tax"], errors="coerce"
    )
    div_raw = div_raw.dropna(subset=["cash_div_tax"])
    div_raw = div_raw.sort_values("ann_date")
    div_ann = div_raw["ann_date"].to_numpy(dtype=str)

    # ---- 预加载 B：dv_ttm 过去三年滚动百分位 ----
    dv_pct_by_date = _val_rolling_pct(
        trade_date, stock_info, [("dv", "dv_ttm", False)],
        DV_ROLL_WEEKS, DV_ROLL_MIN_PERIODS,
    )["dv"]

    print(
        f"[cal_val_dv_factor] 预加载：分红实施 {len(div_raw)} 条 / "
        f"dv_ttm 三年百分位截面 {len(dv_pct_by_date)} 期；截面窗口 "
        f"{trade_date[start_idx]}~{trade_date[end_idx]} "
        f"共 {end_idx - start_idx + 1} 期"
    )

    collected: list[pd.DataFrame] = []
    for cur_idx in range(start_idx, end_idx + 1):
        td = trade_date[cur_idx]
        td_str = str(td)
        val_df = get_daily_basic_by_trade_date(trade_date=td)
        if val_df is None or val_df.empty:
            continue
        val_df = val_df[val_df["ts_code"].isin(stock_info)].copy()
        if val_df.empty:
            continue
        if "dv_ttm" not in val_df.columns:
            val_df["dv_ttm"] = np.nan
        codes = val_df["ts_code"].to_numpy()
        n = len(val_df)
        val_df["name"] = [stock_info[c][0] for c in codes]
        val_df["industry"] = [stock_info[c][1] for c in codes]
        ind = val_df["industry"].to_numpy()
        dv = pd.to_numeric(val_df["dv_ttm"], errors="coerce")

        # ===== R1 股息率百分位 =====
        d1 = (_val_pull(dv_pct_by_date, td_str, codes, n) * 2 - 1) * 100.0

        # ===== R2 静态股息率（全市场）=====
        d2 = robust_z_to_score(dv, alpha=SCORE_ALPHA).to_numpy(dtype=float)

        # ===== R3 行业内股息率 =====
        d3 = pd.DataFrame({
            "industry": ind, "dv": dv.to_numpy(),
        }).groupby("industry")["dv"].transform(
            lambda s: robust_z_to_score(s, alpha=SCORE_ALPHA)
        ).to_numpy(dtype=float)

        # ===== R4 分红稳定性（按报表期 end_date 年度，近三年两次同比）=====
        # Y = 截至截面日最近已公告年报的年度（避免年初用尚未公告的当年）
        hi = np.searchsorted(div_ann, td_str, side="right")
        d_pit = div_raw.iloc[:hi]
        annual_years = d_pit.loc[d_pit["is_annual"], "year"]
        Y = int(annual_years.max()) if not annual_years.empty else int(td_str[:4]) - 1
        years = [str(Y - 2), str(Y - 1), str(Y)]
        d_win = d_pit[d_pit["year"].isin(years)]
        a = np.zeros((n, 3), dtype=float)
        if not d_win.empty:
            piv = d_win.pivot_table(
                index="ts_code", columns="year",
                values="cash_div_tax", aggfunc="sum",
            )
            for j, y in enumerate(years):
                if y in piv.columns:
                    a[:, j] = (
                        pd.Series(codes).map(piv[y]).fillna(0.0).to_numpy()
                    )
        a0, a1, a2 = a[:, 0], a[:, 1], a[:, 2]
        n_zero = (
            (a0 <= 0).astype(int) + (a1 <= 0).astype(int)
            + (a2 <= 0).astype(int)
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            # 上一年为 0（分母 0）时该次同比记为有效下降
            g1 = np.where(a0 > 0, a1 / a0 - 1.0, -1.0)
            g2 = np.where(a1 > 0, a2 / a1 - 1.0, -1.0)
        s1 = np.where(
            g1 > DIV_GROWTH_THRESHOLD, 1,
            np.where(g1 < -DIV_GROWTH_THRESHOLD, -1, 0),
        )
        s2 = np.where(
            g2 > DIV_GROWTH_THRESHOLD, 1,
            np.where(g2 < -DIV_GROWTH_THRESHOLD, -1, 0),
        )
        # (s1,s2) 编码 0..8，行优先：s=-1/0/1 -> 0/1/2
        pair = (s1 + 1) * 3 + (s2 + 1)
        d4 = np.array([
            -60.0,   # (-1,-1) 两次下滑
            -20.0,   # (-1, 0) 一次持平一次下滑
            0.0,     # (-1, 1) 一次增长一次下滑
            -20.0,   # ( 0,-1) 一次持平一次下滑
            20.0,    # ( 0, 0) 两次持平
            60.0,    # ( 0, 1) 一次有效增长一次持平
            0.0,     # ( 1,-1) 一次增长一次下滑
            60.0,    # ( 1, 0) 一次有效增长一次持平
            100.0,   # ( 1, 1) 连续两次增长
        ])[pair]
        d4 = np.where(n_zero >= 2, -100.0, d4)
        d4 = np.clip(d4, -100.0, 100.0)

        # ===== 合成：按权重加权平均，缺项按有效权重归一 =====
        num = np.zeros(n)
        den = np.zeros(n)
        for sc, w in zip((d1, d2, d3, d4), DV_W):
            valid = np.isfinite(sc)
            num += np.where(valid, np.nan_to_num(sc, nan=0.0) * w, 0.0)
            den += np.where(valid, w, 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            val_dv = np.where(den > 0, num / den, np.nan)
        val_dv = np.clip(val_dv, -100.0, 100.0)

        dv_int = _val_to_int(val_dv)
        if return_df:
            collected.append(pd.DataFrame({
                "ts_code": codes,
                "trade_date": td_str,
                "industry": val_df["industry"].to_numpy(),
                "val_dv": dv_int,
                "val_dv_raw": val_dv,
            }))
            continue

        out_df = pd.DataFrame({
            "ts_code": codes,
            "name": val_df["name"].to_numpy(),
            "industry": val_df["industry"].to_numpy(),
            "trade_date": td,
            "val_dv": dv_int,
        })
        out_df = out_df[out_df["val_dv"].notna()]
        if out_df.empty:
            continue
        upsert_stock_factor(out_df)
        print(
            f"[cal_val_dv_factor] trade_date={td} "
            f"写入 val_dv {len(out_df)} 条"
        )

    if return_df:
        cols = ["ts_code", "trade_date", "industry", "val_dv", "val_dv_raw"]
        if not collected:
            return pd.DataFrame(columns=cols)
        return pd.concat(collected, ignore_index=True)[cols]
    return None


def cal_val_ebs_factor(
    start_date: str | None = None,
    end_date: str | None = None,
    return_df: bool = False,
) -> "pd.DataFrame | None":
    """
    相对估值因子 val_ebs（可独立运行/测试，逐周频截面计算并单独落库）。

    R1/R2/R3 时序百分位：ep=1/pe_ttm、bp=1/pb、sp=1/ps_ttm（原值>0），
      过去 60 个周频截面的滚动百分位（至少 30 个有效值），
      映射 (pct*2-1)*100 到 [-100,100]。
    R4/R5/R6 行业中性化排名：ep/bp/sp 减去当日行业中位数后，在全市场做
      rank_to_score(alpha=0.05)（值越大分越高）。
    合成：[2*max(R1,R2,R3) + mid(R1,R2,R3) + max(R4,R5,R6)
           + 2*mid(R4,R5,R6)] / 6；max/mid 跳过 NaN，缺项按有效权重
      归一，全缺为 NaN，值域 [-100,100]。

    参数:
        start_date / end_date : 限定写入/输出窗口，默认 None 为全量。
        return_df : True 时不落库，返回 ts_code/trade_date/industry/
          val_ebs/val_ebs_raw；False 时写入 StockFactor.val_ebs。
    """
    EBS_ROLL_WEEKS = 60
    EBS_ROLL_MIN_PERIODS = 30
    SCORE_ALPHA = 0.05

    trade_date, start_idx, end_idx = _val_window(start_date, end_date)
    if trade_date is None:
        print("[cal_val_ebs_factor] 窗口内无截面，跳过")
        return pd.DataFrame() if return_df else None
    stock_info = _val_stock_info()

    pct_maps = _val_rolling_pct(
        trade_date, stock_info,
        [("ep", "pe_ttm", True), ("bp", "pb", True),
         ("sp", "ps_ttm", True)],
        EBS_ROLL_WEEKS, EBS_ROLL_MIN_PERIODS,
    )
    ep_by_date, bp_by_date, sp_by_date = (
        pct_maps["ep"], pct_maps["bp"], pct_maps["sp"]
    )
    print(
        f"[cal_val_ebs_factor] 预加载：ep/bp/sp 60 周百分位截面 "
        f"{len(ep_by_date)} 期；截面窗口 "
        f"{trade_date[start_idx]}~{trade_date[end_idx]} "
        f"共 {end_idx - start_idx + 1} 期"
    )

    collected: list[pd.DataFrame] = []
    for cur_idx in range(start_idx, end_idx + 1):
        td = trade_date[cur_idx]
        td_str = str(td)
        val_df = get_daily_basic_by_trade_date(trade_date=td)
        if val_df is None or val_df.empty:
            continue
        val_df = val_df[val_df["ts_code"].isin(stock_info)].copy()
        if val_df.empty:
            continue
        for col in ("pe_ttm", "pb", "ps_ttm"):
            if col not in val_df.columns:
                val_df[col] = np.nan
        codes = val_df["ts_code"].to_numpy()
        n = len(val_df)
        val_df["name"] = [stock_info[c][0] for c in codes]
        val_df["industry"] = [stock_info[c][1] for c in codes]
        ind = val_df["industry"].to_numpy()

        # ===== R1/R2/R3 的 60 周时序百分位 =====
        e1 = (_val_pull(ep_by_date, td_str, codes, n) * 2 - 1) * 100.0
        e2 = (_val_pull(bp_by_date, td_str, codes, n) * 2 - 1) * 100.0
        e3 = (_val_pull(sp_by_date, td_str, codes, n) * 2 - 1) * 100.0

        # ===== R4/R5/R6 行业中性化后全市场排名 =====
        pe = pd.to_numeric(val_df["pe_ttm"], errors="coerce")
        pb_v = pd.to_numeric(val_df["pb"], errors="coerce")
        ps_v = pd.to_numeric(val_df["ps_ttm"], errors="coerce")
        with np.errstate(divide="ignore", invalid="ignore"):
            ep_v = np.where(pe > 0, 1.0 / pe, np.nan)
            bp_v = np.where(pb_v > 0, 1.0 / pb_v, np.nan)
            sp_v = np.where(ps_v > 0, 1.0 / ps_v, np.nan)
        neutral = pd.DataFrame({
            "industry": ind, "ep": ep_v, "bp": bp_v, "sp": sp_v,
        })
        for _col in ("ep", "bp", "sp"):
            neutral[_col] = (
                neutral[_col]
                - neutral.groupby("industry")[_col].transform("median")
            )
        e4 = rank_to_score(
            neutral["ep"], alpha=SCORE_ALPHA
        ).to_numpy(dtype=float)
        e5 = rank_to_score(
            neutral["bp"], alpha=SCORE_ALPHA
        ).to_numpy(dtype=float)
        e6 = rank_to_score(
            neutral["sp"], alpha=SCORE_ALPHA
        ).to_numpy(dtype=float)

        # ===== 合成 =====
        g1_df = pd.DataFrame({"a": e1, "b": e2, "c": e3})
        g2_df = pd.DataFrame({"a": e4, "b": e5, "c": e6})
        a_max = g1_df.max(axis=1).to_numpy(dtype=float)
        a_mid = g1_df.median(axis=1).to_numpy(dtype=float)
        b_max = g2_df.max(axis=1).to_numpy(dtype=float)
        b_mid = g2_df.median(axis=1).to_numpy(dtype=float)
        num = np.zeros(n)
        den = np.zeros(n)
        for sc, w in ((a_max, 2.0), (a_mid, 1.0),
                      (b_max, 1.0), (b_mid, 2.0)):
            valid = np.isfinite(sc)
            num += np.where(valid, np.nan_to_num(sc, nan=0.0) * w, 0.0)
            den += np.where(valid, w, 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            val_ebs = np.where(den > 0, num / den, np.nan)
        val_ebs = np.clip(val_ebs, -100.0, 100.0)

        ebs_int = _val_to_int(val_ebs)
        if return_df:
            collected.append(pd.DataFrame({
                "ts_code": codes,
                "trade_date": td_str,
                "industry": val_df["industry"].to_numpy(),
                "val_ebs": ebs_int,
                "val_ebs_raw": val_ebs,
            }))
            continue

        out_df = pd.DataFrame({
            "ts_code": codes,
            "name": val_df["name"].to_numpy(),
            "industry": val_df["industry"].to_numpy(),
            "trade_date": td,
            "val_ebs": ebs_int,
        })
        out_df = out_df[out_df["val_ebs"].notna()]
        if out_df.empty:
            continue
        upsert_stock_factor(out_df)
        print(
            f"[cal_val_ebs_factor] trade_date={td} "
            f"写入 val_ebs {len(out_df)} 条"
        )

    if return_df:
        cols = ["ts_code", "trade_date", "industry", "val_ebs", "val_ebs_raw"]
        if not collected:
            return pd.DataFrame(columns=cols)
        return pd.concat(collected, ignore_index=True)[cols]
    return None


# ---- 波动率因子参数 ----
VOL_TURNOVER_WEEKS = 12      # 长期日均换手率滚动窗口（turnover_12w）
VOL_RETURN_WEEKS = 4         # 累计涨跌幅窗口（ret4_cum）
VOL_LOOKBACK_WEEKS = 12      # 取数窗口向前延展周数（覆盖 12 周滚动换手率与 4 周累计涨跌幅）
VOL_MIN_WEEK_DAYS = 3        # 周内最少有效交易日数，不足则该周换手率子项置 NaN（停牌降权）
VOL_SCORE_ALPHA = 0.01       # robust_z_to_score 尾部截断比例


def cal_vol_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """
    波动率因子（自包含流程函数，按周频窗口计算）。

    逐周频截面计算波动率因子并落库到 StockFactor.vol：
      1. 获取全市场「完整」交易日序列（已周频对齐，不裁剪），并在其上定位写入窗口
         [start_idx, end_idx]；窗口序号 _wk 与逐截面循环索引均锚定该完整序列，
         以保证 searchsorted 窗口编号与循环下标严格对齐；
      2. 获取全部股票清单（代码 / 名称 / 行业）；
      3. 取数窗口向前延展 VOL_LOOKBACK_WEEKS 周（补齐 12 周日均换手率与 4 周累计涨跌幅所需的前序窗口），
         一次区间取数：
         - StockDailyBasic 换手率 turnover_rate_f（日频）；
         - StockWeekly 周频涨跌幅 pct_chg；
      4. 用 searchsorted 预计算每个 (上一截面, 本截面] 窗口的**日均换手率**（按实际交易日
         求 mean，并统计有效交易日数）；补齐「窗口×股票」完整网格，
         turnover_12w 按股票滚动 12 窗口、turnover_4w 滚动 4 窗口——缺失窗口显式 NaN，
         避免停牌缺口被 rolling 误当连续周；首个截面因无前序数据跳过；
      5. 逐截面遍历，将股票横向比较、归一化后加权合成波动率因子（三项等权）：
         - 12 周日均换手率 turnover_12w：含当周连续 12 个窗口的日均换手率均值，
           有效交易日数不足 VOL_MIN_WEEK_DAYS 的周置 NaN（停牌降权）；
           全市场 robust_z_to_score(VOL_SCORE_ALPHA) 反向（低换手高分）；
         - 4 周日均换手率 turnover_4w：含当周连续 4 个窗口的日均换手率均值，
           全市场 robust_z_to_score(VOL_SCORE_ALPHA) 反向（低换手高分）；
         - 4 周累计涨跌幅 |ret4_cum|：按周频 pct_chg 连续 4 周累加（停牌缺口置 NaN），
           取绝对值后全市场 robust_z_to_score(VOL_SCORE_ALPHA) 反向（低波高分）；
         - 三项统一使用 robust_z_to_score(VOL_SCORE_ALPHA) 反向；
         - 权重 turnover_12w:1 / turnover_4w:1 / pct_chg4:1（总和3，缺项按有效权重归一），
           结果向下取整为 int 落库。
    start_date / end_date 限定「写入/输出」窗口（如某周），默认 None 时为全量；
    取数窗口会向前延展 VOL_LOOKBACK_WEEKS 周用于喂历史窗口，延展周仅参与计算、不落库。
    """
    # ---- 1. 交易日序列（升序，已周频对齐）----
    # 保留「完整」截面序列，不裁剪：searchsorted 生成的窗口序号 _wk 与逐截面循环索引
    # 必须锚定同一份序列，否则滚动窗口会与循环下标错位。
    trade_date = get_all_date()
    if trade_date is not None and (
        len(trade_date) < 2 or trade_date != sorted(trade_date)
    ):
        trade_date = sorted(trade_date)
    if not trade_date:
        return

    # 写入窗口 [start_idx, end_idx]：start_date / end_date 缺省时分别取首 / 末截面
    start_idx = 0
    end_idx = len(trade_date) - 1
    if start_date is not None:
        start_idx = next(
            (i for i, t in enumerate(trade_date) if t >= start_date),
            len(trade_date),
        )
    if end_date is not None:
        end_idx = max(
            (i for i, t in enumerate(trade_date) if t <= end_date),
            default=len(trade_date) - 1,
        )
    if start_idx >= len(trade_date) or start_idx > end_idx:
        print(
            f"[cal_vol_factor] 窗口内无截面（start={start_date}, "
            f"end={end_date}），跳过"
        )
        return

    # 取数窗口向前延展 VOL_LOOKBACK_WEEKS 周：保证写入窗口首个截面的 turnover_12w
    # （需向前 12 个周窗口）、turnover_4w（4 周）与 ret4_cum（4 周）均有前序数据。
    lookback_idx = max(0, start_idx - VOL_LOOKBACK_WEEKS)
    q_start = trade_date[lookback_idx - 1] if lookback_idx > 0 else trade_date[0]
    q_end = trade_date[end_idx]

    # ---- 2. 股票清单：ts_code -> (name, industry) ----
    stocks = get_all_stocks()
    stock_info = {
        s.ts_code: (s.name, s.industry if s.industry else "未知")
        for s in stocks
    }

    # 3.1 日频换手率（用于周换乘累计）
    daily_turnover = get_daily_basic_by_trade_date(
        start_date=q_start, end_date=q_end,
        fields=["ts_code", "trade_date", "turnover_rate_f"],
    )
    if daily_turnover is not None and not daily_turnover.empty:
        if "turnover_rate_f" not in daily_turnover.columns:
            daily_turnover["turnover_rate_f"] = np.nan
        daily_turnover = daily_turnover[
            daily_turnover["ts_code"].isin(stock_info)
        ].copy()
    else:
        daily_turnover = pd.DataFrame(
            columns=["ts_code", "trade_date", "turnover_rate_f"]
        )

    # 3.2 周频涨跌幅（4 周累计口径由 pct_chg 预计算）
    weekly = get_weekly_by_trade_date(
        start_date=q_start, end_date=q_end,
        fields=["ts_code", "trade_date", "pct_chg"],
    )
    if weekly is not None and not weekly.empty:
        if "pct_chg" not in weekly.columns:
            weekly["pct_chg"] = np.nan
        weekly = weekly[weekly["ts_code"].isin(stock_info)].copy()
    else:
        weekly = pd.DataFrame(
            columns=["ts_code", "trade_date", "pct_chg"]
        )

    # ---- 4. 预计算各 (上一截面, 本截面] 窗口的日均换手率 ----
    # 把每个日频交易日映射到其所属窗口序号 i（满足 td_{i-1} < d <= td_i），
    # i 从 1 起算（i==0 表示早于首个截面，丢弃）；按实际交易日数求 mean。
    # "YYYYMMDD" 为定长零填充字符串，字典序 == 时间序，可直接用 searchsorted。
    turnover_12w_map: dict[tuple, float] = {}
    turnover_4w_map: dict[tuple, float] = {}
    if not daily_turnover.empty:
        td_arr = np.asarray(trade_date, dtype=object)
        d_dates = daily_turnover["trade_date"].values.astype(object)
        # side="left"：d == td[k] 或 td[k-1] < d < td[k] 均落到窗口 k；
        # d < td[0] 落到 0（丢弃）。即窗口 i 含 (td_{i-1}, td_i]。
        win_idx = np.searchsorted(td_arr, d_dates, side="left")
        dt = daily_turnover.copy()
        dt["_wk"] = win_idx
        dt = dt[dt["_wk"] >= 1]  # 丢弃早于首个截面的样本
        if not dt.empty:
            # 按 (窗口, 股票) 聚合：日均换手率 + 有效交易日数（count 自动跳过 NaN）
            agg = (
                dt.groupby(["_wk", "ts_code"])["turnover_rate_f"]
                .agg(turnover_mean="mean", trade_days="count")
                .reset_index()
            )
            # 补齐「窗口 × 股票」完整网格：缺失窗口的 turnover_mean / trade_days 为 NaN。
            # 关键：rolling 只在连续存在的行上滑动，不补齐则停牌缺口会被误当连续周。
            wk_min = max(1, lookback_idx)
            grid = pd.MultiIndex.from_product(
                [np.arange(wk_min, end_idx + 1), sorted(stock_info)],
                names=["_wk", "ts_code"],
            )
            g = (
                agg.set_index(["_wk", "ts_code"])
                .reindex(grid)
                .reset_index()
                .sort_values(["ts_code", "_wk"])
                .reset_index(drop=True)
            )
            # 停牌降权：周内有效交易日不足阈值者置 NaN（合成时按缺项跳过）
            g.loc[g["trade_days"] < VOL_MIN_WEEK_DAYS, "turnover_mean"] = np.nan
            # 12 周日均换手率：滚动 12 窗口求均值；窗口内有 NaN 则结果为 NaN
            g["turnover_12w"] = g.groupby("ts_code")["turnover_mean"].transform(
                lambda s: s.rolling(
                    VOL_TURNOVER_WEEKS, min_periods=VOL_TURNOVER_WEEKS
                ).mean()
            )
            # 4 周日均换手率：滚动 4 窗口求均值；窗口内有 NaN 则结果为 NaN
            g["turnover_4w"] = g.groupby("ts_code")["turnover_mean"].transform(
                lambda s: s.rolling(4, min_periods=4).mean()
            )
            turnover_12w_map = {
                (int(w), c): float(v)
                for w, c, v in zip(g["_wk"], g["ts_code"], g["turnover_12w"])
                if pd.notna(v)
            }
            turnover_4w_map = {
                (int(w), c): float(v)
                for w, c, v in zip(g["_wk"], g["ts_code"], g["turnover_4w"])
                if pd.notna(v)
            }

    # 按截面日预分组：循环内 O(1) 取值，避免每截面全表扫描
    weekly_by_date = {str(d): g for d, g in weekly.groupby("trade_date")}

    # ---- 4b. 4 周累计涨跌幅（停牌缺口置 NaN，避免 rolling 误当连续周）----
    ret4_map: dict[tuple, float] = {}
    if not weekly.empty:
        w = weekly[["ts_code", "trade_date", "pct_chg"]].copy()
        w["pct_chg"] = pd.to_numeric(w["pct_chg"], errors="coerce")
        w = w.drop_duplicates(subset=["ts_code", "trade_date"], keep="first")
        w = w.sort_values(["ts_code", "trade_date"])
        td_index = {d: i for i, d in enumerate(trade_date)}
        cur_idx = w["trade_date"].map(td_index)
        prev_idx = w.groupby("ts_code")["trade_date"].shift(1).map(td_index)
        adjacent = cur_idx.notna() & prev_idx.notna() & (cur_idx == prev_idx + 1)
        is_first = prev_idx.isna()
        w["_pct_adj"] = w["pct_chg"].where(adjacent | is_first, np.nan)
        w["ret4_cum"] = w.groupby("ts_code")["_pct_adj"].transform(
            lambda s: s.rolling(
                VOL_RETURN_WEEKS, min_periods=VOL_RETURN_WEEKS
            ).sum()
        )
        ret4_map = {
            (str(d), c): float(v)
            for d, c, v in zip(w["trade_date"], w["ts_code"], w["ret4_cum"])
            if pd.notna(v)
        }

    # ---- 5. 逐截面遍历 ----
    # 权重（三项等权）：对应 score_cols 中的权重键
    weights = {
        "turnover_12w": 1,
        "turnover_4w": 1,
        "pct_chg4": 1,
    }
    # 从 lookback_idx 起遍历（喂满滚动窗口），但仅对 i >= start_idx 的截面落库
    for i in range(lookback_idx, end_idx + 1):
        td = trade_date[i]
        if i == 0:
            # 首个截面：左开区间 (prev_td, td] 无前序数据，跳过不落库
            continue
        if i < start_idx:
            # 写库守卫：延展周（warm-up）仅用于补齐滚动窗口，不落库
            continue

        # 5.1 当周周频截面（基准样本，预分组 O(1) 取值）
        wk = weekly_by_date.get(str(td))
        if wk is None or wk.empty:
            continue
        wk = wk[wk["ts_code"].isin(stock_info)].copy()
        if wk.empty:
            continue

        # 5.2 名称 / 行业 / 板块
        wk["name"] = wk["ts_code"].map(lambda c: stock_info[c][0])
        wk["industry"] = wk["ts_code"].map(lambda c: stock_info[c][1])

        # 5.3 12 周日均换手率：左连接滚动 12 窗口均值（含缺口则 NaN）
        wk["turnover_12w"] = wk["ts_code"].map(
            lambda c: turnover_12w_map.get((i, c), np.nan)
        )
        # 5.3b 4 周日均换手率：左连接滚动 4 窗口均值（含缺口则 NaN）
        wk["turnover_4w"] = wk["ts_code"].map(
            lambda c: turnover_4w_map.get((i, c), np.nan)
        )

        # 5.4 4 周累计涨跌幅取绝对值（停牌缺口按 NaN 处理）
        wk["pct_chg4_abs"] = wk["ts_code"].map(
            lambda c: abs(ret4_map.get((str(td), c), np.nan))
        )

        # ---- 5.6 三子因子统一归一化（含 NaN 还原与方向）----
        # 三个子项统一使用 robust_z_to_score(alpha=VOL_SCORE_ALPHA) 后反向
        # （低换手 / 低波 高分，×-1）。
        # 12 周日均换手率：全市场（低换手 -> 高分，反向）
        wk["turnover_12w_score"] = (
            robust_z_to_score(wk["turnover_12w"], alpha=VOL_SCORE_ALPHA) * -1
        )
        wk["turnover_12w_score"] = wk["turnover_12w_score"].where(
            wk["turnover_12w"].notna()
        )

        # 4 周日均换手率：全市场（低换手 -> 高分，反向）
        wk["turnover_4w_score"] = (
            robust_z_to_score(wk["turnover_4w"], alpha=VOL_SCORE_ALPHA) * -1
        )
        wk["turnover_4w_score"] = wk["turnover_4w_score"].where(
            wk["turnover_4w"].notna()
        )

        # 4 周累计涨跌幅绝对值：全市场（低波高分，反向）
        wk["pct_chg4_score"] = (
            robust_z_to_score(wk["pct_chg4_abs"], alpha=VOL_SCORE_ALPHA) * -1
        )
        wk["pct_chg4_score"] = wk["pct_chg4_score"].where(
            wk["pct_chg4_abs"].notna()
        )

        # ---- 5.7 等权合成（缺项按有效权重归一）----
        # score_cols：分数列 -> 权重键（与 size / valuation 等因子结构一致）
        # 方向已在 5.6 归一化时乘入，此处仅按权重加权。
        score_cols = {
            "turnover_12w_score": "turnover_12w",
            "turnover_4w_score": "turnover_4w",
            "pct_chg4_score": "pct_chg4",
        }
        numerator = pd.Series(0.0, index=wk.index)
        denom = pd.Series(0.0, index=wk.index)
        for sc, base in score_cols.items():
            w = weights[base]
            valid = wk[sc].notna()
            numerator = numerator + np.where(valid, wk[sc] * w, 0.0)
            denom = denom + np.where(valid, w, 0.0)

        with np.errstate(divide="ignore", invalid="ignore"):
            vol_raw = np.where(denom > 0, numerator / denom, np.nan)
        wk["vol_raw"] = vol_raw

        # 向下取整为 int（对齐 StockFactor.vol 的 Integer 类型）
        wk["vol_int"] = wk["vol_raw"].apply(
            lambda v: int(np.floor(v)) if pd.notna(v) else None
        )

        # ---- 5.8 组装落库 DataFrame（列名 vol）----
        out_df = pd.DataFrame(
            {
                "ts_code": wk["ts_code"],
                "name": wk["name"],
                "industry": wk["industry"],
                "trade_date": td,
                "vol": wk["vol_int"],
            }
        )
        out_df = out_df[out_df["vol"].notna()]
        # 确保 vol 为 python int（非 numpy int / float），避免 ORM 类型不匹配
        out_df["vol"] = out_df["vol"].astype(int)

        if out_df.empty:
            continue
        upsert_stock_factor(out_df)
        print(
            f"[cal_vol_factor] trade_date={td} 写入波动率因子 "
            f"{len(out_df)} 条"
        )


# ---- 反转因子 rvs 取数参数 ----
REV_LOOKBACK_WEEKS = 60     # 取数窗口向前延展周数（喂 rolling 窗口与 streak 状态）
REV_VOL_RATIO_WEEKS = 20    # 量能基准：20 周均量
REV_VOL_RATIO_MIN = 10      # 20 周均量最少有效周
REV_RET4_WEEKS = 4          # 累计涨跌幅 / 放量观察窗口（周）
REV_RET4_MIN = 3            # 窗口内最少有效周

# ---- 合成反转因子 rvs 参数 ----
# 四子项：R1 周K MACD 柱 / R2 周K CCI / R3 4周累计涨跌幅 / R4 量能确认。
RVS_ALPHA = 0.05             # 四子项统一 robust_z_to_score 尾部截断比例
RVS_W = (1.0, 1.0, 1.5, 1.0)  # R1 / R2 / R3 / R4 权重（总和 4.5）
RVS_K = 4                    # streak 连续同向周数阈值（K 周封顶 persist=1）
RVS_GATE_Q = 0.80            # streak 激活阈值：当日截面各子项 |原始分| 的 80 分位数
RVS_CCI_CLIP = 200.0         # CCI 双截尾区间：外部实证显示 <-200 与 >+200 均为负超额
RVS_CCI_FULL = 150.0         # CCI 穿透满分区（|CCI| 达 150）
RVS_CCI_OVERSOLD = -100.0    # 超卖阈值（"离开超卖"判定）
RVS_CCI_REBOUND = 20.0       # 离开超卖加分（叠加到 R2 原始分后 clip 到 ±100）
RVS_MACD_PIERCE_Z = 2.0      # MACD 穿透满分区：|-macd_bar 稳健 z| 达 2 倍
RVS_RET4_SCALE = 20.0        # R4 累计收益缩放（百分点，|ret4_cum| 达 20 视为满方向）


def _rvs_robust_z(x: pd.Series) -> pd.Series:
    """未截断的稳健 z-score（与 robust_z_to_score 同口径，但不截尾、不映射 ±100）。

    仅用于 R1 的穿透门控：|z| 达 RVS_MACD_PIERCE_Z 视为满穿透。
    ±inf 先置 NaN；MAD 为 0（或整组缺失）时"有值行"返回 0、缺失行保持 NaN。
    """
    x = x.replace([np.inf, -np.inf], np.nan)
    med = x.median()
    mad = (x - med).abs().median()
    if mad == 0 or pd.isna(mad):
        return pd.Series(0.0, index=x.index).where(x.notna())
    return (x - med) / (1.4826 * mad)


def _rvs_prepare(start_date, end_date):
    """反转因子共用取数：交易日 / 股票清单 / 区间行情 / 派生字段预计算。

    一次性加载并预计算：
      - 周频技术指标 macd_bar / cci（供 R1 / R2 直接打分）；
      - 周频行情 close / pct_chg / vol；
      - cci_prev：上期 CCI（仅相邻周有效，供 R2 的"离开超卖"判定）；
      - ret4_cum：连续 4 周累计涨跌幅（停牌缺口置 NaN）；
      - vol_ratio：当周成交量 / 前 20 周均量（shift(1) 避免自入基准）；
      - vol_up_4w_count：连续 4 周中 vol_ratio > 1 的周数。

    返回 (trade_date, stock_info, start_idx, end_idx, ind)。
    取数向前扩 REV_LOOKBACK_WEEKS 周，用于 streak 种子与滚动窗口。
    """
    trade_date = get_all_date()
    if trade_date is not None and (
        len(trade_date) < 2 or trade_date != sorted(trade_date)
    ):
        trade_date = sorted(trade_date)
    if not trade_date:
        return [], {}, 0, -1, pd.DataFrame()

    start_idx = 0
    end_idx = len(trade_date) - 1
    if start_date is not None:
        start_idx = next(
            (i for i, t in enumerate(trade_date) if t >= start_date),
            len(trade_date),
        )
    if end_date is not None:
        end_idx = max(
            (i for i, t in enumerate(trade_date) if t <= end_date),
            default=len(trade_date) - 1,
        )

    stocks = get_all_stocks()
    stock_info = {
        s.ts_code: (s.name, s.industry if s.industry else "未知")
        for s in stocks
    }

    lookback_start = max(0, start_idx - REV_LOOKBACK_WEEKS)
    q_start = trade_date[lookback_start]
    q_end = trade_date[end_idx]

    # ---- 1) 周频技术指标（仅保留 rvs 使用的 MACD 柱 / CCI）----
    ind = get_weekly_indicator_by_trade_date(
        start_date=q_start, end_date=q_end,
        fields=["ts_code", "trade_date", "macd_bar", "cci"],
    )
    ind_cols = ["ts_code", "trade_date", "macd_bar", "cci"]
    if ind is not None and not ind.empty:
        for col in ind_cols[2:]:
            if col not in ind.columns:
                ind[col] = np.nan
        ind = ind[ind["ts_code"].isin(stock_info)].copy()
    else:
        ind = pd.DataFrame(columns=ind_cols)

    # ---- 2) 周频行情（close / pct_chg / vol）----
    wk = get_weekly_by_trade_date(
        start_date=q_start, end_date=q_end,
        fields=["ts_code", "trade_date", "close", "pct_chg", "vol"],
    )
    if wk is not None and not wk.empty:
        for col in ("close", "pct_chg", "vol"):
            if col not in wk.columns:
                wk[col] = np.nan
        wk = wk[wk["ts_code"].isin(stock_info)].copy()
    else:
        wk = pd.DataFrame(columns=["ts_code", "trade_date", "close",
                                   "pct_chg", "vol"])
    if not ind.empty and not wk.empty:
        ind = ind.merge(
            wk[["ts_code", "trade_date", "close", "pct_chg", "vol"]],
            on=["ts_code", "trade_date"], how="left",
        )
    else:
        for col in ("close", "pct_chg", "vol"):
            if col not in ind.columns:
                ind[col] = np.nan

    # ---- 3) 邻接性检查 + 派生字段预计算 ----
    if not ind.empty:
        ind = ind.sort_values(["ts_code", "trade_date"]).reset_index(drop=True)
        td_index = {d: i for i, d in enumerate(trade_date)}
        cur_idx = ind["trade_date"].map(td_index)
        prev_date = ind.groupby("ts_code")["trade_date"].shift(1)
        prev_idx = prev_date.map(td_index)
        adjacent = cur_idx.notna() & prev_idx.notna() & (cur_idx == prev_idx + 1)
        is_first = prev_idx.isna()

        # CCI 上期值（仅相邻周有效）：供 R2 的"离开超卖"判定
        prev_cci = ind.groupby("ts_code")["cci"].shift(1)
        ind["cci_prev"] = prev_cci.where(adjacent)

        # 4 周累计涨跌幅：停牌缺口置 NaN，避免 rolling 误当连续周
        ind["_pct_adj"] = ind["pct_chg"].where(adjacent | is_first, np.nan)
        ind["ret4_cum"] = ind.groupby("ts_code")["_pct_adj"].transform(
            lambda s: s.rolling(REV_RET4_WEEKS, min_periods=REV_RET4_MIN).sum()
        )

        # 当周量能比：vol / 前 20 周均量
        vol_ma = ind.groupby("ts_code")["vol"].transform(
            lambda s: s.rolling(REV_VOL_RATIO_WEEKS,
                                min_periods=REV_VOL_RATIO_MIN).mean().shift(1)
        )
        ind["vol_ratio"] = ind["vol"] / vol_ma.where(vol_ma > 0)

        # 连续 4 周中放量（vol_ratio > 1）的周数
        ind["_vol_up"] = pd.Series(
            np.where(ind["vol_ratio"].notna(),
                     (ind["vol_ratio"] > 1.0).astype(float), np.nan),
            index=ind.index,
        ).where(adjacent | is_first, np.nan)
        ind["vol_up_4w_count"] = ind.groupby("ts_code")["_vol_up"].transform(
            lambda s: s.rolling(REV_RET4_WEEKS, min_periods=REV_RET4_MIN).sum()
        )
        ind.drop(columns=["_pct_adj", "_vol_up"], inplace=True)
    else:
        for col in ("cci_prev", "ret4_cum", "vol_ratio",
                    "vol_up_4w_count"):
            ind[col] = np.nan

    print(
        f"[_rvs_prepare] 截面 {len(trade_date)} 期，股票 {len(stock_info)} 只，"
        f"周频记录 {len(ind)} 条"
    )
    return trade_date, stock_info, start_idx, end_idx, ind


def _rvs_upsert(sub, td, factor_col, func_name, score, stock_info):
    """反转因子共用落库：构造输出 DataFrame、取整、幂等写入并打印日志。"""
    s = pd.Series(np.asarray(score, dtype=float), index=sub.index).clip(-100, 100)
    codes = sub["ts_code"].values
    out_df = pd.DataFrame({
        "ts_code": codes,
        "name": [stock_info[c][0] for c in codes],
        "industry": [stock_info[c][1] for c in codes],
        "trade_date": td,
        factor_col: [int(round(v)) if pd.notna(v) else None for v in s],
    })
    out_df = out_df[out_df[factor_col].notna()]
    if out_df.empty:
        return
    out_df[factor_col] = out_df[factor_col].astype(int)
    upsert_stock_factor(out_df)
    print(
        f"[{func_name}] trade_date={td} 写入 {factor_col} 因子 {len(out_df)} 条"
    )


def _rvs_dual_gate(raw, pierce, codes, key, streak_state, streak_sign):
    """合成反转因子的"持续性 OR 穿透"双门控，返回门控后分数。

    参数：
      raw: 子项原始分（已归一化到 [-100,100]，方向已乘入）；
      pierce: 穿透门控强度 [0,1]，由调用方按子项口径给出；
      codes: 当截面的 ts_code 数组（与 raw 对齐）；
      key: streak 状态字典的子项键（"macd" / "cci"）；
      streak_state / streak_sign: 调用方持有的跨截面状态字典。

    规则：
      - 持续性：激活阈值取**当日截面该子项 |原始分| 的 RVS_GATE_Q 分位数**
        （各子项各自计算，避免统一绝对阈值对不同量纲子项不等价）；
        判断用 |原始分| >= thr **含边界**：因为 robust_z_to_score 会把尾部
        clip 到 ±100，分位数常恰好落在 100 上，若用严格大于会导致几乎无人激活、
        持续性门控整体失效。thr <= 0（截面全为 0）时不激活，避免全市场误触发；
        符号与前次相同则 st+1，否则重置为 1；未激活则 st=0；
        t = min(st / RVS_K, 1)，persist = t²(3−2t)；
      - 穿透：pierce ∈ [0,1]，NaN/±inf 按 0 处理；
      - gate = max(persist, pierce)，门控后分数 = raw × gate（保留符号与 NaN）。

    streak 状态由调用方从取数窗口首个截面起逐截面维护；因 RVS_K=4 且
    预热窗口 REV_LOOKBACK_WEEKS=60 远超 4 周，增量重算与全量重算在落库
    窗口内的状态必然收敛一致。
    """
    raw = np.asarray(raw, dtype=float)
    valid_abs = np.abs(raw[np.isfinite(raw)])
    thr = float(np.quantile(valid_abs, RVS_GATE_Q)) if valid_abs.size else np.nan
    p = np.zeros(len(raw), dtype=float)
    for j, code in enumerate(codes):
        val = raw[j]
        st = streak_state.setdefault(code, {}).get(key, 0)
        sign_state = streak_sign.setdefault(code, {})
        if pd.notna(val) and np.isfinite(thr) and thr > 0:
            if abs(val) >= thr:
                prev = sign_state.get(key, 0)
                if prev != 0 and np.sign(val) == prev:
                    st = st + 1 if st > 0 else 1
                else:
                    st = 1
                sign_state[key] = int(np.sign(val))
            else:
                st = 0
                sign_state[key] = 0
        streak_state[code][key] = st
        t = max(0.0, min(st / RVS_K, 1.0))
        p[j] = t * t * (3.0 - 2.0 * t)
    pierce = np.nan_to_num(
        np.asarray(pierce, dtype=float), nan=0.0, posinf=1.0, neginf=0.0
    )
    gate = np.maximum(p, np.clip(pierce, 0.0, 1.0))
    return raw * gate


def cal_rvs_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """合成反转因子 rvs。

    子项（统一方向：高分 = 超卖 / 动量衰竭，未来收益更高）：

      R1 周K MACD 反转：
        原始值 = 周K macd_bar（2×(DIF−DEA)，取数已有，无需 ATR 等新字段）；
        归一化 = robust_z_to_score(-macd_bar, alpha=RVS_ALPHA)；柱值越负分越高；
        穿透   = clip(|-macd_bar 的未截断稳健 z| / RVS_MACD_PIERCE_Z, 0, 1)；
        加双门控。
      R2 周K CCI 反转：
        原始值 = cci.clip(-RVS_CCI_CLIP, RVS_CCI_CLIP)（双截尾，避免 <-200 负超额区）；
        归一化 = robust_z_to_score(-cci_clip, alpha=RVS_ALPHA)；超卖分高；
        离开超卖加分：cci_prev < RVS_CCI_OVERSOLD 且当期 cci >= 该阈值时
                      +RVS_CCI_REBOUND，随后 clip 回 [-100,100]；
        穿透   = clip(|cci_clip| / RVS_CCI_FULL, 0, 1)；加双门控。
      R3 4 周累计涨跌幅：
        归一化 = robust_z_to_score(-ret4_cum, alpha=RVS_ALPHA)；跌幅越大分越高；
        无门控（本身已是连续、直接的反转信号）。
      R4 量能确认（连续值）：
        vol_down_strength = (vol_up_4w_count / REV_RET4_WEEKS)
                            × clip(-ret4_cum / RVS_RET4_SCALE, -1, 1)；
        归一化 = robust_z_to_score(vol_down_strength, alpha=RVS_ALPHA)；
        放量下跌分高、放量上涨分低；无门控。

    门控规则：仅 R1/R2 施加"持续性 OR 穿透"双门控（见 _rvs_dual_gate）；
    R3/R4 不加门控。持续性激活阈值按各子项当日截面 |原始分| 的
    RVS_GATE_Q 分位数动态计算。

    归一化方式：四子项统一 robust_z_to_score(alpha=RVS_ALPHA=0.05)，
    原始值 ±inf 先置 NaN；MAD 为 0 / 整组缺失时"有值行"记 0、缺失行保持 NaN。

    合成：权重 RVS_W=(1, 1, 1.5, 1)（总和 4.5），缺项按有效权重归一，
    结果 clip 到 [-100,100] 后 round 取整写入 StockFactor.rvs。

    start_date / end_date 限定落库窗口；取数窗口向前延展
    REV_LOOKBACK_WEEKS 周用于喂 rolling 窗口与 streak 状态，延展周不落库。
    """
    trade_date, stock_info, start_idx, end_idx, ind = _rvs_prepare(
        start_date, end_date
    )
    if not trade_date:
        return

    streak_state: dict = {}
    streak_sign: dict = {}
    by_date = ({str(d): g for d, g in ind.groupby("trade_date")}
               if not ind.empty else {})

    for td in trade_date:
        sub = by_date.get(str(td))
        if sub is None or sub.empty:
            continue
        sub = sub.copy()
        codes = sub["ts_code"].values

        macd_bar = pd.to_numeric(sub["macd_bar"], errors="coerce")
        cci = pd.to_numeric(
            sub["cci"], errors="coerce"
        ).clip(-RVS_CCI_CLIP, RVS_CCI_CLIP)
        cci_prev = pd.to_numeric(sub["cci_prev"], errors="coerce")
        ret4_cum = pd.to_numeric(sub["ret4_cum"], errors="coerce")
        vol_up_cnt = pd.to_numeric(sub["vol_up_4w_count"], errors="coerce")

        # ---- R1 周K MACD 反转（归一化 + 穿透 + 双门控）----
        neg_macd = -macd_bar
        raw_r1 = np.asarray(
            robust_z_to_score(neg_macd, alpha=RVS_ALPHA), dtype=float
        )
        z_macd = np.asarray(_rvs_robust_z(neg_macd), dtype=float)
        pierce_r1 = np.clip(np.abs(z_macd) / RVS_MACD_PIERCE_Z, 0.0, 1.0)
        s1 = _rvs_dual_gate(
            raw_r1, pierce_r1, codes, "macd", streak_state, streak_sign
        )

        # ---- R2 周K CCI 反转（截尾 + 归一化 + 离开超卖加分 + 双门控）----
        raw_r2 = np.asarray(
            robust_z_to_score(-cci, alpha=RVS_ALPHA), dtype=float
        )
        rebound = (
            (cci_prev < RVS_CCI_OVERSOLD) & (cci >= RVS_CCI_OVERSOLD)
        ).to_numpy()
        raw_r2 = np.clip(
            np.where(
                rebound,
                np.nan_to_num(raw_r2, nan=0.0) + RVS_CCI_REBOUND,
                raw_r2,
            ),
            -100.0, 100.0,
        )
        pierce_r2 = np.clip(
            np.abs(cci.to_numpy(dtype=float)) / RVS_CCI_FULL, 0.0, 1.0
        )
        s2 = _rvs_dual_gate(
            raw_r2, pierce_r2, codes, "cci", streak_state, streak_sign
        )

        # ---- R3 4 周累计涨跌幅（无门控）----
        s3 = np.asarray(
            robust_z_to_score(-ret4_cum, alpha=RVS_ALPHA), dtype=float
        )

        # ---- R4 量能确认（连续化，无门控）----
        ret4_arr = ret4_cum.to_numpy(dtype=float)
        direction = np.clip(-ret4_arr / RVS_RET4_SCALE, -1.0, 1.0)
        vol_down_strength = pd.Series(
            (vol_up_cnt.to_numpy(dtype=float) / REV_RET4_WEEKS) * direction,
            index=sub.index,
        )
        s4 = np.asarray(
            robust_z_to_score(vol_down_strength, alpha=RVS_ALPHA), dtype=float
        )

        # ---- 合成：按权重加权，缺项按有效权重归一 ----
        numerator = np.zeros(len(sub), dtype=float)
        denom = np.zeros(len(sub), dtype=float)
        for sc, w in zip((s1, s2, s3, s4), RVS_W):
            a = np.asarray(sc, dtype=float)
            valid = np.isfinite(a)
            numerator += np.where(valid, a * w, 0.0)
            denom += np.where(valid, w, 0.0)

        with np.errstate(divide="ignore", invalid="ignore"):
            score = np.where(denom > 0, numerator / denom, np.nan)

        if (start_date is not None and td < start_date) or (
            end_date is not None and td > end_date
        ):
            continue
        _rvs_upsert(sub, td, "rvs", "cal_rvs_factor", score, stock_info)




# ---- 盈利因子：金融行业识别关键字（R2 毛利率 -> 净利率替代）----
PROFIT_FINANCE_KEYWORDS = ("银行", "证券", "保险", "多元金融", "金融", "信托", "期货")

# ---- 盈利因子（pft_roe / pft_margin）参数 ----
PFT_FINA_FIELDS = [
    "ts_code", "ann_date", "end_date",
    "roe_yearly", "netprofit_margin", "ap_to_ar",
    "salescash_to_or", "opincome_of_ebt",
    "q_gsprofit_margin", "grossprofit_margin",
    "rdexp_ratio", "rd_exp", "total_revenue", "tr_yoy",
]
PFT_ROE_PERIODS = 12        # pft_roe 近 12 期报表（约 3 年）
PFT_MARGIN_PERIODS = 4      # pft_margin 近 4 期报表（约 1 年）
PFT_HISTORY_YEARS = 3       # 取数窗口向前延展年数，覆盖 12 期 + 同比上期
PFT_ROE_CLIP = 20.0         # R1 roe_yearly 截断区间 [-20, 20]
PFT_ROE_FULL_LO = 20.0      # [20, 40] 满分
PFT_ROE_FULL_HI = 40.0
PFT_ROE_PENALTY = 0.5       # >40 每多 1 分倒扣 0.5 分
PFT_ALPHA = 0.05            # robust_z / rank_to_score 统一尾部截断比例


def _pft_prepare(start_date, end_date):
    """盈利因子共用取数：交易日 / 股票清单 / 全量财务明细（PIT 切片用）。

    一次性读取 [min(td) 前 3 年, max(td)] 公告的财务指标，做全局清洗：
      - 按 (ts_code, end_date) 去重，保留 ann_date 最新的一条（修正公告覆盖）；
      - 剔除 end_date < list_date 与 list_date 缺失的上市前报表；
      - 附带 industry / name，按 (ts_code, end_date) 排序便于 tail(N) 取近 N 期；
      - ann_arr 为与行对齐的 ann_date 数组，供各截面用 `ann_arr <= td` 做 PIT 过滤。

    返回 (trade_date, stock_info, fina_all, ann_arr)。逐截面的窗口聚合与子项
    计算内联在 cal_pft_roe / cal_pft_margin 内，本函数只负责取数与清洗。
    """
    trade_date = get_all_date()
    if trade_date is not None and (
        len(trade_date) < 2 or trade_date != sorted(trade_date)
    ):
        trade_date = sorted(trade_date)
    if start_date is not None or end_date is not None:
        trade_date = [
            t for t in trade_date
            if (start_date is None or t >= start_date)
            and (end_date is None or t <= end_date)
        ]
    if not trade_date:
        return [], {}, pd.DataFrame(), np.array([], dtype=str)

    stocks = get_all_stocks()
    stock_info = {
        s.ts_code: (s.name, s.industry if s.industry else "未知")
        for s in stocks
    }
    list_dates = {s.ts_code: s.list_date for s in stocks}

    try:
        first = datetime.strptime(trade_date[0], "%Y%m%d")
        start_ann = first.replace(year=first.year - PFT_HISTORY_YEARS).strftime("%Y%m%d")
    except Exception:
        start_ann = None

    fina = get_fina_indicator_by_ann_date(
        start_ann_date=start_ann, end_ann_date=trade_date[-1],
        fields=PFT_FINA_FIELDS,
    )
    if fina is None or fina.empty:
        fina = pd.DataFrame(columns=PFT_FINA_FIELDS)
    for col in PFT_FINA_FIELDS:
        if col not in fina.columns:
            fina[col] = np.nan
    fina = fina.copy()
    fina["ann_date"] = fina["ann_date"].astype(str)
    fina["end_date"] = fina["end_date"].astype(str)
    fina = fina[fina["ann_date"].notna() & fina["end_date"].notna()]

    # 修正公告去重：同一 (ts_code, end_date) 仅保留 ann_date 最新一条
    if not fina.empty:
        fina = (fina.sort_values("ann_date")
                .drop_duplicates(subset=["ts_code", "end_date"], keep="last"))
    # 上市日过滤（沿用旧 profit 口径）
    ld = fina["ts_code"].map(list_dates) if not fina.empty else pd.Series(dtype=object)
    if not fina.empty:
        keep = ld.notna() & (fina["end_date"] >= ld.astype(str))
        fina = fina[keep]
        fina = fina[fina["ts_code"].isin(stock_info)].copy()
        fina["industry"] = fina["ts_code"].map(
            lambda c: stock_info[c][1]
        )
        fina["name"] = fina["ts_code"].map(lambda c: stock_info[c][0])
        for col in PFT_FINA_FIELDS[3:]:
            fina[col] = pd.to_numeric(fina[col], errors="coerce")
        fina = fina.sort_values(["ts_code", "end_date"]).reset_index(drop=True)

    # 用 pandas Series（而非 numpy 字符串数组）：新版 numpy 对 <U 数组不支持
    # .max()，且布尔 Series 可直接用于 fina_all.loc[mask] 的索引对齐。
    ann_arr = (fina["ann_date"].astype(str)
               if not fina.empty else pd.Series(dtype=str))
    print(
        f"[_pft_prepare] 截面 {len(trade_date)} 期，股票 {len(stock_info)} 只，"
        f"财务明细 {len(fina)} 行"
    )
    return trade_date, stock_info, fina, ann_arr


def _pft_upsert(section, td, factor_col, func_name, score):
    """盈利因子共用落库：组装 DataFrame、向下取整、幂等写入并打印日志。"""
    s = pd.Series(np.asarray(score, dtype=float), index=section.index).clip(-100, 100)
    out_df = pd.DataFrame({
        "ts_code": section.index,
        "name": section["name"].values,
        "industry": section["industry"].values,
        "trade_date": td,
        factor_col: [int(np.floor(v)) if pd.notna(v) else None for v in s],
    })
    out_df = out_df[out_df[factor_col].notna()]
    if out_df.empty:
        return
    out_df[factor_col] = out_df[factor_col].astype(int)
    upsert_stock_factor(out_df)
    print(
        f"[{func_name}] trade_date={td} 写入 {factor_col} 因子 {len(out_df)} 条"
    )


def _pft_panel(fina_all, ann_arr, td, stock_info):
    """按截面日 td 生成共用窗口面板（内联调用的取数切片工具）。

    为避免把因子计算逻辑拆散，本函数只做「PIT 可见行 → 近 12 期窗口 →
    股票级聚合列」，不含任何打分；两个因子共用同一份面板。
    返回 section（index=ts_code，全股票）与 cached_key（截至 td 最新公告日，
    供调用方做跨截面缓存）。
    """
    idx_all = pd.Index(sorted(stock_info.keys()), name="ts_code")
    section = pd.DataFrame(index=idx_all)
    section["name"] = [stock_info[c][0] for c in idx_all]
    section["industry"] = [stock_info[c][1] for c in idx_all]
    if fina_all.empty or len(ann_arr) == 0:
        return section, ""

    mask = ann_arr <= td
    if not mask.any():
        return section, ""
    visible = fina_all.loc[mask]
    cached_key = str(visible["ann_date"].max())

    # 近 12 期（fina_all 已按 ts_code/end_date 排序，tail 即最新 N 期）
    recent = visible.groupby("ts_code", sort=False).tail(
        PFT_ROE_PERIODS
    ).copy()
    recent["_seq"] = recent.groupby("ts_code", sort=False).cumcount()
    cnt = recent.groupby("ts_code", sort=False)["_seq"].transform("size")
    recent["_pos"] = cnt - 1 - recent["_seq"]   # 0=最新，3=第4新，7=上年第4新

    g = recent.groupby("ts_code", sort=False)
    latest = recent[recent["_pos"] == 0].set_index("ts_code")
    for col in ("roe_yearly", "netprofit_margin", "ap_to_ar", "tr_yoy"):
        section[col] = latest[col].reindex(idx_all)
    roe_std = g["roe_yearly"].std(ddof=1)
    roe_mean = g["roe_yearly"].mean()
    roe_valid = g["roe_yearly"].count() >= 3
    # R2 变异系数 CV = 标准差 / |平均值|；均值为 0 时置 NaN（避免除零与负均值方向反转）
    with np.errstate(divide="ignore", invalid="ignore"):
        roe_cv = roe_std / roe_mean.abs()
    section["roe_cv"] = roe_cv.where(
        roe_valid & (roe_mean.abs() > 0)
    ).reindex(idx_all)
    section["sc_med12"] = g["salescash_to_or"].median().reindex(idx_all)
    section["oi_mean12"] = g["opincome_of_ebt"].mean().reindex(idx_all)
    section["npm_mean12"] = g["netprofit_margin"].mean().reindex(idx_all)

    r4 = recent[recent["_pos"] < PFT_MARGIN_PERIODS]
    g4 = r4.groupby("ts_code", sort=False)
    gm_mean4 = g4["q_gsprofit_margin"].mean()
    section["gm_mean4"] = gm_mean4.reindex(idx_all)
    section["sc_med4"] = g4["salescash_to_or"].median().reindex(idx_all)
    # 近4期毛利率 − 同 end_date 行业内均值（行业同期中性化差值）
    ind_gm_mean = visible.groupby(["end_date", "industry"])[
        "q_gsprofit_margin"
    ].transform("mean")
    gm_dev = recent.assign(
        _gm_dev=recent["q_gsprofit_margin"] - ind_gm_mean.loc[recent.index]
    )
    section["gm_dev4"] = (
        gm_dev[gm_dev["_pos"] < PFT_MARGIN_PERIODS]
        .groupby("ts_code")["_gm_dev"].mean().reindex(idx_all)
    )

    # 毛利率斜率：4 期对齐矩阵（列 0=最新 ... 3=最老），向量化最小二乘
    mat = r4.pivot_table(index="ts_code", columns="_pos",
                         values="q_gsprofit_margin", aggfunc="mean")
    for c in (0, 1, 2, 3):
        if c not in mat.columns:
            mat[c] = np.nan
    Y = mat[[0, 1, 2, 3]].to_numpy(dtype=float)
    x = np.array([3.0, 2.0, 1.0, 0.0])
    xc = x - x.mean()
    den = float((xc ** 2).sum())
    M = np.isfinite(Y)
    cnt4 = M.sum(axis=1)
    ysum = np.where(M, Y, 0.0).sum(axis=1)
    ymean = np.divide(ysum, cnt4, out=np.full(len(ysum), np.nan),
                      where=cnt4 > 0)
    Yf = np.where(M, Y, ymean[:, None])
    num = ((Yf - ymean[:, None]) * xc[None, :]).sum(axis=1)
    slope = np.divide(num, den, out=np.full(len(num), np.nan),
                      where=cnt4 >= 3)
    section["gm_slope4"] = pd.Series(slope, index=mat.index).reindex(idx_all)

    # 行业内同期净利率均值 → 超额净利率（每期比值取近 4 期中位数）
    ind_mean = visible.groupby(["end_date", "industry"])[
        "netprofit_margin"
    ].transform("mean")
    excess = recent["netprofit_margin"] / ind_mean.loc[recent.index].where(
        ind_mean.loc[recent.index] > 0
    )
    exc = recent.assign(_excess=excess)
    section["excess_npm4"] = (
        exc[exc["_pos"] < PFT_MARGIN_PERIODS]
        .groupby("ts_code")["_excess"].median().reindex(idx_all)
    )

    # 研发费用率：优先已回填的 rdexp_ratio，缺失时用 rd_exp/total_revenue 兜底
    rr = recent["rdexp_ratio"].astype(float)
    rev = recent["total_revenue"].astype(float)
    rr = rr.fillna(recent["rd_exp"].astype(float) / rev.where(rev > 0) * 100.0)
    tmp = recent.assign(_rr=rr, _rd=recent["rd_exp"].astype(float))
    cur = tmp[tmp["_pos"] < PFT_MARGIN_PERIODS].groupby("ts_code")
    pre = tmp[(tmp["_pos"] >= PFT_MARGIN_PERIODS)
              & (tmp["_pos"] < 2 * PFT_MARGIN_PERIODS)].groupby("ts_code")
    rr_ttm = cur["_rr"].mean()
    rr_prev = pre["_rr"].mean()
    section["rd_yoy"] = (rr_ttm - rr_prev).reindex(idx_all)
    rd_ttm = cur["_rd"].median()
    rd_prev = pre["_rd"].median()
    section["rd_growth"] = (
        rd_ttm / rd_prev.where(rd_prev > 0) - 1.0
    ).reindex(idx_all)
    return section, cached_key


def _pft_run(start_date, end_date, factor_col, func_name, scorer):
    """盈利因子共用执行骨架：取数 → 逐截面面板 → 子项打分 → 等权合成 → 落库。

    scorer 为接收 section 并返回 (分数列表, 权重列表) 的可调用对象；
    因子自身的子项公式全部写在各因子函数的 scorer 内。
    """
    trade_date, stock_info, fina_all, ann_arr = _pft_prepare(
        start_date, end_date
    )
    if not trade_date:
        return
    last_key = None
    section = None
    for td in trade_date:
        if fina_all.empty:
            break
        # 仅当出现新公告时才重算面板；相邻交易日财务底数不变直接复用
        key = str(ann_arr[ann_arr <= td].max()) if (ann_arr <= td).any() else ""
        if key != last_key:
            section, last_key = _pft_panel(fina_all, ann_arr, td, stock_info)
        if section is None or section.empty:
            continue
        scores, weights = scorer(section)
        numerator = np.zeros(len(section), dtype=float)
        denom = np.zeros(len(section), dtype=float)
        for sc, w in zip(scores, weights):
            a = np.asarray(sc, dtype=float)
            valid = np.isfinite(a)
            numerator += np.where(valid, a * w, 0.0)
            denom += np.where(valid, w, 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            score = np.where(denom > 0, numerator / denom, np.nan)
        _pft_upsert(section, td, factor_col, func_name, score)


def _pft_roe_scores(section):
    """pft_roe 四子项（权重 3:2:2:1）：ROE 水平/稳定性 + 现金含量 + 净利率。"""
    # R1 roe_yearly 分段：[-20,20] clip 后全市场 robust_z；[20,40] 满分；>40 倒扣
    roe = section["roe_yearly"].astype(float)
    base = robust_z_to_score(
        roe.clip(-PFT_ROE_CLIP, PFT_ROE_CLIP), alpha=PFT_ALPHA
    )
    r1 = np.where(
        roe < -PFT_ROE_CLIP, -100.0,
        np.where(
            roe <= PFT_ROE_FULL_LO, base,
            np.where(
                roe <= PFT_ROE_FULL_HI, 100.0,
                100.0 - PFT_ROE_PENALTY * (roe - PFT_ROE_FULL_HI),
            ),
        ),
    )
    r1 = pd.Series(np.clip(r1, -100.0, 100.0), index=section.index).where(
        roe.notna()
    )

    # R2 近12期 ROE 变异系数 CV（std/|mean|）：越小越好，全市场 rank_to_score(alpha=0.05)
    r2 = rank_to_score(-section["roe_cv"].astype(float), alpha=PFT_ALPHA)

    # R3 近12期净利润含现量均值：反向（越小越好）
    r3 = rank_to_score(-section["oi_mean12"].astype(float), alpha=PFT_ALPHA)

    # R4 近12期净利率均值：行业内比较
    r4 = section.groupby("industry")["npm_mean12"].transform(
        lambda s: rank_to_score(s, alpha=PFT_ALPHA)
    )
    return [r1, r2, r3, r4]


def _pft_margin_scores(section):
    """pft_margin 四子项（权重 3:1:1:1）：毛利率水平/形态 + 收入现金 + 研发。"""
    # R1 近4期毛利率均值 − 行业均值，全市场 robust_z（越大越好）
    r1 = robust_z_to_score(section["gm_dev4"].astype(float), alpha=PFT_ALPHA)

    # R2 近4期毛利率斜率，全市场 rank_to_score
    r2 = rank_to_score(section["gm_slope4"].astype(float), alpha=PFT_ALPHA)

    # R3 近4期收入现金比中位数，全市场 rank_to_score
    r3 = rank_to_score(section["sc_med4"].astype(float), alpha=PFT_ALPHA)

    # R4 研发费用率 TTM 行业内同比，行业内 rank_to_score
    r4 = section.groupby("industry")["rd_yoy"].transform(
        lambda s: rank_to_score(s, alpha=PFT_ALPHA)
    )

    # 金融行业整行剔除（无分数落库）
    is_fin = section["industry"].apply(
        lambda x: any(k in str(x or "") for k in PROFIT_FINANCE_KEYWORDS)
    )
    for i, sc in enumerate([r1, r2, r3, r4]):
        if isinstance(sc, pd.Series):
            sc.loc[is_fin] = np.nan
        else:
            sc[is_fin.to_numpy()] = np.nan
    return [r1, r2, r3, r4]


def cal_pft_roe_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """盈利因子 pft_roe：ROE 水平/稳定性 + 净利润含现量 + 净利率，权重 3:2:2:1。"""
    def _scores(section):
        return _pft_roe_scores(section), [3.0, 2.0, 2.0, 1.0]
    _pft_run(start_date, end_date, "pft_roe", "cal_pft_roe_factor", _scores)


def cal_pft_margin_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """盈利因子：毛利率水平/形态 + 收入现金比 + 研发投入，权重 3:1:1:1（总分 (3R1+R2+R3+R4)/6），剔除金融行业。"""
    # 先清空窗口内金融行业旧值，确保「整行不落库」不被历史结果残留
    stmt = update(StockFactor).where(
        or_(*[
            StockFactor.industry.like(f"%{k}%")
            for k in PROFIT_FINANCE_KEYWORDS
        ])
    )
    if start_date:
        stmt = stmt.where(StockFactor.trade_date >= start_date)
    if end_date:
        stmt = stmt.where(StockFactor.trade_date <= end_date)
    with get_session() as session:
        result = session.execute(stmt.values(pft_margin=None))
        session.commit()
    print(f"[cal_pft_margin_factor] 已清空金融行业旧值 {result.rowcount} 条")

    def _scores(section):
        return _pft_margin_scores(section), [3.0, 1.0, 1.0, 1.0]
    _pft_run(start_date, end_date, "pft_margin", "cal_pft_margin_factor", _scores)


# 用户口径别名
cal_pft_roe = cal_pft_roe_factor
cal_pft_margin = cal_pft_margin_factor





def cal_growth_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """
    成长因子（自包含流程函数，逐交易日计算）。

    逐交易日截面计算成长因子并落库到 StockFactor.growth（四子项权重 1:1:1:0，权重和 3）：
      1. 获取全部交易日序列并升序排序，按起止日期过滤；
      2. 获取全部股票清单（代码 / 名称 / 行业）；
      3. 遍历每个交易日的截面：
         - StockFinaIndicator 取财务底数：ann_date 窗口 [td 前一年, td]，
           保留全部报告期（0331/0630/0930/1231），按 ts_code 取 end_date 最大一期
           （不再剔除季报；仍剔除报告期早于上市日 list_date 的上市前财报）；
        - 额外剔除报告期 end_date 早于个股上市日期 list_date 的财务行，且
          list_date 缺失的股票其报表一并剔除（无上市日即视为未正式上市，
          不进入截面）；
        - 取数字段：tr_yoy / op_yoy / ocf_yoy；
      4. 四子项归一化（方向统一：越大越好，不翻转）：
         - R1 总收入同比 tr_yoy：先 log10(1 + yoy/100)（yoy 为百分比，
            x = yoy/100 为比率，如 25% -> 0.25；1+x <= 0 即同比降幅超 100%
            的极端情形置 NaN），再全市场 robust_z_to_score(alpha=0.05)，权重 1；
         - R2 营业利润同比 op_yoy：同 R1 变换与标准化，权重 1；
         - R3 经营现金净流量同比 ocf_yoy：同 R1 变换与标准化，权重 1；
         - R4 总营收 total_revenue：取自 StockIncome（利润表），
           正值直接 log10（非正/缺失置 NaN，与 cal_size_factor 口径一致），
           再行业内 robust_z_to_score(alpha=0.05)；体量项当前权重 0，仅保留计算供 A/B 对照；
         5. 加权合成 growth = 1*tr_yoy + 1*op_yoy + 1*ocf_yoy + 0*total_revenue
         （权重和 3，缺项按有效权重归一），结果向下取整为 int 落库。
    start_date / end_date 限定计算范围（如某段），默认 None 时为全量。
    """
    # ---- 1. 交易日序列（升序）----
    trade_date = get_all_date()
    if trade_date is not None and (
        len(trade_date) < 2 or trade_date != sorted(trade_date)
    ):
        trade_date = sorted(trade_date)
    if start_date is not None or end_date is not None:
        trade_date = [
            t for t in trade_date
            if (start_date is None or t >= start_date)
            and (end_date is None or t <= end_date)
        ]

    # ---- 2. 股票清单：ts_code -> (name, industry)，并缓存上市日期 ----
    stocks = get_all_stocks()
    stock_info = {
        s.ts_code: (s.name, s.industry if s.industry else "未知")
        for s in stocks
    }
    # list_date 形如 "YYYYMMDD"；缺失为 None（缺失则视为未正式上市，其报表被剔除）
    list_dates = {s.ts_code: s.list_date for s in stocks}

    # 财务取数字段
    fina_fields = [
        "ts_code", "end_date", "tr_yoy", "op_yoy", "ocf_yoy",
    ]

    weights = {
        "tr_yoy": 1,        # R1 log10(1+x) 后 全市场 robust_z_to_score(alpha=0.05)
        "op_yoy": 1,        # R2 同上
        "ocf_yoy": 1,       # R3 同上
        "total_revenue": 0, # R4 总营收体量项：降权为 0（改回 1 可恢复 A/B 对照）
    }

    for td in trade_date:
        # ---- 3.1 财务底数（ann_date 窗口：[td 前一年, td]）----
        try:
            td_date = datetime.strptime(td, "%Y%m%d")
            start_ann = (td_date.replace(year=td_date.year - 1)).strftime("%Y%m%d")
        except Exception:
            start_ann = None
        fina_df = get_fina_indicator_by_ann_date(
            start_ann_date=start_ann, end_ann_date=td, fields=fina_fields,
        )
        if fina_df is not None and not fina_df.empty:
            for col in fina_fields:
                if col not in fina_df.columns:
                    fina_df[col] = np.nan
            # 保留全部报告期（0331/0630/0930/1231），不剔除季报
            # 每股票取 end_date 最大（最新一期）报告
            fina_df = (
                fina_df.sort_values("end_date")
                .groupby("ts_code", as_index=False)
                .tail(1)
            )
            fina_df = fina_df[fina_df["ts_code"].isin(stock_info)].copy()
            # 剔除：① 报告期早于上市日期的财务行（上市前报表，无对应 K 线）；
            #       ② list_date 缺失的股票（视为未正式上市）报表一并剔除。
            # 仅保留 list_date 存在且 end_date >= list_date 的报表。
            ld = fina_df["ts_code"].map(list_dates)
            keep = ld.notna() & (
                fina_df["end_date"].notna()
                & (fina_df["end_date"].astype(str) >= ld.astype(str))
            )
            fina_df = fina_df[keep]
        else:
            fina_df = pd.DataFrame(columns=fina_fields)

        # ---- 3.1b 利润表底数（ann_date 窗口：[td 前一年, td]，R4 总营收来源）----
        inc_df = get_income_by_ann_date(
            start_ann_date=start_ann, end_ann_date=td,
            fields=["ts_code", "end_date", "total_revenue"],
        )
        if inc_df is not None and not inc_df.empty:
            for col in ("ts_code", "end_date", "total_revenue"):
                if col not in inc_df.columns:
                    inc_df[col] = np.nan
            # 保留全部报告期，每股票取 end_date 最大（最新一期）报告
            inc_df = (
                inc_df.sort_values("end_date")
                .groupby("ts_code", as_index=False)
                .tail(1)
            )
            inc_df = inc_df[inc_df["ts_code"].isin(stock_info)].copy()
            # 剔除上市前报表与 list_date 缺失的股票（口径同 fina_df）
            ld = inc_df["ts_code"].map(list_dates)
            keep = ld.notna() & (
                inc_df["end_date"].notna()
                & (inc_df["end_date"].astype(str) >= ld.astype(str))
            )
            inc_df = inc_df[keep]
        else:
            inc_df = pd.DataFrame(columns=["ts_code", "end_date", "total_revenue"])

        # ---- 3.2 合并行业 + 截面（全股票，财务缺失则为 NaN）----
        section = pd.DataFrame({"ts_code": list(stock_info.keys())})
        section = section.merge(fina_df, on="ts_code", how="left")
        section = section.merge(
            inc_df[["ts_code", "total_revenue"]], on="ts_code", how="left"
        )
        section["name"] = section["ts_code"].map(lambda c: stock_info[c][0])
        section["industry"] = section["ts_code"].map(lambda c: stock_info[c][1])
        # 兜底列存在性
        for col in ("tr_yoy", "op_yoy", "ocf_yoy", "total_revenue"):
            if col not in section.columns:
                section[col] = np.nan

        # ---- 4. 三子项：log10(1+x) 变换（x = yoy/100）后全市场 robust_z_to_score ----
        for col, sc in (("tr_yoy", "r1_score"), ("op_yoy", "r2_score"),
                        ("ocf_yoy", "r3_score")):
            with np.errstate(divide="ignore", invalid="ignore"):
                base = 1.0 + section[col].astype(float) / 100.0
                log_val = np.log10(base)
            log_val = log_val.where(base > 0)  # 1+x<=0（同比降幅>=100%）置 NaN
            section[sc] = robust_z_to_score(log_val, alpha=0.05)

        # ---- 4.0 R4 总营收：正值直接 log10，再行业内 robust_z_to_score ----
        # 体量项，当前权重 0；保留取数与计算，便于把权重改回 1 做 A/B 对照。
        # 口径与 cal_size_factor 一致：非正值与缺失置 NaN，不再做 log10(x - x.min() + 1) 截面平移，
        # 避免平移基数逐交易日漂移导致同一公司跨日分数不可比。
        tr = section["total_revenue"].where(
            section["total_revenue"].notna() & (section["total_revenue"] > 0)
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            tr_log = np.log10(tr)
        section["tr_log"] = tr_log
        section["r4_score"] = section.groupby("industry")["tr_log"].transform(
            lambda s: robust_z_to_score(s, alpha=0.05)
        )

        # ---- 4.1 加权合成（缺项按有效权重归一）----
        score_cols = {
            "r1_score": "tr_yoy",
            "r2_score": "op_yoy",
            "r3_score": "ocf_yoy",
            "r4_score": "total_revenue",
        }
        numerator = pd.Series(0.0, index=section.index)
        denom = pd.Series(0.0, index=section.index)
        for sc, base in score_cols.items():
            w = weights[base]
            valid = section[sc].notna()
            numerator = numerator + np.where(valid, section[sc] * w, 0.0)
            denom = denom + np.where(valid, w, 0.0)

        with np.errstate(divide="ignore", invalid="ignore"):
            growth_raw = np.where(denom > 0, numerator / denom, np.nan)
        section["growth"] = growth_raw

        # 向下取整为 int（对齐 StockFactor.growth 的 Integer 类型）
        section["growth_int"] = section["growth"].apply(
            lambda v: int(np.floor(v)) if pd.notna(v) else None
        )

        # ---- 4.2 组装落库 DataFrame ----
        out_df = pd.DataFrame(
            {
                "ts_code": section["ts_code"],
                "name": section["name"],
                "industry": section["industry"],
                "trade_date": td,
                "growth": section["growth_int"],
            }
        )
        out_df = out_df[out_df["growth"].notna()]
        out_df["growth"] = out_df["growth"].astype(int)

        if out_df.empty:
            continue
        upsert_stock_factor(out_df)
        print(
            f"[cal_growth_factor] trade_date={td} 写入成长因子 {len(out_df)} 条"
        )


def cal_cash_factor(
    start_date: str | None = None, end_date: str | None = None
) -> None:
    """
    现金因子（自包含流程函数，逐交易日计算）。

    逐交易日计算现金因子并落库到 StockFactor.cash（R1/R2 全市场比较、R3/R4 行业内，四子项权重 1:1:1:0，权重和 3）：
      1. 获取全部交易日序列并升序排序，按起止日期过滤；
      2. 获取全部股票清单（代码 / 名称 / 行业 / 上市日期）；
      3. 遍历每个交易日的截面：
         - StockFinaIndicator 取财务底数：ann_date 窗口 [td 前一年, td]，
           保留全部报告期（0331/0630/0930/1231），按 ts_code 取 end_date 最大一期
           （不再剔除季报；仍剔除报告期早于上市日 list_date 的上市前财报）；
        - 额外剔除报告期 end_date 早于个股上市日期 list_date 的财务行，且
          list_date 缺失的股票其报表一并剔除（无上市日即视为未正式上市，
          不进入截面）；
        - 取数字段：salescash_to_or / opincome_of_ebt / int_to_talcap；
      4. 子项归一化（R1/R2 全市场比较、R3/R4 行业内中性化，方向统一：变现质量越大越好、杠杆越小越好）：
         - R1 现金收入比 salescash_to_or：全市场 robust_z_to_score(alpha=0.05)，权重 1；
         - R2 净现金利润比 opincome_of_ebt：全市场 robust_z_to_score(alpha=0.05)，权重 1；
         - R3 带息债务/全部投入资本 int_to_talcap：行业内 robust_z_to_score(alpha=0.05)
           后翻转（×-1，越小越好），权重 1；
         - R4 现金规模：经营现金流净额 n_cashflow_act，正值直接 log10
          （非正/缺失置 NaN，与 cal_size_factor 口径一致），
          再行业内 robust_z_to_score(alpha=0.05)；体量项当前权重 0，仅保留计算供 A/B 对照；
      5. 加权合成 cash = 1*R1 + 1*R2 + 1*R3 + 0*R4（权重和 3，缺项按有效权重归一），
         结果向下取整为 int 落库。
    start_date / end_date 限定计算范围（如某段），默认 None 时为全量。
    """
    # ---- 1. 交易日序列（升序）----
    trade_date = get_all_date()
    if trade_date is not None and (
        len(trade_date) < 2 or trade_date != sorted(trade_date)
    ):
        trade_date = sorted(trade_date)
    if start_date is not None or end_date is not None:
        trade_date = [
            t for t in trade_date
            if (start_date is None or t >= start_date)
            and (end_date is None or t <= end_date)
        ]

    # ---- 2. 股票清单：ts_code -> (name, industry)，并缓存上市日期 ----
    stocks = get_all_stocks()
    stock_info = {
        s.ts_code: (s.name, s.industry if s.industry else "未知")
        for s in stocks
    }
    # list_date 形如 "YYYYMMDD"；缺失为 None（缺失则视为未正式上市，其报表被剔除）
    list_dates = {s.ts_code: s.list_date for s in stocks}

    # 财务取数字段
    fina_fields = [
        "ts_code", "end_date", "salescash_to_or", "opincome_of_ebt", "int_to_talcap",
    ]

    cashflow_fields = ["ts_code", "end_date", "n_cashflow_act"]
    weights = {
        "r1_score": 1,       # R1 现金收入比：行业内 robust_z_to_score(alpha=0.05)，权重 1
        "r2_score": 1,       # R2 净现金利润比：行业内 robust_z_to_score(alpha=0.05)，权重 1
        "r3_score": 1,       # R3 带息债务占比：行业内 robust_z_to_score 后翻转，权重 1
        "r4_score": 0,       # R4 现金规模体量项：降权为 0（改回 1 可恢复 A/B 对照）
    }

    for td in trade_date:
        # ---- 3.1 财务底数（ann_date 窗口：[td 前一年, td]）----
        try:
            td_date = datetime.strptime(td, "%Y%m%d")
            start_ann = (td_date.replace(year=td_date.year - 1)).strftime("%Y%m%d")
        except Exception:
            start_ann = None
        fina_df = get_fina_indicator_by_ann_date(
            start_ann_date=start_ann, end_ann_date=td, fields=fina_fields,
        )
        if fina_df is not None and not fina_df.empty:
            for col in fina_fields:
                if col not in fina_df.columns:
                    fina_df[col] = np.nan
            # 保留全部报告期（0331/0630/0930/1231），不剔除季报
            # 每股票取 end_date 最大（最新一期）报告
            fina_df = (
                fina_df.sort_values("end_date")
                .groupby("ts_code", as_index=False)
                .tail(1)
            )
            fina_df = fina_df[fina_df["ts_code"].isin(stock_info)].copy()
            # 剔除：① 报告期早于上市日期的财务行（上市前报表，无对应 K 线）；
            #       ② list_date 缺失的股票（视为未正式上市）报表一并剔除。
            # 仅保留 list_date 存在且 end_date >= list_date 的报表。
            ld = fina_df["ts_code"].map(list_dates)
            keep = ld.notna() & (
                fina_df["end_date"].notna()
                & (fina_df["end_date"].astype(str) >= ld.astype(str))
            )
            fina_df = fina_df[keep]
        else:
            fina_df = pd.DataFrame(columns=fina_fields)

        # ---- 3.1b 现金流量表底数（ann_date 窗口：[td 前一年, td]）----
        cf_df = get_cashflow_by_ann_date(
            start_ann_date=start_ann, end_ann_date=td, fields=cashflow_fields,
        )
        if cf_df is not None and not cf_df.empty:
            for col in cashflow_fields:
                if col not in cf_df.columns:
                    cf_df[col] = np.nan
            # 保留全部报告期（0331/0630/0930/1231），不剔除季报
            # 每股票取 end_date 最大（最新一期）报告
            cf_df = (
                cf_df.sort_values("end_date")
                .groupby("ts_code", as_index=False)
                .tail(1)
            )
            cf_df = cf_df[cf_df["ts_code"].isin(stock_info)].copy()
            # 剔除：① 报告期早于上市日期的财务行（上市前报表，无对应 K 线）；
            #       ② list_date 缺失的股票（视为未正式上市）报表一并剔除。
            # 仅保留 list_date 存在且 end_date >= list_date 的报表。
            ld = cf_df["ts_code"].map(list_dates)
            keep = ld.notna() & (
                cf_df["end_date"].notna()
                & (cf_df["end_date"].astype(str) >= ld.astype(str))
            )
            cf_df = cf_df[keep]
        else:
            cf_df = pd.DataFrame(columns=cashflow_fields)

        # ---- 3.2 合并行业 + 截面（全股票，财务缺失则为 NaN）----
        section = pd.DataFrame({"ts_code": list(stock_info.keys())})
        section = section.merge(fina_df, on="ts_code", how="left")
        section = section.merge(
            cf_df[["ts_code", "n_cashflow_act"]], on="ts_code", how="left"
        )
        section["name"] = section["ts_code"].map(lambda c: stock_info[c][0])
        section["industry"] = section["ts_code"].map(lambda c: stock_info[c][1])
        # 兜底列存在性
        for col in ("salescash_to_or", "opincome_of_ebt", "int_to_talcap", "n_cashflow_act"):
            if col not in section.columns:
                section[col] = np.nan

        # ---- 4.1 R1 现金收入比：全市场 robust_z_to_score（方向 +）----
        section["r1_score"] = robust_z_to_score(section["salescash_to_or"], alpha=0.05)

        # ---- 4.2 R2 净现金利润比：全市场 robust_z_to_score（方向 +）----
        section["r2_score"] = robust_z_to_score(section["opincome_of_ebt"], alpha=0.05)

        # ---- 4.3 R3 带息债务占比：行业内 robust_z_to_score 后翻转（方向 -，越小越好）----
        r3 = section.groupby("industry")["int_to_talcap"].transform(
            lambda s: robust_z_to_score(s, alpha=0.05)
        )
        section["r3_score"] = (-r3).where(section["int_to_talcap"].notna())

        # ---- 4.4 R4 现金规模：经营现金流净额正值直接 log10，再行业内 robust_z_to_score（方向 +）----
        # 体量项，当前权重 0；保留取数与计算，便于把权重改回 1 做 A/B 对照。
        # 口径与 cal_size_factor 一致：非正值与缺失置 NaN，不再做 log10(x - x.min() + 1) 截面平移；
        # 经营现金流可为负且极值大，平移基数逐日跳变会严重污染跨交易日可比性。
        cf = section["n_cashflow_act"].where(
            section["n_cashflow_act"].notna() & (section["n_cashflow_act"] > 0)
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            cf_log = np.log10(cf)
        section["cf_log"] = cf_log
        section["r4_score"] = section.groupby("industry")["cf_log"].transform(
            lambda s: robust_z_to_score(s, alpha=0.05)
        )

        # ---- 加权合成（缺项按有效权重归一，四子项权重 1:1:1:0，权重和 3）----
        score_cols = {
            "r1_score": "salescash_to_or",
            "r2_score": "opincome_of_ebt",
            "r3_score": "int_to_talcap",
            "r4_score": "n_cashflow_act",
        }
        numerator = pd.Series(0.0, index=section.index)
        denom = pd.Series(0.0, index=section.index)
        for sc, base in score_cols.items():
            w = weights[sc]
            valid = section[sc].notna()
            numerator = numerator + np.where(valid, section[sc] * w, 0.0)
            denom = denom + np.where(valid, w, 0.0)

        with np.errstate(divide="ignore", invalid="ignore"):
            cash_raw = np.where(denom > 0, numerator / denom, np.nan)
        section["cash"] = cash_raw

        # 向下取整为 int（对齐 StockFactor.cash 的 Integer 类型）
        section["cash_int"] = section["cash"].apply(
            lambda v: int(np.floor(v)) if pd.notna(v) else None
        )

        # ---- 4.5 组装落库 DataFrame ----
        out_df = pd.DataFrame(
            {
                "ts_code": section["ts_code"],
                "name": section["name"],
                "industry": section["industry"],
                "trade_date": td,
                "cash": section["cash_int"],
            }
        )
        out_df = out_df[out_df["cash"].notna()]
        out_df["cash"] = out_df["cash"].astype(int)

        if out_df.empty:
            continue
        upsert_stock_factor(out_df)
        print(
            f"[cal_cash_factor] trade_date={td} 写入现金因子 {len(out_df)} 条"
        )


def cal_supply_factor(df: pd.DataFrame) -> pd.Series:
    """
    供需因子。

    基于供需/活跃度类字段（如 turnover_rate_f / volume_ratio，来源 stock_daily_basic）计算
    原始供需值，经截面归一化映射到 [-100, 100]。交投活跃度（方向待定）得分更高。
    TODO: 实现具体计算逻辑（取字段 -> 归一化 -> 返回 Series）。
    """
    ...


def cal_moat_factor(df: pd.DataFrame) -> pd.Series:
    """
    护城河因子。

    基于护城河类财务字段（如 grossprofit_margin / debt_to_assets，来源 stock_fina_indicator）
    计算原始护城河值，经截面归一化映射到 [-100, 100]。毛利率高、负债率低得分更高。
    TODO: 实现具体计算逻辑（多字段合成 -> 归一化 -> 返回 Series）。
    """
    ...


# ======================================================================
# 4. 因子聚合入口
# ======================================================================

def cal_all_factors(df: pd.DataFrame) -> pd.DataFrame:
    """
    因子聚合入口（骨架版）。

    各因子由各自的流程函数（如 cal_size_factor）独立计算并落库 StockFactor，
    不再以"接收单截面 df、返回 Series"的形式在此处被调用。本函数仅保留 13 列
    占位结构，便于核对与上层引用，不会触发尚未实现的单截面计算逻辑。

    参数
    ----
    df : pd.DataFrame
        仅用于确定截面行数 / 主键列（ts_code / name / trade_date），
        不再驱动因子计算。

    返回
    ----
    pd.DataFrame
        含 13 列、因子列全为空的因子表骨架：
        ts_code, name, trade_date,
        size, valuation, vol, reverse,
        profit, growth, cash, supply, moat。
    """
    expected_cols = [
        "ts_code", "name", "trade_date",
        "size", "valuation", "vol", "reverse",
        "profit", "growth", "cash", "supply", "moat",
    ]
    skeleton = pd.DataFrame(
        {c: df[c] if c in df.columns else np.nan for c in expected_cols[:3]},
        index=df.index if hasattr(df, "index") else None,
    )
    for c in expected_cols[3:]:
        skeleton[c] = np.nan
    # 严格对齐 13 列顺序
    skeleton = skeleton[expected_cols]
    print(
        "[cal_all_factors] 骨架模式：各因子由各自流程函数独立落库，"
        "本函数仅返回 13 列占位结构。"
    )
    return skeleton


# ======================================================================
# 4.5 每周增量重算入口（对应「每周动态更新因子」）
# ======================================================================

# 每周增量重算的因子清单：(名称, 流程函数)。因子间无依赖，顺序固定仅为日志稳定。
# 当前仅注册已实现并已生成历史的 7 个因子；成长 / 现金因子暂不纳入周更，
# 对应函数定义保留备查，待计算口径与历史回填确认后再取消注释。
WEEKLY_FACTORS = [
    ("size", cal_size_factor),
    ("val_dv", cal_val_dv_factor),
    ("val_ebs", cal_val_ebs_factor),
    ("vol", cal_vol_factor),
    ("rvs", cal_rvs_factor),
    ("pft_roe", cal_pft_roe_factor),
    ("pft_margin", cal_pft_margin_factor),
    # ("growth", cal_growth_factor),   # 暂不周更：写 growth 列被 upsert 白名单忽略，待拆分 gth_tr/gth_op
    # ("cash", cal_cash_factor),       # 暂不周更：尚未纳入本周更口径
]

# 参与覆盖率统计的 6 个因子列（列名对齐 StockFactor ORM 实际字段）。
# 反转因子 rvs 不纳入覆盖率守卫：历史周 rvs 覆盖率不足时会被误判为
# "周未写完"而反复向前顺延，故保持原有守卫口径。
# gth_tr / cash 暂不纳入守卫：对应因子未参与周更，历史列为空会被误判为"周未写完"。
WEEKLY_FACTOR_COLS = ("size", "val_dv", "val_ebs", "vol",
                      "pft_roe", "pft_margin")
# 历史守卫口径（保留备查）：("size", "val_dv", "val_ebs", "vol",
#                          "pft_roe", "pft_margin", "gth_tr", "cash")

# 因子覆盖率下限：若窗口起点「上一周」的因子覆盖率低于此值，
# 则把窗口起点向前顺延至上一周（连续不足时持续顺延），避免漏算不完整的周。
WEEKLY_COVERAGE_MIN = 0.90


def _stock_factor_row_count() -> int:
    """stock_factor 当前行数（用于增量行数差分统计）。"""
    with get_session() as session:
        return int(session.query(StockFactor).count())


def _stock_factor_max_date():
    """stock_factor 当前最大 trade_date（无数据时返回 None）。"""
    with get_session() as session:
        row = (
            session.query(StockFactor.trade_date)
            .order_by(StockFactor.trade_date.desc())
            .first()
        )
    return row[0] if row and row[0] is not None else None


def _cross_section_coverage(trade_date: str) -> dict:
    """
    统计指定截面（trade_date）各因子列的覆盖率。

    覆盖率口径：该截面下，每个因子列的「非空股票数 / 该截面股票行数」；
    另给出最小值 min_ratio 及覆盖最差的因子 worst_factor。
    截面无任何行时 n=0、min_ratio=0（视为完全未覆盖）。
    """
    with get_session() as session:
        row = session.query(
            func.count().label("n"),
            *[func.count(getattr(StockFactor, c)).label(c)
              for c in WEEKLY_FACTOR_COLS],
        ).filter(StockFactor.trade_date == trade_date).one()

    n = int(row[0] or 0)
    if n == 0:
        return {"n": 0, "ratios": {c: 0.0 for c in WEEKLY_FACTOR_COLS},
                "min_ratio": 0.0, "worst_factor": None}
    ratios = {c: (row[i + 1] or 0) / n for i, c in enumerate(WEEKLY_FACTOR_COLS)}
    worst = min(ratios, key=ratios.get)
    return {"n": n, "ratios": ratios,
            "min_ratio": ratios[worst], "worst_factor": worst}


def _extend_start_by_coverage(start_date: str,
                              available: list,
                              threshold: float = WEEKLY_COVERAGE_MIN) -> tuple:
    """
    覆盖率守卫：若窗口起点「上一周（上一个可用截面）」的因子覆盖率不足 threshold，
    则把起点向前顺延至该周；连续不足时持续顺延，直到某周达标或已到可用序列开头。

    目的：避免把「只写了部分因子 / 只写了部分股票」的周当作已完成，导致漏周。

    返回 (新的 start_date, 顺延记录列表)；记录元素含被纳入的周、最小覆盖率与最差因子。
    """
    extended = []
    while True:
        prevs = [t for t in available if t < start_date]
        if not prevs:
            break
        prev = prevs[-1]
        cov = _cross_section_coverage(prev)
        if cov["min_ratio"] >= threshold:
            break
        worst = cov["worst_factor"]
        extended.append({
            "date": prev,
            "min_ratio": round(cov["min_ratio"], 4),
            "rows": cov["n"],
            "worst_factor": worst,
            "worst_ratio": round(cov["ratios"].get(worst, 0.0), 4) if worst else 0.0,
        })
        start_date = prev
    return start_date, extended


def _last_week_end(upto: str) -> str:
    """返回 upto（YYYYMMDD）所在周（含）之前最后一个周五，作为「最新周」参照。"""
    d = datetime.strptime(upto, "%Y%m%d").date()
    while d.weekday() != 4:  # 4 = Friday
        d = d - timedelta(days=1)
    return d.strftime("%Y%m%d")


def _check_factor_dependencies(end_date: str) -> dict:
    """
    因子依赖预检：打印基础数据最新日期与可用截面末值，判断是否就绪。

    就绪判定：可用截面（get_all_date 末值）应 >= 最新周（end_date 所在周的最后一个周五）。
    落后时仅告警、不中断，提示先执行基础数据周更（data_fetch.update_weekly）。
    """
    available = get_all_date() or []
    available_last = available[-1] if available else None

    with get_session() as session:
        db_row = (
            session.query(StockDailyBasic.trade_date)
            .filter(StockDailyBasic.trade_date.isnot(None))
            .order_by(StockDailyBasic.trade_date.desc())
            .first()
        )
        wi_row = (
            session.query(StockWeeklyIndicator.trade_date)
            .filter(StockWeeklyIndicator.trade_date.isnot(None))
            .order_by(StockWeeklyIndicator.trade_date.desc())
            .first()
        )
    db_max = db_row[0] if db_row else None
    wi_max = wi_row[0] if wi_row else None

    expected = _last_week_end(end_date)
    ready = bool(available_last and available_last >= expected)

    print("-" * 66)
    print("因子依赖预检")
    print("-" * 66)
    print(f"  stock_daily_basic       最新: {db_max}")
    print(f"  stock_weekly_indicator  最新: {wi_max}")
    print(f"  可用因子截面末值        最新: {available_last}（期望 >= {expected}）")
    if available_last is None:
        print("  [告警] 无可用截面：请先执行基础数据周更 data_fetch.update_weekly()")
    elif not ready:
        print("  [告警] 可用截面落后于最新周：建议先执行基础数据周更 data_fetch.update_weekly()")
    elif db_max and wi_max and available_last < min(db_max, wi_max):
        print("  [告警] 三表最新日期不一致（交集被滞后表限制）：建议先补齐基础数据")
    else:
        print("  [就绪] 依赖数据已更新至最新周")
    print("-" * 66)
    return {
        "expected_week_end": expected,
        "available_last": available_last,
        "daily_basic_max": db_max,
        "weekly_indicator_max": wi_max,
        "ready": ready,
    }


def cal_factors_weekly(start_date: str | None = None,
                       end_date: str | None = None) -> dict:
    """
    每周增量重算当前已注册的 7 个因子（size / val_dv / val_ebs / vol / rvs /
    pft_roe / pft_margin），使 stock_factor 随基础数据同步推进。

    窗口：
      - start_date 缺省取 stock_factor 现有 max(trade_date)（含边界，重算无害）；
      - end_date   缺省取今天；两者均可显式传入以覆盖（便于小窗口试跑）。

    历史依赖延展（关键）：
      - 波动率因子需向前延展 VOL_LOOKBACK_WEEKS 周（12 周日均换手率），
        反转因子需向前延展 REV_LOOKBACK_WEEKS 周（rolling 窗口与 streak 状态）；
      - 延展一律在**因子函数内部**完成，本驱动**不**在窗口层面前移 start，
        从而保证所有因子的落库窗口严格保持 [start_date, end_date]、不改写历史存量。

    覆盖率守卫（仅当 start_date 缺省、由函数自动推导时生效）：
      - 若「上一周（上一个可用截面）」的 6 个守卫因子（WEEKLY_FACTOR_COLS）
        覆盖率不足 WEEKLY_COVERAGE_MIN（默认 90%；口径：该截面下每个因子列的
        非空股票数 / 该截面股票行数），即任一守卫因子未覆盖该截面 90% 的股票时，
        把窗口起点向前顺延至该周；
      - 连续不足时持续向前顺延，直到某周达标或已到可用序列开头；
      - 显式传入 start_date 时不启用该守卫，保持调用者意图。

    其他：
      - 调用前做依赖预检（每日指标 / 周K技术指标 / 可用截面末值），落后仅告警不中断；
      - 窗口内无可用截面时直接返回；
      - 每个因子独立 try/except，单因子失败不阻断其余因子；
      - 落库沿用 upsert_stock_factor，幂等可重复执行。

    返回：
      {
        "start": str, "end": str, "window_dates": int,
        "dependencies": {...},
        "factors": {name: {"ok": bool, "elapsed": float, "rows_delta": int}},
        "factor_max_date": str | None,
        "coverage_extended": [{date, min_ratio, rows, worst_factor, worst_ratio}],
      }
    """
    print("\n" + "#" * 66)
    print("# 每周因子增量更新 start")
    print("#" * 66)

    if end_date is None:
        end_date = datetime.now().strftime("%Y%m%d")

    # ---- 窗口起点解析：缺省取因子表现有最大日期（含边界），并做覆盖率守卫 ----
    available_all = get_all_date() or []
    coverage_extended: list = []
    if start_date is None:
        start_date = _stock_factor_max_date()
        if start_date is None:
            start_date = available_all[0] if available_all else None
            if start_date is not None:
                print(f"[cal_factors_weekly] stock_factor 无数据，"
                      f"从最早可用截面 {start_date} 起全量计算。")
        else:
            start_date, coverage_extended = _extend_start_by_coverage(
                start_date, available_all, WEEKLY_COVERAGE_MIN
            )
            if coverage_extended:
                detail = "、".join(
                    f"{e['date']}(最差={e['worst_factor']} {e['worst_ratio']:.1%})"
                    for e in coverage_extended
                )
                print(f"[cal_factors_weekly] 上一周因子覆盖率不足 "
                      f"{WEEKLY_COVERAGE_MIN:.0%}，窗口起点向前顺延至 {start_date}；"
                      f"顺延纳入: {detail}")

    if not start_date:
        print("[cal_factors_weekly] 无可用截面，退出。")
        return {"start": start_date, "end": end_date, "window_dates": 0,
                "dependencies": {}, "factors": {}, "factor_max_date": None,
                "coverage_extended": []}

    print(f"[cal_factors_weekly] 增量窗口（落库）: {start_date} ~ {end_date}")

    # ---- 依赖预检 ----
    deps = _check_factor_dependencies(end_date)

    # ---- 无新周短路 ----
    window_dates = [t for t in available_all if start_date <= t <= end_date]
    if not window_dates:
        print("[cal_factors_weekly] 窗口内无可用截面，无需重算（基础数据可能未更新）。")
        return {"start": start_date, "end": end_date, "window_dates": 0,
                "dependencies": deps, "factors": {},
                "factor_max_date": _stock_factor_max_date(),
                "coverage_extended": coverage_extended}
    print(f"[cal_factors_weekly] 窗口内可用截面 {len(window_dates)} 个"
          f"（{window_dates[0]} ~ {window_dates[-1]}）")

    # ---- 依次重算 WEEKLY_FACTORS 中当前注册的 7 个因子 ----
    results: dict = {}
    for name, fn in WEEKLY_FACTORS:
        print("\n" + "=" * 66)
        print(f"[cal_factors_weekly] 计算因子：{name}")
        print("=" * 66)
        t0 = time.time()
        c0 = _stock_factor_row_count()
        try:
            fn(start_date, end_date)
            c1 = _stock_factor_row_count()
            results[name] = {"ok": True, "elapsed": round(time.time() - t0, 2),
                             "rows_delta": c1 - c0}
        except Exception as e:
            results[name] = {"ok": False, "elapsed": round(time.time() - t0, 2),
                             "rows_delta": 0, "error": str(e)}
            print(f"[cal_factors_weekly] 因子 {name} 失败（已跳过，继续后续因子）：{e}")

    new_max = _stock_factor_max_date()

    # ---- 汇总 ----
    print("\n" + "=" * 66)
    print("每周因子增量更新 · 汇总")
    print("=" * 66)
    print(f"窗口: {start_date} ~ {end_date}（可用截面 {len(window_dates)} 个）")
    print(f"{'因子':<12}{'状态':<8}{'耗时(s)':<12}{'新增行数'}")
    print("-" * 66)
    for name, info in results.items():
        status = "OK" if info["ok"] else "FAIL"
        print(f"{name:<12}{status:<8}{info['elapsed']:<12}{info['rows_delta']}")
    print("-" * 66)
    expected = deps.get("expected_week_end")
    print(f"stock_factor.max(trade_date): {new_max}"
          + (f"（期望 >= {expected}）" if expected else ""))
    print("=" * 66)
    print("# 每周因子增量更新 end")
    print("#" * 66 + "\n")

    return {"start": start_date, "end": end_date, "window_dates": len(window_dates),
            "dependencies": deps, "factors": results, "factor_max_date": new_max,
            "coverage_extended": coverage_extended}


# ======================================================================
# 5. 本地测试入口（仅用于调试，直接 `python factor.py` 运行）
#    - 测试0：构造假截面数据，验证 cal_all_factors 骨架聚合与 13 列对齐。
#    - 测试1：调用真实 cal_size_factor()，逐交易日计算并落库规模因子。
#    - 测试2：分别调用真实 cal_val_dv_factor() / cal_val_ebs_factor()，逐周频计算并落库估值因子。
#    - 测试3：调用真实 cal_vol_factor()，逐周频截面计算并落库波动率因子。
#    - 测试4：调用真实 cal_rvs_factor()，逐周频计算并落库反转因子。
#    - 测试5：分别调用 cal_pft_roe_factor() / cal_pft_margin_factor()，
#            逐交易日计算并落库两个盈利因子。
#    - 测试6：调用真实 cal_growth_factor()，逐交易日计算并落库成长因子。
#    - 测试7：调用真实 cal_cash_factor()，逐交易日计算并落库现金因子。
# ======================================================================
if __name__ == "__main__":
    # 每周增量重算因子：自动解析窗口 → 依次调用 7 个已注册因子 → 汇总耗时/行数
    cal_factors_weekly()

    # ===================== 历史参考：旧测试块（保留备查，不再执行）=====================
    
    # ===================== 测试1：真实规模因子计算 =====================
    '''
    print("\n" + "=" * 70)
    print("测试1：调用真实 cal_size_factor() 逐交易日计算并落库")
    print("=" * 70)
    cal_size_factor()
    #cal_size_factor("20180601","20211231")
    print("测试1 完成：规模因子已写入 StockFactor 表。")
    
    
    # ===================== 测试2：真实估值因子计算 =====================
    print("\n" + "=" * 70)
    print("测试2：分别调用 cal_val_dv_factor() / cal_val_ebs_factor() 逐周频计算并落库")
    print("=" * 70)
    cal_val_dv_factor()
    #cal_val_ebs_factor()
    #cal_val_dv_factor("20180601","20211231")
    #cal_val_ebs_factor("20180601","20211231")
    print("测试2 完成：val_dv / val_ebs 已写入 StockFactor 表。")
    
    # ===================== 测试3：真实波动率因子计算 =====================
    print("\n" + "=" * 70)
    print("测试3：调用真实 cal_vol_factor() 逐周频截面计算并落库")
    print("=" * 70)
    cal_vol_factor()
    #cal_vol_factor("20180601","20211231")
    print("测试3 完成：波动率因子已写入 StockFactor 表。")
    
    # ===================== 测试4：真实反转因子计算 =====================
    print("\n" + "=" * 70)
    print("测试4：调用 cal_rvs_factor()  逐周频计算并落库")
    print("=" * 70)
    cal_rvs_factor()
    print("测试4 完成：rvs 已写入 StockFactor 表。")
    
    # ===================== 测试5：真实盈利因子计算 =====================
    print("\n" + "=" * 70)
    print("测试5：分别调用 cal_pft_roe_factor() / cal_pft_margin_factor()")
    print("=" * 70)
    cal_pft_roe_factor()
    cal_pft_margin_factor()
    #cal_pft_roe_factor("20180601","20211231")
    #cal_pft_margin_factor("20180601","20211231")
    print("测试5 完成：pft_roe / pft_margin 已写入 StockFactor 表。")
    
    # ===================== 测试6：真实成长因子计算 =====================
    print("\n" + "=" * 70)
    print("测试6：调用真实 cal_growth_factor() 逐交易日计算并落库成长因子")
    print("=" * 70)
    cal_growth_factor()
    #cal_growth_factor("20180601","20211231")
    print("测试6 完成：成长因子已写入 StockFactor 表。")
    
    # ===================== 测试7：真实现金因子计算 =====================
    print("\n" + "=" * 70)
    print("测试7：调用真实 cal_cash_factor() 逐交易日计算并落库现金因子")
    print("=" * 70)
    cal_cash_factor()
    #cal_cash_factor("20180601","20211231")
    print("测试7 完成：现金因子已写入 StockFactor 表。")
    '''
    

    
    
    
