"""CLV（Closing Line Value，收盘线价值）统计——只读。

CLV 是什么：同一个选项，你下注时拿到的赔率 vs 临场收盘赔率。
    clv_pct = (下注赔率 / 收盘赔率 - 1) * 100
为正说明你拿到的价格比临场更好（赢在起跑线），为负说明市场后来更看好它、
你拿贵了。命中率短期噪声极大，CLV 才是判断「模型/信息是否真有优势」的指标，
也是本系统「价值盘 edge」能不能落地的最终验尸报告。

收盘价来源（按优先级，全部要求是「临场价」而不是「下注时的价」）：
1) instance/odds_snapshots.json 的 last —— 浏览器每轮刷新都会覆盖它，
   所以它是该场最后一次被看到的价格，最接近临场（来源标记 json_last）；
2) bt_odds_snapshots 里**晚于下注时间**的快照（来源标记 db_later_snapshot）。
   注意：现有流水线每场只在首次记录时写一条快照，那条就是下注价本身，
   拿它算 CLV 等于自己和自己比（恒等于 0），所以必须要求快照时间晚于下注时间。
两者都没有、或时间对不上 → 该注单记为「缺少收盘价」，**不猜、不填、不当事后诸葛**。

只支持能映射到胜平负三项赔率的玩法（1X2 / VAL 的 H/D/A）。
让球、总进球、比分、半全场的收盘价无法从现有数据源还原，记为 unsupported_play，
不参与均值，避免用 1X2 的收盘价去冒充别的玩法。

只读模块：不写库、不改快照。
"""
from datetime import datetime, timedelta

# 只接受「结算前 72 小时内」的带时间戳快照：再早的价不能算收盘价
CLOSING_WINDOW_HOURS = 72
# 快照时间晚于下注时间多少秒才算「后来的价格」
_SAME_MOMENT_SECONDS = 60
# 详情列表上限，避免接口一次吐几千行
_DETAIL_LIMIT = 200
# 单次 IN 查询的最大 match_id 数（SQLite 变量数上限 999，留余量）
_IN_CHUNK = 400

_PICK_COL = {'H': 1, 'D': 2, 'A': 3}
_PLAY_SUPPORTED = ('1X2', 'VAL')
_DT_FMTS = ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d')


def _clv_dt(value):
    """解析 'YYYY-MM-DD[ T]HH:MM[:SS]' 形式的时间；失败返回 None。"""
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


def _month_day_dt(text, ref):
    """'11-23 19:50'（无年份）→ datetime：按 ref 就近推断年份（前后各一年取最近）。"""
    if not text or ref is None:
        return None
    s = str(text).strip()
    md = None
    for fmt in ('%m-%d %H:%M', '%m-%d'):
        try:
            md = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    if md is None:
        return None
    best = None
    for year in (ref.year - 1, ref.year, ref.year + 1):
        try:
            cand = md.replace(year=year)
        except ValueError:
            continue        # 2-29 落在非闰年
        delta = abs((ref - cand).total_seconds())
        if best is None or delta < best[0]:
            best = (delta, cand)
    return best[1] if best else None


def _clv_since(period):
    """复用 backtest 的档位定义（'7d'/'30d'/'90d'），保持和战绩面板同口径。"""
    try:
        from backtest import _period_cutoff
        return _period_cutoff(period)
    except Exception:
        return None


def _pick_odds(values, pick):
    """从 (h, d, a) 里按 pick 取对应赔率，无效返回 None。"""
    idx = _PICK_COL.get(str(pick or '').upper())
    if idx is None:
        return None
    v = values[idx - 1]
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _load_db_closings(match_ids):
    """一次性取这些场次的赔率快照，仅保留胜平负盘，返回 {match_id: (dt, h, d, a)} 的**最后一条**。

    用分块 IN + 只取 6 列，避免全表水合。
    """
    from backtest_models import BtOddsSnapshot, db

    ids = [str(m) for m in match_ids if m]
    out = {}
    for i in range(0, len(ids), _IN_CHUNK):
        chunk = ids[i:i + _IN_CHUNK]
        rows = db.session.query(
            BtOddsSnapshot.match_id, BtOddsSnapshot.market, BtOddsSnapshot.snapshot_time,
            BtOddsSnapshot.home_odds, BtOddsSnapshot.draw_odds, BtOddsSnapshot.away_odds,
        ).filter(BtOddsSnapshot.match_id.in_(chunk)).all()
        for mid, market, stime, h, d, a in rows:
            mk = str(market or '').upper()
            # 只要胜平负盘；让球盘(HA/AH)的 h/d/a 不是同一赔率体系，混用会造假
            if mk and mk not in ('1X2', 'HAD', 'WIN_DRAW_WIN'):
                continue
            dt = _clv_dt(stime)
            if dt is None:
                continue
            cur = out.get(mid)
            if cur is None or dt > cur[0]:
                out[mid] = (dt, h, d, a)
    return out


def _load_json_snapshots():
    """读 instance/odds_snapshots.json（浏览器刷新写入）。读不到返回 {}，不抛异常。"""
    try:
        import odds_tracker
        data = odds_tracker._load()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _json_closing(entry, pick, ref):
    """从 JSON 条目取收盘价，返回 (odds, dt) 或 (None, None)。"""
    if not isinstance(entry, dict):
        return None, None
    last = entry.get('last') or {}
    if not isinstance(last, dict):
        return None, None
    odds = _pick_odds((last.get('w'), last.get('d'), last.get('l')), pick)
    dt = _month_day_dt(last.get('time'), ref)
    return odds, dt


def clv_stats(period='all'):
    """CLV 汇总。

    返回：
      {
        'available': bool,            # 有没有算出至少一条 CLV
        'reason': '' | '缺少收盘价',   # available 为 False 时的原因
        'n': int,                     # 算出 CLV 的注单数
        'total_bets': int,            # 区间内参与评估的已结算竞彩注单（含不支持玩法）
        'evaluated': int,             # 属于可评估玩法（1X2/VAL）的注单数
        'coverage_pct': float,        # n / evaluated
        'mean_clv_pct': float,        # 平均 CLV（%），正=长期赢价
        'positive_share': float,      # CLV>0 的占比（%）
        'by_play': {'1X2': {...}, 'VAL': {...}},
        'closing_source': {'json_last': n, 'db_later_snapshot': n},
        'missing': {'no_snapshot': n, 'stale_snapshot': n,
                    'unsupported_play': n, 'no_odds': n},
        'detail': [{match_id, play_type, pick, bet_odds, close_odds,
                    clv_pct, source, settled_at}]   # 最多 200 条
      }
    空库/无收盘价时 available=False、mean_clv_pct=0、by_play={}，不抛异常。
    """
    from sqlalchemy import or_
    from backtest_models import BtBet, db

    res = {
        'available': False,
        'reason': '缺少收盘价',
        'n': 0,
        'total_bets': 0,
        'evaluated': 0,
        'coverage_pct': 0.0,
        'mean_clv_pct': 0.0,
        'positive_share': 0.0,
        'by_play': {},
        'closing_source': {'json_last': 0, 'db_later_snapshot': 0},
        'missing': {'no_snapshot': 0, 'stale_snapshot': 0,
                    'unsupported_play': 0, 'no_odds': 0},
        'detail': [],
    }

    q = db.session.query(
        BtBet.id, BtBet.match_id, BtBet.play_type, BtBet.pick,
        BtBet.odds, BtBet.settled_at, BtBet.created_at,
    ).filter(
        BtBet.outcome.in_(('win', 'lose')),
        BtBet.jingcai.is_(True),
        or_(BtBet.estimated.is_(None), BtBet.estimated.is_(False)),
    )
    cutoff = _clv_since(period)
    if cutoff:
        q = q.filter(BtBet.settled_at >= cutoff.strftime('%Y-%m-%d %H:%M:%S'))

    rows = q.order_by(BtBet.settled_at.asc()).all()
    if not rows:
        return res

    res['total_bets'] = len(rows)

    # 只有胜平负三项能映射收盘价；先把可评估的挑出来
    supported = []
    for bid, mid, play_type, pick, odds, settled_at, created_at in rows:
        ref = _clv_dt(settled_at)
        if ref is None:
            res['missing']['stale_snapshot'] += 1
            continue
        if str(play_type or '').upper() not in _PLAY_SUPPORTED or str(pick or '').upper() not in _PICK_COL:
            res['missing']['unsupported_play'] += 1
            continue
        try:
            bet_odds = float(odds) if odds else None
        except (TypeError, ValueError):
            bet_odds = None
        if not bet_odds or bet_odds <= 0:
            res['missing']['no_odds'] += 1
            continue
        supported.append({
            'id': bid, 'mid': str(mid or ''), 'play_type': str(play_type).upper(),
            'pick': str(pick or '').upper(), 'bet_odds': bet_odds,
            'ref': ref, 'created': _clv_dt(created_at), 'settled_at': settled_at,
        })

    res['evaluated'] = len(supported)
    if not supported:
        return res

    json_data = _load_json_snapshots()
    db_close = _load_db_closings([s['mid'] for s in supported])
    window = timedelta(hours=CLOSING_WINDOW_HOURS)

    vals = []
    for s in supported:
        close_odds = None
        source = ''

        # 1) 浏览器最后刷新价（最接近临场）
        entry = json_data.get(s['mid']) if json_data else None
        j_odds, j_dt = _json_closing(entry, s['pick'], s['ref'])
        if j_odds and (j_dt is None or abs((s['ref'] - j_dt).total_seconds()) <= window.total_seconds()):
            close_odds = j_odds
            source = 'json_last'

        # 2) 库里晚于下注时间的快照（必须晚于下注，否则就是下注价本身）
        if close_odds is None:
            snap = db_close.get(s['mid'])
            if snap:
                dt, h, d, a = snap
                later = s['created'] is not None and dt >= s['created'] + timedelta(seconds=_SAME_MOMENT_SECONDS)
                fresh = abs((s['ref'] - dt).total_seconds()) <= window.total_seconds()
                if later and fresh:
                    o = _pick_odds((h, d, a), s['pick'])
                    if o:
                        close_odds = o
                        source = 'db_later_snapshot'

        if close_odds is None:
            # 没有任何来源 → no_snapshot；有来源但时间对不上 → stale_snapshot
            snap = db_close.get(s['mid'])
            if (entry and isinstance(entry, dict) and entry.get('last')) or snap:
                res['missing']['stale_snapshot'] += 1
            else:
                res['missing']['no_snapshot'] += 1
            continue

        clv_pct = (s['bet_odds'] / close_odds - 1) * 100
        vals.append({
            'match_id': s['mid'],
            'play_type': s['play_type'],
            'pick': s['pick'],
            'bet_odds': round(s['bet_odds'], 3),
            'close_odds': round(close_odds, 3),
            'clv_pct': round(clv_pct, 2),
            'source': source,
            'settled_at': s['settled_at'],
        })
        res['closing_source'][source] = res['closing_source'].get(source, 0) + 1

    if not vals:
        return res

    n = len(vals)
    mean_clv = sum(v['clv_pct'] for v in vals) / n
    positive = sum(1 for v in vals if v['clv_pct'] > 0)

    by_play = {}
    for v in vals:
        row = by_play.setdefault(v['play_type'], {'n': 0, '_sum': 0.0, '_pos': 0})
        row['n'] += 1
        row['_sum'] += v['clv_pct']
        if v['clv_pct'] > 0:
            row['_pos'] += 1
    for pt, row in by_play.items():
        row['mean_clv_pct'] = round(row['_sum'] / row['n'], 2) if row['n'] else 0.0
        row['positive_share'] = round(row['_pos'] / row['n'] * 100, 1) if row['n'] else 0.0
        row.pop('_sum', None)
        row.pop('_pos', None)
        by_play[pt] = row

    detail = sorted(vals, key=lambda v: v['settled_at'] or '', reverse=True)[:_DETAIL_LIMIT]

    res.update({
        'available': True,
        'reason': '',
        'n': n,
        'coverage_pct': round(n / res['evaluated'] * 100, 1) if res['evaluated'] else 0.0,
        'mean_clv_pct': round(mean_clv, 2),
        'positive_share': round(positive / n * 100, 1),
        'by_play': by_play,
        'detail': detail,
    })
    return res
