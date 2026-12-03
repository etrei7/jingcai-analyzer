# -*- coding: utf-8 -*-
"""Edge 差值榜：把当日场次里「模型概率 − 市场隐含概率」分歧最大的选项排成一张表，
并把「同类场次（胜平负 × 赔率区间）历史命中率」贴在每一行旁边。

为什么单独做这张榜：
- 结算口径复核期，闸门把战绩存疑的玩法全部暂停，页面只给结论不给候选，
  用户无法判断"今天到底有没有一场值得看"；
- 单场卡片的 Edge 只是角落一行小字，散在 1.7 万像素的长列表里，无法横向比较；
- 校准早就把同类场次历史命中率算出来了，但只用于悄悄降级信心等级，从未展示，
  用户看不到"这个赔率区间历史上根本不赚钱"这条证据。

口径（核心指标与 analysis._pick_by_ev / calibration 一致，不引入新算法）：
- edge = 模型概率 − 市场隐含概率（两者同为 100% 归一化口径，单位百分点）；
- EV = p·odds − 1；凯利 f = (p·odds − 1) / (odds − 1)；
- 可下注门槛：1.01 < odds ≤ 8、p ≥ 10%、f > 1%，与 _pick_by_ev 同参；
- 已开赛、模型概率缺失、赔率缺失的场次不进榜；
- 排序：可下注优先 → 凯利降序 → edge 降序；
- 队名展示统一走 team_alias.canon + team_names，解析不出中文时保留原名并标 name_unresolved；
- 异常口径与 daily_report 一致：分歧 ≥ 50pp、EV > 50%、赔率 > 20 倍一律不可下注。

本模块只做聚合展示，不改结论、不写数据库。
"""
import re
import unicodedata

MIN_PROB = 0.10      # 概率下限：低于 10% 的选项样本太稀，无法长期验证
MAX_ODDS = 8.0       # 赔率上限：再往上分歧多半是信息差或状态突变，不是实力差
MIN_KELLY = 0.01     # 凯利分数下限：低于 1% 不值得占用资金

# 异常判定必须与每日报告同口径：daily_report 对「模型价值(best_edge)」和
# 「价值盘正期望(edge_pct)」都用同一个常量 50 作为异常门槛。这里直接复用，
# 避免出现「榜单说可下注、日报说价值异常」的两套结论。
try:
    from daily_report import _ANOMALY_EDGE as ANOMALY_EDGE_PP
except Exception:  # 日报模块异常时保持同一默认值，榜单不能因此拖垮
    ANOMALY_EDGE_PP = 50.0

# 正期望（EV）与概率差共用 50 这条线：线上 41.6pp / EV +169.7% 的场次
# 单看 pp 差还没到 50，但 EV 已远超 50%，必须按异常拦下。
ANOMALY_EV_PCT = ANOMALY_EDGE_PP
# 赔率绝对上限：超过 20 倍已不是实力分歧，是数据错配/冷门噪声。
ANOMALY_ODDS = 20.0

DEFAULT_LIMIT = 8

_OPTIONS = (
    ('win', '胜', 'win_odds'),
    ('draw', '平', 'draw_odds'),
    ('lose', '负', 'lose_odds'),
)

_OPTION_ORDER = {'胜': 0, '平': 1, '负': 2}


# ===== 队名归一 =====
# 线上 Bzzoiro 事件名与竞彩中文名混排（如 "Borussia M'gladbach"）。展示层
# 统一走 team_alias.canon；canon 未覆盖的再做一次保守归一（大小写、变音符号、
# 标点、俱乐部前后缀），仍无法解析时保留原名并标 name_unresolved。
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')

# 只剥离明确的俱乐部类型词，避免误伤队名主体（如 "FC"、"Sønderjyske Fodbold" 的 Fodbold）。
_CLUB_TOKENS = frozenset((
    'fc', 'cf', 'afc', 'sc', 'ac', 'cd', 'ca', 'as', 'ss', 'ssc', 'us', 'ud',
    'sv', 'vfl', 'vfb', 'tsg', 'fsv', 'fk', 'sk', 'bk', 'if', 'ff', 'fodbold',
))

# NFKD 不会分解 ø/ł/đ/ß/æ/œ，这里补一张小表，避免同一队名因字母写法不同对不上。
_TRANSLIT = str.maketrans({
    'ø': 'o', 'ł': 'l', 'đ': 'd', 'ß': 'ss', 'æ': 'ae', 'œ': 'oe',
})

_NAME_INDEX = None


def _has_cjk(s):
    """是否含中日韩统一表意文字——用来判断队名是否已经是中文。"""
    return bool(_CJK_RE.search(s or ''))


def _norm_name(s):
    """队名归一：去变音符号、转小写、标点当分隔符、压缩空白。"""
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().translate(_TRANSLIT)
    s = re.sub(r"[.'’`/\-]", ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _name_variants(name):
    """生成用于查表的候选形式：全名、去前缀、去后缀。

    只做规则明确的剥离，不做编辑距离模糊匹配，避免把两支不同球队混成一支。
    """
    n = _norm_name(name)
    if not n:
        return []
    out = [n]
    toks = n.split(' ')
    i = 0
    while i < len(toks) and (toks[i].isdigit() or toks[i] in _CLUB_TOKENS):
        i += 1
    if 0 < i < len(toks):
        out.append(' '.join(toks[i:]))
    j = len(toks)
    while j > 1 and toks[j - 1] in _CLUB_TOKENS:
        j -= 1
    if j < len(toks):
        out.append(' '.join(toks[:j]))
    return out


def _name_index():
    """team_names 的中文库 -> 归一化索引；同一形式对应多个中文名时视为歧义。"""
    global _NAME_INDEX
    if _NAME_INDEX is not None:
        return _NAME_INDEX
    idx = {}
    try:
        from team_names import TEAM_NAME_CN
    except Exception:
        TEAM_NAME_CN = {}
    for en, cn in (TEAM_NAME_CN or {}).items():
        for v in _name_variants(en):
            if v not in idx:
                idx[v] = cn
            elif idx[v] != cn:
                idx[v] = None  # 歧义，宁可不解析
    _NAME_INDEX = idx
    return idx


def _resolve_team(name):
    """返回 (展示名, 是否未解析)。

    优先 team_alias.canon（含人工/学习别名），其次归一化后的中文库。
    仍解析不出中文时保留 Bzzoiro 原名，由调用方标 name_unresolved。
    """
    raw = (name or '').strip()
    if not raw:
        return '', False
    try:
        from team_alias import canon
        resolved = (canon(raw) or '').strip()
    except Exception:
        resolved = ''
    if not resolved:
        resolved = raw
    if _has_cjk(resolved):
        return resolved, False
    idx = _name_index()
    for v in _name_variants(raw):
        cn = idx.get(v)
        if cn:
            return cn, False
    return raw, True


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _segment_for(odds):
    """同类场次历史命中率（胜平负 × 赔率区间）。样本不足时返回 None。"""
    try:
        from calibration import _odds_bucket, get_calibration
    except Exception:
        return None
    try:
        bucket = _odds_bucket(odds)
        if not bucket:
            return None
        cal = get_calibration() or {}
        seg = (cal.get('segments') or {}).get('1X2|' + bucket)
        n_min = cal.get('min_seg') or 30
        if not seg or seg.get('n', 0) < n_min:
            return None
        return {
            'play': '1X2',
            'bucket': bucket,
            'n': seg['n'],
            'hit_rate': seg['hit_rate'],
            'ci_low': seg.get('ci_low'),
            'ci_high': seg.get('ci_high'),
            'required_rate': seg['required_rate'],
            'edge': seg['edge'],
            'roi': seg.get('roi'),
            'roi_low': seg.get('roi_low'),
            'roi_high': seg.get('roi_high'),
        }
    except Exception:
        return None


def _assess(p_model, p_market, odds, f, ev, edge_pp):
    """返回 (blocked_reasons, is_anomaly)。

    基础门槛与 analysis._pick_by_ev 同参；异常判定复用 daily_report._ANOMALY_EDGE：
    - 模型与市场概率差 >= 50pp；
    - EV > 50%（线上 41.6pp / +169.7% 的场次就是被这一条拦住）；
    - 赔率 > 20 倍（已超出"实力分歧"能解释的范围）。
    异常项一律不可下注，原因写进 blocked_reasons，页面据此标"仅观察"。
    """
    reasons = []
    anomaly = False
    if odds > ANOMALY_ODDS:
        reasons.append('赔率异常(>%g)，疑数据错配' % ANOMALY_ODDS)
        anomaly = True
    elif odds > MAX_ODDS:
        reasons.append('赔率超过 %g 倍，分歧无法用实力解释' % MAX_ODDS)
    if p_market <= 0:
        reasons.append('市场隐含概率缺失，无法比较')
    if p_model < MIN_PROB * 100:
        reasons.append('模型概率低于 %d%%，样本太稀' % round(MIN_PROB * 100))
    if f <= MIN_KELLY:
        reasons.append('凯利分数 ≤ %g%%，不值得占用资金' % round(MIN_KELLY * 100))
    # 双向分歧都算异常：榜单看的是分歧绝对值，模型严重低估同样是数据对不上。
    if abs(edge_pp) >= ANOMALY_EDGE_PP:
        reasons.append('模型与市场分歧过大(≥%gpp)，疑数据错配' % ANOMALY_EDGE_PP)
        anomaly = True
    if ev > 0 and ev * 100 > ANOMALY_EV_PCT:
        reasons.append('EV 异常(+%.1f%%)，疑数据错配' % (ev * 100))
        anomaly = True
    return reasons, anomaly


def _candidates(match):
    """把一场比赛拆成 胜/平/负 三个候选，带上展示与筛选需要的字段。"""
    mp = match.get('model_prob') or {}
    mk = match.get('market_prob') or {}
    kelly = match.get('kelly') or {}
    out = []
    for key, label, odds_key in _OPTIONS:
        odds = _num(match.get(odds_key))
        p_model = _num(mp.get(key))
        p_market = _num(mk.get(key))
        if odds <= 1.01 or p_model <= 0:
            continue
        p = p_model / 100.0
        ev = round(p * odds - 1.0, 4)
        f = round(ev / (odds - 1.0), 4) if odds > 1.01 else -9.0
        if f <= -9.0:
            continue
        edge_pp = round(p_model - p_market, 1)
        reasons, anomaly = _assess(p_model, p_market, odds, f, ev, edge_pp)
        out.append({
            'option': label,
            'option_key': key,
            'model_prob': round(p_model, 1),
            'market_prob': round(p_market, 1),
            'edge_pp': edge_pp,
            'odds': round(odds, 2),
            'ev': ev,
            'kelly': f,
            'actionable': not reasons,
            'anomaly': anomaly,
            'blocked_reasons': reasons,
        })
    return out


def _match_row(match, cand):
    """一行榜：比赛信息 + 选中候选 + 同类场次命中率。"""
    seg = _segment_for(cand['odds'])
    home, home_unresolved = _resolve_team(match.get('home_team'))
    away, away_unresolved = _resolve_team(match.get('away_team'))
    return {
        'match_id': match.get('match_id') or '',
        'home_team': home,
        'away_team': away,
        # 保留 Bzzoiro 事件名，便于排查"榜单队名与竞彩对不上"的场次
        'home_team_original': match.get('home_team') or '',
        'away_team_original': match.get('away_team') or '',
        'home_name_unresolved': home_unresolved,
        'away_name_unresolved': away_unresolved,
        'name_unresolved': bool(home_unresolved or away_unresolved),
        'league': match.get('league') or '',
        'match_time': match.get('match_time') or match.get('time') or '',
        'confidence_level': match.get('confidence_level') or '',
        'option': cand['option'],
        'option_key': cand['option_key'],
        'model_prob': cand['model_prob'],
        'market_prob': cand['market_prob'],
        'edge_pp': cand['edge_pp'],
        'odds': cand['odds'],
        'ev': cand['ev'],
        'kelly': cand['kelly'],
        'actionable': cand['actionable'],
        'anomaly': cand.get('anomaly', False),
        'blocked_reasons': cand['blocked_reasons'],
        'segment': seg,
        # 同类场次历史命中率是否低于盈亏平衡（展示用，不改结论）
        'segment_warn': bool(seg and seg.get('edge', 0) < 0),
        'model_version': (match.get('model') or {}).get('version') or '',
    }


def build_board(matches, limit=DEFAULT_LIMIT, include_blocked=True):
    """构造 Edge 差值榜。

    matches: analyze_matches() 的结果列表（已含 model_prob / market_prob / kelly）
    limit:   榜单长度上限（可下注的优先占位）
    include_blocked: 是否把不合格但分歧大的场次也列出来（标注"仅观察"）

    返回 {'rows': [...], 'summary': {...}, 'note': '...'}
    """
    rows = []
    seen = 0
    for match in matches or []:
        if not isinstance(match, dict):
            continue
        if match.get('started'):
            continue
        if not (match.get('model_prob') and match.get('market_prob')):
            continue
        cands = _candidates(match)
        if not cands:
            continue
        seen += 1
        # 每场只占一行：优先「可下注且凯利最高」，否则退化为凯利最高者
        ok = [c for c in cands if c['actionable']]
        pool = ok or cands
        cand = max(pool, key=lambda c: (c['kelly'], c['edge_pp']))
        if not ok and not include_blocked:
            continue
        rows.append(_match_row(match, cand))

    actionable = [r for r in rows if r['actionable']]
    if actionable:
        rows.sort(key=lambda r: (not r['actionable'],
                                 -r['kelly'],
                                 -r['edge_pp'],
                                 _OPTION_ORDER.get(r['option'], 9)))
    else:
        rows.sort(key=lambda r: (-r['kelly'], -r['edge_pp']))
    rows = rows[:max(1, int(limit or DEFAULT_LIMIT))]

    n_act = len([r for r in rows if r['actionable']])
    n_anom = len([r for r in rows if r.get('anomaly')])
    avg_edge = (round(sum(r['edge_pp'] for r in actionable) / len(actionable), 1)
                if actionable else 0.0)
    anomaly_note = ('异常口径与每日报告一致：分歧 ≥%gpp 或 EV >%g%% 的场次标为仅观察。'
                    % (ANOMALY_EDGE_PP, ANOMALY_EV_PCT))
    return {
        'rows': rows,
        'summary': {
            'evaluated': seen,
            'listed': len(rows),
            'actionable': n_act,
            'blocked': len(rows) - n_act,
            'anomaly': n_anom,
            'avg_edge_pp': avg_edge,
            'min_prob': round(MIN_PROB * 100, 1),
            'max_odds': MAX_ODDS,
            'min_kelly': MIN_KELLY,
            'anomaly_edge_pp': ANOMALY_EDGE_PP,
            'anomaly_ev_pct': ANOMALY_EV_PCT,
        },
        # 2026-11-23 之前的同类场次样本含前视风险（当时赔率未按开赛时点落库），
        # 复盘闸门对此已做暂停处理；榜单沿用同一口径，必须把风险写在明面上。
        'note': '同类场次命中率含 2026-11-23 之前的样本，存在前视风险，仅作参考；'
                '榜单不含已开赛场次。本榜只表示模型与市场的分歧大小，不是投注建议；'
                '玩法是否可用以首屏决策条为准。' + anomaly_note,
    }
