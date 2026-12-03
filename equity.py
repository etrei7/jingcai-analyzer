"""资金曲线与回撤统计（只读，供 /api/equity 之类接口读取）。

为什么单独成模块：战绩面板只回答「命中率 / ROI 是多少」，回答不了
「一路走过来资金怎么波动的、最惨时回撤多少、连亏过几场」。这三件事决定用户
敢不敢按系统给的金额下注，也决定 Kelly 建议值不值得信。

统计口径与 backtest.compute_summary 保持一致，避免两个面板对不上：
- 只算竞彩官方场次（jingcai=True）；
- 只算真实赔率（estimated 不为真），估算赔率玩法（比分/半全场）不进曲线，
  否则模型估算的高赔率会把曲线画成假的；
- 只累计已结算的 win/lose：void 退还本金、无盈亏，画进去会制造假的横盘；
- 本金基准 1000（START_BANKROLL），bankroll = 1000 + 累计盈亏；
- 按「结算日」聚合，一天一个点，避免一天几十注把曲线画成锯齿。

只读模块：不写库、不改任何业务状态。
"""
from datetime import datetime

START_BANKROLL = 1000.0

_DT_FMTS = ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d')


def _equity_dt(value):
    """把 bt_bets.settled_at 解析成 datetime（容忍 'T' 分隔与无秒格式），失败返回 None。"""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip().replace('T', ' ')[:19]
    for fmt in _DT_FMTS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _equity_since(period):
    """复用 backtest 的档位定义（'7d'/'30d'/'90d'），避免两处口径分叉。"""
    try:
        from backtest import _period_cutoff
        return _period_cutoff(period)
    except Exception:
        return None


def _empty_summary(period, model_name):
    return {
        'period': (period or 'all'),
        'model_name': (model_name or ''),
        'start_bankroll': START_BANKROLL,
        'n_bets': 0,
        'n_days': 0,
        'total_stake': 0.0,
        'total_pnl': 0.0,
        'roi': 0.0,
        'final_bankroll': START_BANKROLL,
        'max_drawdown_pct': 0.0,
        'longest_loss_streak': 0,
        'best_day': None,
        'worst_day': None,
    }


def curve(period='all', model_name=None):
    """返回资金曲线与回撤摘要。

    参数：
      period: 'all' | '7d' | '30d' | '90d'（非法值按 'all' 处理）；
      model_name: 按 bt_bets.model_version 过滤（参数名沿用 compute_summary 的习惯）。
                  旧数据该列为空，传具体版本时这些注单会被排除；None/''/'all' 表示全部。

    返回：
      {
        'points': [{'date', 'stake_cum', 'pnl_cum', 'bankroll',
                    'drawdown_pct', 'bets', 'day_pnl'}],
        'summary': {'period', 'model_name', 'start_bankroll', 'n_bets', 'n_days',
                    'total_stake', 'total_pnl', 'roi', 'final_bankroll',
                    'max_drawdown_pct', 'longest_loss_streak',
                    'best_day', 'worst_day'}
      }

    回撤口径：
      - points[].drawdown_pct 是「按日收盘」的回撤，用于画图；
      - summary.max_drawdown_pct 是「按每注结算后权益」的真回撤（浮动更低点），
        两者可能不同，真回撤一定 >= 收盘回撤。
      空数据时 points 为空列表、summary 全 0、best/worst_day 为 None，不抛异常。
    """
    from sqlalchemy import or_
    from backtest_models import BtBet, db

    out = {'points': [], 'summary': _empty_summary(period, model_name)}

    want_model = (model_name or '').strip()
    if want_model.lower() in ('all', '全部'):
        want_model = ''

    q = db.session.query(
        BtBet.settled_at, BtBet.stake, BtBet.pnl, BtBet.outcome, BtBet.odds,
    ).filter(
        BtBet.outcome.in_(('win', 'lose')),
        BtBet.jingcai.is_(True),
        or_(BtBet.estimated.is_(None), BtBet.estimated.is_(False)),
    )
    if want_model:
        q = q.filter(BtBet.model_version == want_model)

    cutoff = _equity_since(period)
    if cutoff:
        # settled_at 是格式统一的字符串列，直接把时间窗下推到 SQL，少读行
        q = q.filter(BtBet.settled_at >= cutoff.strftime('%Y-%m-%d %H:%M:%S'))

    # 只取需要的 5 列（entity 全量水合在注单多时很慢）
    rows = q.order_by(BtBet.settled_at.asc()).all()

    items = []
    for settled_at, stake, pnl, outcome, odds in rows:
        dt = _equity_dt(settled_at)
        if dt is None:
            continue        # 没有结算时间就无法归到某一天，宁可不画
        if cutoff and dt < cutoff:
            continue
        items.append({
            'dt': dt,
            'day': dt.strftime('%Y-%m-%d'),
            'stake': float(stake or 1.0),
            'pnl': float(pnl or 0.0),
            'outcome': outcome or '',
        })
    items.sort(key=lambda x: x['dt'])

    if not items:
        return out

    # 1) 按天聚合（一天的盈亏合成一个点）
    days = {}
    for it in items:
        d = days.setdefault(it['day'], {'pnl': 0.0, 'stake': 0.0, 'bets': 0,
                                        'wins': 0, 'losses': 0})
        d['pnl'] += it['pnl']
        d['stake'] += it['stake']
        d['bets'] += 1
        if it['outcome'] == 'win':
            d['wins'] += 1
        else:
            d['losses'] += 1

    # 2) 日线：累计投入 / 累计盈亏 / 权益 / 收盘回撤
    points = []
    stake_cum = 0.0
    pnl_cum = 0.0
    peak_close = START_BANKROLL
    for day in sorted(days):
        d = days[day]
        stake_cum += d['stake']
        pnl_cum += d['pnl']
        bankroll = START_BANKROLL + pnl_cum
        if bankroll > peak_close:
            peak_close = bankroll
        dd_close = (peak_close - bankroll) / peak_close * 100 if peak_close > 0 else 0.0
        points.append({
            'date': day,
            'stake_cum': round(stake_cum, 2),
            'pnl_cum': round(pnl_cum, 2),
            'bankroll': round(bankroll, 2),
            'drawdown_pct': round(dd_close, 2),
            'bets': d['bets'],
            'day_pnl': round(d['pnl'], 2),
        })

    # 3) 逐注权益：算真回撤与最长连亏
    equity = START_BANKROLL
    peak = START_BANKROLL
    max_dd = 0.0
    max_dd_date = ''
    loss_streak = 0
    longest_streak = 0
    for it in items:
        equity += it['pnl']
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
            max_dd_date = it['day']
        if it['outcome'] == 'lose':
            loss_streak += 1
            if loss_streak > longest_streak:
                longest_streak = loss_streak
        else:
            loss_streak = 0

    total_stake = sum(it['stake'] for it in items)
    total_pnl = sum(it['pnl'] for it in items)
    best_day = None
    worst_day = None
    for day in sorted(days):
        d = days[day]
        card = {'date': day, 'pnl': round(d['pnl'], 2), 'stake': round(d['stake'], 2),
                'bets': d['bets'], 'wins': d['wins'], 'losses': d['losses']}
        if best_day is None or card['pnl'] > best_day['pnl']:
            best_day = card
        if worst_day is None or card['pnl'] < worst_day['pnl']:
            worst_day = card

    out['points'] = points
    out['summary'] = {
        'period': (period or 'all'),
        'model_name': want_model,
        'start_bankroll': START_BANKROLL,
        'n_bets': len(items),
        'n_days': len(points),
        'total_stake': round(total_stake, 2),
        'total_pnl': round(total_pnl, 2),
        'roi': round(total_pnl / total_stake * 100, 2) if total_stake else 0.0,
        'final_bankroll': round(START_BANKROLL + total_pnl, 2),
        'max_drawdown_pct': round(max_dd, 2),
        'max_drawdown_date': max_dd_date,
        'longest_loss_streak': longest_streak,
        'best_day': best_day,
        'worst_day': worst_day,
    }
    return out
