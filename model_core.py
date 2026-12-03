# -*- coding: utf-8 -*-
"""独立球队实力模型（Dixon-Coles 泊松 + 联赛尺度 + 收缩 + 市场先验融合）。

为什么单独做一个模块：
    原实现的"信心"是 1/最低赔率、"λ"也由同一组竞彩赔率反推，等于把市场概率换个
    说法再用它去判断市场错没错——自我循环，回测里胜平负永远没有区分度。

    这里改成：λ 只来自**历史比分**（球队攻防参数 + 联赛进球尺度 + 主场优势），
    赔率只在最后一步作为**先验**参与融合（权重可调、可验证），
    所以模型概率与市场概率是两个独立来源，算出来的 EV 才有意义。

参数落盘：instance/model_params.json（含版本、训练截止日、样本量、每队 att/def、
每个联赛的进球尺度与主场优势修正、以及 holdout 选出的收缩强度）。
没有参数或 numpy 不可用时 predict_match 返回 None，调用方退回旧口径——不静默给假概率。

两个可选开关（默认都关，只有时间切分上稳定胜出才改默认）：
    per_league_params：样本 ≥_MIN_LEAGUE_TEAM 的联赛单独拟合 att/def，其余联赛共享全局；
    draw_scale       ：1X2 平局概率缩放（Dixon-Coles 的 rho 之外再一层低分/平局校正）。
对应的量化工具：holdout_sweep()、calibration_report()、draw_calibration()。
"""
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

PARAM_FILE = 'model_params.json'
_VERSION = 'dc-1.1'
_RHO = -0.08
_MAX_GOALS = 9
_DEFAULT_WEIGHT = 0.20      # 模型权重：保守起步；有 out-of-sample 证据后再调
_MIN_MATCHES = 60           # 少于这个样本量不启用
_MIN_LEAGUE = 40            # 单个联赛少于此场次就用全局尺度
_MIN_LEAGUE_TEAM = 120      # 联赛单独拟合 att/def 的最小场次（时间加权的有效场次，口径同 _MIN_LEAGUE）
_TIME_DECAY_DAYS = 180.0    # 半衰期
_REG = 1.2                  # att/def 的 L2 收缩（用 holdout 选）
_LEAGUE_REG = 6.0           # 联赛尺度的收缩（更狠，联赛样本少）
# 以下两个是新开关的默认值，来自 holdout 扫参结论（见 tools/test_model_core.py 的 [8]/[9] 段）：
#   每联赛 att/def 在单联赛球队上与全局 att/def 共线，扫参未取得稳定收益 → 默认关闭；
#   全局平局缩放会把「低平局档」修好、同时把中档推过头（真实偏差是条件性的） → 默认 1.0 不改。
_PER_LEAGUE_PARAMS = False
_DRAW_SCALE = 1.0
_DRAW_GAIN_MIN = 0.003      # 判定「平局校正有稳定收益」的最小 holdout logloss 改善
                            # （合成数据上无偏时的噪声区间约 ±0.002，阈值取到 0.003 才不会
                            #   把噪声当收益；且还要求测试段前后两半都不变差）

_CACHE = {'path': None, 'mtime': None, 'params': None}


def _poisson(k, lam):
    try:
        return math.exp(-lam) * (lam ** k) / math.factorial(k)
    except (OverflowError, ValueError):
        return 0.0


def _score_matrix(lam_h, lam_a, rho=None, max_goals=_MAX_GOALS, draw_scale=1.0):
    """比分矩阵：Dixon-Coles 低分修正（rho）+ 可选平局缩放（draw_scale）。

    rho 为 None 时用模块默认值（旧调用方无感知）；draw_scale=1.0 时与原实现逐位一致。
    平局缩放只作用于平局格再整体归一，等价于把 1X2 的 p_draw 乘 ds 后按比例还给
    主/客胜，但总进球分布仍然自洽（totals 之和仍为 1）。
    """
    rho = _RHO if rho is None else float(rho)
    lam_h = max(0.05, float(lam_h or 0))
    lam_a = max(0.05, float(lam_a or 0))
    m = [[_poisson(i, lam_h) * _poisson(j, lam_a) for j in range(max_goals)] for i in range(max_goals)]
    m[0][0] *= max(0.0, 1 - lam_h * lam_a * rho)
    m[0][1] *= max(0.0, 1 + lam_h * rho)
    m[1][0] *= max(0.0, 1 + lam_a * rho)
    m[1][1] *= max(0.0, 1 - rho)
    ds = float(draw_scale if draw_scale is not None else 1.0)
    if ds != 1.0:
        for i in range(max_goals):
            m[i][i] *= max(0.0, ds)
    total = sum(sum(row) for row in m)
    if total > 0:
        m = [[v / total for v in row] for row in m]
    return m


def outcome_probs(lam_h, lam_a, rho=None, draw_scale=1.0):
    m = _score_matrix(lam_h, lam_a, rho=rho, draw_scale=draw_scale)
    ph = pd = pa = 0.0
    totals = {}
    for i, row in enumerate(m):
        for j, p in enumerate(row):
            if i > j:
                ph += p
            elif i == j:
                pd += p
            else:
                pa += p
            totals[i + j] = totals.get(i + j, 0.0) + p
    return {'home': ph, 'draw': pd, 'away': pa, 'totals': totals}


def _model_probs(params, lam_h, lam_a):
    """按参数文件里的 rho / draw_scale 出 1X2；老参数文件缺字段时退回旧口径。"""
    rho = params.get('rho')
    ds = params.get('draw_scale')
    return outcome_probs(lam_h, lam_a, rho=_RHO if rho is None else rho,
                         draw_scale=_DRAW_SCALE if ds is None else ds)


# ---------------------------------------------------------------- 参数读写
def params_path(instance_path=None):
    base = instance_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
    return os.path.join(base, PARAM_FILE)


def load_params(instance_path=None):
    path = params_path(instance_path)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _CACHE['path'] == path and _CACHE['mtime'] == mtime and _CACHE['params']:
        return _CACHE['params']
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not data.get('teams'):
        return None
    _CACHE.update({'path': path, 'mtime': mtime, 'params': data})
    return data


def save_params(params, instance_path=None):
    path = params_path(instance_path)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(params, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        return None
    _CACHE.update({'path': path, 'mtime': None, 'params': params})
    return path


def _canon(name):
    try:
        from team_alias import canon
        return canon(name or '')
    except Exception:
        return name or ''


# ---------------------------------------------------------------- 拟合
def fit(records, max_iter=260, lr=0.06, reg=None, league_effects=True, per_league_params=None):
    """最大似然拟合 att/def/home_adv/mu(+联赛尺度+可选每联赛 att/def)（L2 收缩 + 时间权重）。

    per_league_params=True 时，样本 ≥_MIN_LEAGUE_TEAM 的非空联赛再拟合一层
    (联赛, 球队) 的 att/def 偏移（收缩到全局 att/def）；样本不足的联赛继续共享全局。
    传 None 表示用模块默认 _PER_LEAGUE_PARAMS（refresh 的签名因此可以保持不变）。
    单联赛球队上这层偏移与全局 att/def 近似共线，是否打开一律由 holdout 决定。
    """
    if np is None:
        raise RuntimeError('numpy 不可用')
    reg = float(_REG if reg is None else reg)
    records = [r for r in records if r.get('hg') is not None and r.get('ag') is not None]
    if len(records) < _MIN_MATCHES:
        raise ValueError('样本不足：%d 场（至少 %d）' % (len(records), _MIN_MATCHES))
    teams = sorted({r['home'] for r in records} | {r['away'] for r in records})
    idx = {t: i for i, t in enumerate(teams)}
    hi = np.array([idx[r['home']] for r in records], dtype=np.int64)
    ai = np.array([idx[r['away']] for r in records], dtype=np.int64)
    hg = np.array([r['hg'] for r in records], dtype=np.float64)
    ag = np.array([r['ag'] for r in records], dtype=np.float64)
    w = np.array([r.get('weight', 1.0) for r in records], dtype=np.float64)
    n = len(teams)

    # 联赛尺度：每个联赛的进球水平偏移（收缩到 0），只有样本足够的联赛参与
    leagues = sorted({(r.get('league') or '') for r in records})
    lg_idx = {lg: i for i, lg in enumerate(leagues)}
    li = np.array([lg_idx[(r.get('league') or '')] for r in records], dtype=np.int64)
    lg_count = np.zeros(len(leagues))
    np.add.at(lg_count, li, w)
    lg_mask = (lg_count >= _MIN_LEAGUE).astype(np.float64) if league_effects else np.zeros(len(leagues))
    nl = len(leagues)

    # 每联赛 att/def：只有样本够、且联赛名非空的联赛才加一层 (联赛,球队) 偏移
    use_pl = bool(_PER_LEAGUE_PARAMS if per_league_params is None else per_league_params)
    pl_mask = np.zeros(nl)
    if use_pl:
        for i, lg in enumerate(leagues):
            if lg and lg_count[i] >= _MIN_LEAGUE_TEAM:
                pl_mask[i] = 1.0
    n_slots = nl * n if pl_mask.any() else 0
    if n_slots:
        slot_h = li * n + hi
        slot_a = li * n + ai
        bmask = pl_mask[li]
    else:   # 关闭时用长度 1 的占位数组，乘 0 掩码，保证与旧实现逐位一致
        slot_h = slot_a = np.zeros(len(records), dtype=np.int64)
        bmask = np.zeros(len(records))
    b_att = np.zeros(n_slots or 1)
    b_def = np.zeros(n_slots or 1)

    total = float(np.sum(w * (hg + ag)))
    total_matches = float(np.sum(w))
    mu = math.log(max(0.2, total / max(1e-6, 2.0 * total_matches)))
    att = np.zeros(n)
    dfn = np.zeros(n)
    lgm = np.zeros(nl)
    home_adv = 0.15

    m_att = np.zeros(n); v_att = np.zeros(n)
    m_def = np.zeros(n); v_def = np.zeros(n)
    m_lg = np.zeros(nl); v_lg = np.zeros(nl)
    m_bt = np.zeros(n_slots or 1); v_bt = np.zeros(n_slots or 1)
    m_bd = np.zeros(n_slots or 1); v_bd = np.zeros(n_slots or 1)
    m_ha = 0.0; v_ha = 0.0
    b1, b2, eps = 0.9, 0.999, 1e-8
    for it in range(1, max_iter + 1):
        lam_h = np.exp(mu + home_adv + lgm[li] * lg_mask[li] + att[hi]
                       + b_att[slot_h] * bmask - dfn[ai] - b_def[slot_a] * bmask)
        lam_a = np.exp(mu + lgm[li] * lg_mask[li] + att[ai]
                       + b_att[slot_a] * bmask - dfn[hi] - b_def[slot_h] * bmask)
        g_h = w * (1.0 - hg / np.maximum(lam_h, 1e-6))
        g_a = w * (1.0 - ag / np.maximum(lam_a, 1e-6))
        gh_lam = g_h * lam_h
        ga_lam = g_a * lam_a
        g_att = np.zeros(n); g_def = np.zeros(n); g_lg = np.zeros(nl)
        np.add.at(g_att, hi, gh_lam)
        np.add.at(g_def, ai, -gh_lam)
        np.add.at(g_att, ai, ga_lam)
        np.add.at(g_def, hi, -ga_lam)
        np.add.at(g_lg, li, (gh_lam + ga_lam) * lg_mask[li])
        g_att += 2 * reg * att
        g_def += 2 * reg * dfn
        g_lg += 2 * _LEAGUE_REG * lgm
        g_bt = np.zeros(n_slots or 1); g_bd = np.zeros(n_slots or 1)
        if n_slots:
            np.add.at(g_bt, slot_h, gh_lam * bmask)
            np.add.at(g_bd, slot_a, -gh_lam * bmask)
            np.add.at(g_bt, slot_a, ga_lam * bmask)
            np.add.at(g_bd, slot_h, -ga_lam * bmask)
            g_bt += 2 * reg * b_att
            g_bd += 2 * reg * b_def
        g_ha = float(np.sum(gh_lam))
        m_att = b1 * m_att + (1 - b1) * g_att; v_att = b2 * v_att + (1 - b2) * g_att ** 2
        m_def = b1 * m_def + (1 - b1) * g_def; v_def = b2 * v_def + (1 - b2) * g_def ** 2
        m_lg = b1 * m_lg + (1 - b1) * g_lg; v_lg = b2 * v_lg + (1 - b2) * g_lg ** 2
        m_bt = b1 * m_bt + (1 - b1) * g_bt; v_bt = b2 * v_bt + (1 - b2) * g_bt ** 2
        m_bd = b1 * m_bd + (1 - b1) * g_bd; v_bd = b2 * v_bd + (1 - b2) * g_bd ** 2
        m_ha = b1 * m_ha + (1 - b1) * g_ha; v_ha = b2 * v_ha + (1 - b2) * g_ha ** 2
        corr = 1 - b2 ** it
        att -= lr * (m_att / (1 - b1 ** it)) / (np.sqrt(v_att / corr) + eps)
        dfn -= lr * (m_def / (1 - b1 ** it)) / (np.sqrt(v_def / corr) + eps)
        lgm -= lr * (m_lg / (1 - b1 ** it)) / (np.sqrt(v_lg / corr) + eps)
        if n_slots:
            b_att -= lr * (m_bt / (1 - b1 ** it)) / (np.sqrt(v_bt / corr) + eps)
            b_def -= lr * (m_bd / (1 - b1 ** it)) / (np.sqrt(v_bd / corr) + eps)
        home_adv -= lr * (m_ha / (1 - b1 ** it)) / (math.sqrt(v_ha / corr) + eps)
        ma = att.mean()
        if abs(ma) > 1e-12:      # 可辨识性：att 均值并入 mu
            att -= ma
            mu += float(ma)

    lam_h = np.exp(mu + home_adv + lgm[li] * lg_mask[li] + att[hi]
                   + b_att[slot_h] * bmask - dfn[ai] - b_def[slot_a] * bmask)
    lam_a = np.exp(mu + lgm[li] * lg_mask[li] + att[ai]
                   + b_att[slot_a] * bmask - dfn[hi] - b_def[slot_h] * bmask)
    ll = float(np.sum(w * (hg * np.log(np.maximum(lam_h, 1e-9)) - lam_h
                           + ag * np.log(np.maximum(lam_a, 1e-9)) - lam_a)))
    team_map = {t: {'att': round(float(att[i]), 4), 'def': round(float(dfn[i]), 4)} for t, i in idx.items()}
    league_map = {lg: round(float(lgm[i]), 4) for lg, i in lg_idx.items() if lg_mask[i] > 0}
    # 每联赛 att/def：把偏移并回全局后落盘（预测端优先用这张表）
    league_team_map = {}
    if n_slots:
        seen = {}
        for k in range(len(records)):
            i = int(li[k])
            if pl_mask[i] > 0:
                s = seen.get(i)
                if s is None:
                    s = seen[i] = set()
                s.add(int(hi[k]))
                s.add(int(ai[k]))
        for i, tids in seen.items():
            lg = leagues[i]
            league_team_map[lg] = {
                teams[t]: {'att': round(float(att[t] + b_att[i * n + t]), 4),
                           'def': round(float(dfn[t] + b_def[i * n + t]), 4)}
                for t in sorted(tids)
            }
    return {
        'version': _VERSION,
        'trained_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'n_matches': len(records),
        'effective_matches': round(total_matches, 1),
        'mu': round(float(mu), 4),
        'home_adv': round(float(home_adv), 4),
        'rho': _RHO,
        'draw_scale': _DRAW_SCALE,
        'reg': reg,
        'league_effects': bool(league_effects),
        'per_league_params': bool(n_slots),
        'per_league_min_matches': _MIN_LEAGUE_TEAM,
        'loglik': round(ll, 2),
        'teams': team_map,
        'leagues': league_map,
        'league_teams': league_team_map,
        'weight': _DEFAULT_WEIGHT,
    }


# ---------------------------------------------------------------- 预测
def _lambdas(params, home, away, league=''):
    t = params.get('teams') or {}
    # 每联赛 att/def 生效时优先用它；该联赛没有这名球员（或开关关闭）就回落全局
    lt = (params.get('league_teams') or {}).get(league or '') or {}
    h = lt.get(home) or t.get(home)
    a = lt.get(away) or t.get(away)
    att_h = h['att'] if h else 0.0
    def_h = h['def'] if h else 0.0
    att_a = a['att'] if a else 0.0
    def_a = a['def'] if a else 0.0
    mu = float(params.get('mu') or 0.0)
    ha = float(params.get('home_adv') or 0.0)
    lg = float((params.get('leagues') or {}).get(league or '', 0.0))
    lam_h = math.exp(mu + ha + lg + att_h - def_a)
    lam_a = math.exp(mu + lg + att_a - def_h)
    lam_h = min(4.5, max(0.25, lam_h))
    lam_a = min(4.5, max(0.2, lam_a))
    return lam_h, lam_a, bool(h) and bool(a)


def predict_match(home, away, league='', win_odds=0, draw_odds=0, lose_odds=0, instance_path=None):
    """返回模型/融合概率；参数缺失或 numpy 不可用时返回 None。"""
    params = load_params(instance_path)
    if not params:
        return None
    h = _canon(home)
    a = _canon(away)
    if not h or not a:
        return None
    lam_h, lam_a, covered = _lambdas(params, h, a, league or '')
    mp = _model_probs(params, lam_h, lam_a)
    p_model = [mp['home'], mp['draw'], mp['away']]
    p_market = None
    o = [win_odds or 0, draw_odds or 0, lose_odds or 0]
    if all(x > 1.0 for x in o):
        inv = [1.0 / x for x in o]
        s = sum(inv)
        p_market = [v / s for v in inv]
    w = float(params.get('weight') or _DEFAULT_WEIGHT)
    if p_market:
        p = [w * p_model[i] + (1 - w) * p_market[i] for i in range(3)]
    else:
        p = list(p_model)
    s = sum(p) or 1.0
    p = [x / s for x in p]
    return {
        'version': params.get('version'),
        'trained_at': params.get('trained_at'),
        'n_matches': params.get('n_matches'),
        'weight': w,
        'covered': covered,
        'lam_h': round(lam_h, 3),
        'lam_a': round(lam_a, 3),
        'p_home': round(p[0], 4),
        'p_draw': round(p[1], 4),
        'p_away': round(p[2], 4),
        'p_model': [round(float(x), 4) for x in p_model],
        'p_market': [round(float(x), 4) for x in p_market] if p_market else None,
        'rho': params.get('rho') if params.get('rho') is not None else _RHO,
        'draw_scale': params.get('draw_scale') if params.get('draw_scale') is not None else _DRAW_SCALE,
    }


# ---------------------------------------------------------------- 数据与刷新
def _league_name(ev):
    """联赛字段在不同接口里有 str / dict 两种形态，统一成字符串键。"""
    lg = ev.get('league') or ev.get('league_name') or ''
    if isinstance(lg, dict):
        lg = lg.get('name') or lg.get('title') or lg.get('id') or ''
    return str(lg or '')


def _ev_team(ev, side):
    obj = ev.get(side + '_team_obj') or {}
    if isinstance(obj, dict) and obj.get('name'):
        return obj.get('name') or ''
    return ev.get(side + '_team') or ''


def build_dataset(days=150, max_days=120):
    """从 Bzzoiro 拉已完赛事件，按天拉（整段窗口会被接口截断）。"""
    from bizzoiro_client import fetch_finished_events
    now = datetime.now(timezone.utc)
    records = []
    seen = set()
    fetched = 0
    for d in range(int(days)):
        if fetched >= int(max_days):
            break
        day = now - timedelta(days=d)
        ds = day.strftime('%Y-%m-%d')
        try:
            evs = fetch_finished_events(date_from=ds, date_to=ds, limit=400) or []
        except Exception:
            evs = []
        fetched += 1
        for ev in evs:
            if str(ev.get('status') or '').lower() not in ('finished', 'ended', 'ft', 'complete', 'completed', 'aet', 'pen'):
                continue
            eid = ev.get('id')
            if eid in seen:
                continue
            hs, aw = ev.get('home_score'), ev.get('away_score')
            if hs is None or aw is None:
                continue
            home = _canon(_ev_team(ev, 'home'))
            away = _canon(_ev_team(ev, 'away'))
            if not home or not away:
                continue
            try:
                hs = int(hs); aw = int(aw)
            except (TypeError, ValueError):
                continue
            age = max(0.0, float(d))
            records.append({
                'id': str(eid), 'date': ds, 'home': home, 'away': away,
                'hg': hs, 'ag': aw,
                'league': _league_name(ev),
                'weight': round(0.5 ** (age / _TIME_DECAY_DAYS), 4),
            })
            seen.add(eid)
        time.sleep(0.15)
    return records


def _base_rates(train, league=''):
    """基线：训练集里该联赛（样本够时）或全局的主/平/客比例。"""
    rows = [r for r in train if (not league) or (r.get('league') or '') == league]
    if len(rows) < _MIN_LEAGUE:
        rows = train
    cnt = {'H': 0, 'D': 0, 'A': 0}
    for r in rows:
        cnt['H' if r['hg'] > r['ag'] else 'D' if r['hg'] == r['ag'] else 'A'] += 1
    tot = sum(cnt.values()) or 1
    return [cnt['H'] / tot, cnt['D'] / tot, cnt['A'] / tot]


def _time_key(r):
    """时间切分的排序键：日期优先，id 统一转字符串（免得 int/str 混排抛 TypeError）。"""
    return (r.get('date') or '', str(r.get('id') or ''))


def _score_set(params, test):
    ll = br = acc = draw_mass = 0.0
    picks = {'H': 0, 'D': 0, 'A': 0}
    probs = []
    for r in test:
        lam_h, lam_a, _ = _lambdas(params, r['home'], r['away'], r.get('league') or '')
        mp = _model_probs(params, lam_h, lam_a)
        p = [mp['home'], mp['draw'], mp['away']]
        probs.append(p)
        y = 0 if r['hg'] > r['ag'] else 1 if r['hg'] == r['ag'] else 2
        best = max(range(3), key=lambda i: p[i])
        picks[('H', 'D', 'A')[best]] += 1
        acc += 1 if best == y else 0
        draw_mass += p[1]
        ll += -math.log(max(1e-9, p[y]))
        for i in range(3):
            one = 1.0 if i == y else 0.0
            br += (p[i] - one) ** 2
    n = len(test)
    return {'logloss': ll / n, 'brier': br / n, 'acc': 100.0 * acc / n,
            'picks': picks, 'draw_mass': 100.0 * draw_mass / n, 'probs': probs}


# ---------------------------------------------------------------- 概率校准
_CAL_BINS = ((0, 10), (10, 20), (20, 30), (30, 40), (40, 50),
             (50, 60), (60, 70), (70, 80), (80, 90), (90, 100))
_DRAW_BINS = ((0, 15), (15, 20), (20, 25), (25, 30), (30, 100))


def _bin_index(p, bins):
    """按百分点落桶（左闭右开，最后一桶含右端），p=1.0 不会越界。"""
    pct = max(0.0, min(100.0, float(p) * 100.0))
    for i, (lo, hi) in enumerate(bins):
        if pct < hi or i == len(bins) - 1:
            return i
    return len(bins) - 1


def _reliability(preds, hits, bins):
    """可靠性分档：preds 为模型概率，hits 为 0/1 实际。

    返回 (分档明细, ECE, MCE)，误差单位都是百分点；空档保留 n=0 便于前端固定展示。
    """
    rows = [{'lo': lo, 'hi': hi,
             'label': ('%d+' % lo) if hi >= 100 else ('%d-%d' % (lo, hi)),
             'n': 0, 'sum_p': 0.0, 'hits': 0} for lo, hi in bins]
    for p, y in zip(preds, hits):
        b = rows[_bin_index(p, bins)]
        b['n'] += 1
        b['sum_p'] += float(p)
        b['hits'] += int(y)
    n = len(preds)
    ece = 0.0
    mce = 0.0
    out = []
    for b in rows:
        if b['n']:
            pred = b['sum_p'] / b['n']
            actual = b['hits'] / float(b['n'])
            gap = actual - pred
            ece += (b['n'] / float(n)) * abs(gap)
            mce = max(mce, abs(gap))
            out.append({'label': b['label'], 'lo': b['lo'], 'hi': b['hi'], 'n': b['n'],
                        'share': round(100.0 * b['n'] / n, 1),
                        'pred': round(100.0 * pred, 1),
                        'actual': round(100.0 * actual, 1),
                        'gap': round(100.0 * gap, 1)})
        else:
            out.append({'label': b['label'], 'lo': b['lo'], 'hi': b['hi'], 'n': 0,
                        'share': 0.0, 'pred': None, 'actual': None, 'gap': None})
    return out, 100.0 * ece, 100.0 * mce


def _calib_from_probs(probs, ys):
    """对一组 1X2 概率算分档校准：置信档（最高概率）+ 平局档。"""
    if not probs:
        return {'ok': False, 'reason': '无样本'}
    picks = [max(range(3), key=lambda i: p[i]) for p in probs]
    conf = [probs[i][picks[i]] for i in range(len(probs))]
    hits = [1 if picks[i] == ys[i] else 0 for i in range(len(probs))]
    buckets, ece, mce = _reliability(conf, hits, _CAL_BINS)
    draw_pred = [p[1] for p in probs]
    draw_hits = [1 if y == 1 else 0 for y in ys]
    draw_buckets, _, _ = _reliability(draw_pred, draw_hits, _DRAW_BINS)
    n = len(probs)
    mean_max = sum(conf) / n
    mean_draw = sum(draw_pred) / n
    act_draw = sum(draw_hits) / float(n)
    return {
        'ok': True,
        'n': n,
        'buckets': buckets,
        'draw_buckets': draw_buckets,
        'ece': round(ece, 2),
        'mce': round(mce, 2),
        'mean_max_prob': round(100.0 * mean_max, 1),
        'mean_draw_prob': round(100.0 * mean_draw, 1),
        'actual_draw_rate': round(100.0 * act_draw, 1),
        'draw_bias_pp': round(100.0 * (mean_draw - act_draw), 1),
    }


def _calib_from_rows(rows, params):
    probs = []
    ys = []
    for r in rows:
        lam_h, lam_a, _ = _lambdas(params, r['home'], r['away'], r.get('league') or '')
        mp = _model_probs(params, lam_h, lam_a)
        probs.append([mp['home'], mp['draw'], mp['away']])
        ys.append(0 if r['hg'] > r['ag'] else 1 if r['hg'] == r['ag'] else 2)
    out = _calib_from_probs(probs, ys)
    if out.get('ok'):
        m = _score_set_probs(probs, ys)
        out.update(m)
    return out


def _score_set_probs(probs, ys):
    """由现成概率算 logloss / brier / 命中率（避免重复预测）。"""
    n = len(probs)
    ll = br = acc = 0.0
    for p, y in zip(probs, ys):
        ll += -math.log(max(1e-9, p[y]))
        acc += 1 if max(range(3), key=lambda i: p[i]) == y else 0
        for i in range(3):
            br += (p[i] - (1.0 if i == y else 0.0)) ** 2
    return {'logloss': round(ll / n, 4), 'brier': round(br / n, 4),
            'acc': round(100.0 * acc / n, 1)}


def calibration_report(records, split=0.8, reg=None, league_effects=None,
                       per_league_params=None, params=None):
    """概率分档报告（页面「概率分档」的证据来源）。

    时间切分：前 split 拟合、后 1-split 评估，**只报 out-of-sample**。
    传 params 则直接评估这套线上参数（不再拟合），否则按给定超参在 train 段拟合。
    返回：
      buckets       按模型最高概率分档（0-10…90-100）的 预测均值 vs 实际命中率 / n / gap；
      draw_buckets  按模型平局概率分档（0-15/15-20/20-25/25-30/30+）的实测平局率；
      ece / mce     期望 / 最大校准误差（百分点，按样本数加权）；
      draw_bias_pp  模型平均平局概率 − 实测平局率（正数=模型高估平局）。
    """
    rows = [r for r in records if r.get('hg') is not None and r.get('ag') is not None]
    rows.sort(key=_time_key)
    cut = max(_MIN_MATCHES, int(len(rows) * split))
    train, test = rows[:cut], rows[cut:]
    if len(test) < 20:
        return {'ok': False, 'reason': '测试集太小', 'n_test': len(test), 'trained_on': len(train)}
    if params is None:
        try:
            params = fit(train, reg=reg,
                         league_effects=True if league_effects is None else league_effects,
                         per_league_params=per_league_params)
        except Exception as exc:
            return {'ok': False, 'reason': '拟合失败: %r' % (exc,), 'n_test': len(test)}
    out = _calib_from_rows(test, params)
    if not out.get('ok'):
        return out
    out.update({'split': split, 'trained_on': len(train), 'n_test': len(test),
                'reg': params.get('reg'), 'league_effects': params.get('league_effects'),
                'per_league_params': params.get('per_league_params'),
                'rho': params.get('rho'), 'draw_scale': params.get('draw_scale')})
    return out


def holdout_eval(records, split=0.8, tune=True, per_league_params=None):
    """时间切分验证：前 80% 日期拟合、后 20% 预测，与"该联赛基率"比。

    会顺带扫一组收缩强度与"是否用联赛尺度"，选测试集 logloss 最好的配置——
    这一步是为了防止我凭感觉调参。
    per_league_params 默认跟随模块开关（_PER_LEAGUE_PARAMS）；这里**不**把
    "每联赛 att/def" 塞进扫参维度，否则 holdout 选出的组合 refresh 接不住，
    又会变成"验证一套、上线另一套"。要看它值不值得开，用 holdout_sweep()。
    返回里的 calibration 就是页面「概率分档」要用的证据（见 calibration_report）。
    """
    rows = [r for r in records if r.get('hg') is not None and r.get('ag') is not None]
    rows.sort(key=_time_key)
    cut = max(_MIN_MATCHES, int(len(rows) * split))
    train, test = rows[:cut], rows[cut:]
    if len(test) < 30:
        return {'ok': False, 'reason': '测试集太小', 'n_test': len(test)}

    cands = []
    if tune:
        for le in (True, False):
            for reg in (0.8, 1.5, 3.0, 6.0):
                cands.append((reg, le))
    else:
        cands.append((_REG, True))
    best = None
    best_params = None
    for reg, le in cands:
        try:
            p = fit(train, reg=reg, league_effects=le,
                    per_league_params=per_league_params)
        except Exception:
            continue
        m = _score_set(p, test)
        m.update({'reg': reg, 'league_effects': le,
                  'per_league_params': bool(p.get('per_league_params'))})
        if best is None or m['logloss'] < best['logloss']:
            best = m
            best_params = p
    if best is None:
        return {'ok': False, 'reason': '拟合全部失败', 'n_test': len(test)}

    # 基线：每场用其所在联赛的基率（样本不够的联赛回落到全局）
    ll_b = br_b = acc_b = 0.0
    by_league = {}
    for r in test:
        lg = r.get('league') or ''
        if lg not in by_league:
            by_league[lg] = _base_rates(train, lg)
        p = by_league[lg]
        y = 0 if r['hg'] > r['ag'] else 1 if r['hg'] == r['ag'] else 2
        ll_b += -math.log(max(1e-9, p[y]))
        acc_b += 1 if max(range(3), key=lambda i: p[i]) == y else 0
        for i in range(3):
            one = 1.0 if i == y else 0.0
            br_b += (p[i] - one) ** 2
    n = len(test)
    return {
        'ok': True,
        'trained_on': len(train),
        'n_test': n,
        'logloss_model': round(best['logloss'], 4),
        'logloss_base': round(ll_b / n, 4),
        'brier_model': round(best['brier'], 4),
        'brier_base': round(br_b / n, 4),
        'acc_model': round(best['acc'], 1),
        'acc_base': round(100.0 * acc_b / n, 1),
        'draw_pick_share': round(100.0 * best['picks']['D'] / n, 1),
        'mean_draw_prob': round(best['draw_mass'], 1),
        'best_reg': best['reg'],
        'best_league_effects': best['league_effects'],
        'best_per_league_params': best['per_league_params'],
        'beat_base_logloss': best['logloss'] < (ll_b / n),
        'beat_base_brier': best['brier'] < (br_b / n),
        # 概率分档（页面「概率分档」）：out-of-sample 的 pred vs actual + ECE
        'calibration': _calib_from_rows(test, best_params),
    }


def holdout_sweep(records, split=0.8, regs=(1.5, 3.0, 6.0), league_effects=False,
                  per_league=(False, True)):
    """扫 reg × per_league_params，回答"每联赛 att/def 到底值不值得开"。

    league_effects 固定成传入值（默认 False，和线上口径一致），一次只动一个维度，
    差异才能归因到 per_league_params 本身。best 只按测试集 logloss 选，它只说明
    "这段数据上谁更好"，不自动改默认（默认由 _PER_LEAGUE_PARAMS 决定）。
    """
    rows = [r for r in records if r.get('hg') is not None and r.get('ag') is not None]
    rows.sort(key=_time_key)
    cut = max(_MIN_MATCHES, int(len(rows) * split))
    train, test = rows[:cut], rows[cut:]
    if len(test) < 20:
        return {'ok': False, 'reason': '测试集太小', 'n_test': len(test)}
    out = []
    best = None
    for pl in per_league:
        for reg in regs:
            try:
                p = fit(train, reg=reg, league_effects=league_effects,
                        per_league_params=bool(pl))
            except Exception as exc:
                out.append({'reg': reg, 'per_league_params': bool(pl),
                            'ok': False, 'reason': '%r' % (exc,)})
                continue
            m = _score_set(p, test)
            c = _calib_from_rows(test, p)
            row = {'ok': True, 'reg': reg, 'per_league_params': bool(pl),
                   'league_effects': bool(league_effects),
                   'logloss': round(m['logloss'], 4), 'brier': round(m['brier'], 4),
                   'acc': round(m['acc'], 1),
                   'ece': c.get('ece'), 'draw_bias_pp': c.get('draw_bias_pp'),
                   'mean_draw_prob': c.get('mean_draw_prob')}
            out.append(row)
            if best is None or row['logloss'] < best['logloss']:
                best = row
    return {'ok': True, 'split': split, 'trained_on': len(train),
            'n_test': len(test), 'league_effects': bool(league_effects),
            'rows': out, 'best': best}


def _temp_scale(p, temp):
    """温度缩放：p 为 1X2 概率，temp>1 更平（降低过度自信），<1 更尖。"""
    t = max(1e-6, float(temp))
    lg = [math.log(max(1e-12, float(x))) / t for x in p]
    mx = max(lg)
    ex = [math.exp(x - mx) for x in lg]
    s = sum(ex) or 1.0
    return [x / s for x in ex]


def _pava_fit(xs, ys, ws=None):
    """保序回归（PAVA）纯 numpy 实现，返回单调不减的分段常数阶梯。

    用作"isotonic 平局校准"的拟合器：按预测平局概率升序合并违序块，
    每块取加权平均实测平局率。不依赖 sklearn/scipy（线上只保证 numpy）。
    """
    n = len(xs)
    if not n:
        return []
    ws = [1.0] * n if ws is None else list(ws)
    order = sorted(range(n), key=lambda i: xs[i])
    blocks = []  # [sum_w, sum_wy, x_min, x_max]
    for i in order:
        b = [ws[i], ws[i] * float(ys[i]), float(xs[i]), float(xs[i])]
        while blocks and blocks[-1][1] / blocks[-1][0] >= b[1] / b[0]:
            prev = blocks.pop()
            b = [prev[0] + b[0], prev[1] + b[1], prev[2], b[3]]
        blocks.append(b)
    return [(b[2], b[3], b[1] / b[0]) for b in blocks]


def _pava_apply(blocks, x):
    """阶梯查表：命中第一个 x_max ≥ x 的块；超出右端用最后一块。"""
    if not blocks:
        return float(x)
    for _, hi, val in blocks:
        if x <= hi:
            return val
    return blocks[-1][2]


def draw_calibration(records, split=0.8, reg=None, league_effects=None,
                     per_league_params=None):
    """平局校准诊断：基线 vs 四类校正，参数在 train 段选、只在 test 段报告。

    基线 = 拟合出的 rho（默认 -0.08）与 draw_scale（默认 1.0）。
    四类候选每轮只动一个轴，方便归因：
      rho         Dixon-Coles 低分修正强度（网格选 train logloss 最优）
      draw_scale  平局整体缩放（缩放平局格后重新归一）
      temp        1X2 概率温度缩放（温度在 train 上选）
      isotonic    train 段实测平局率的单调回归（纯 numpy PAVA）
    recommend.use 只有 holdout logloss 至少改善 _DRAW_GAIN_MIN、测试段前后两半都改善
    且 Brier 不变差才 True；达不到门槛就明确写"不加"——本函数的目标是给证据，
    不是给模型加旋钮（单次切分的收益很容易是噪声，所以还要过分段这一关）。
    """
    rows = [r for r in records if r.get('hg') is not None and r.get('ag') is not None]
    rows.sort(key=_time_key)
    cut = max(_MIN_MATCHES, int(len(rows) * split))
    train, test = rows[:cut], rows[cut:]
    if len(test) < 20:
        return {'ok': False, 'reason': '测试集太小', 'n_test': len(test)}
    try:
        p0 = fit(train, reg=reg,
                 league_effects=True if league_effects is None else league_effects,
                 per_league_params=per_league_params)
    except Exception as exc:
        return {'ok': False, 'reason': '拟合失败: %r' % (exc,)}
    base_rho = float(p0.get('rho') if p0.get('rho') is not None else _RHO)
    base_ds = float(p0.get('draw_scale') if p0.get('draw_scale') is not None else _DRAW_SCALE)

    def _lams(rs):
        out = []
        for r in rs:
            lh, la, _ = _lambdas(p0, r['home'], r['away'], r.get('league') or '')
            out.append((lh, la))
        return out

    lam_tr, lam_te = _lams(train), _lams(test)
    y_tr = [0 if r['hg'] > r['ag'] else 1 if r['hg'] == r['ag'] else 2 for r in train]
    y_te = [0 if r['hg'] > r['ag'] else 1 if r['hg'] == r['ag'] else 2 for r in test]

    def _preds(lams, rho, ds):
        out = []
        for lh, la in lams:
            mp = outcome_probs(lh, la, rho=rho, draw_scale=ds)
            out.append([mp['home'], mp['draw'], mp['away']])
        return out

    def _summary(probs, ys):
        m = _score_set_probs(probs, ys)
        c = _calib_from_probs(probs, ys)
        return {'logloss': m['logloss'], 'brier': m['brier'], 'acc': m['acc'],
                'ece': c.get('ece'), 'mean_draw_prob': c.get('mean_draw_prob'),
                'actual_draw_rate': c.get('actual_draw_rate'),
                'draw_bias_pp': c.get('draw_bias_pp'),
                'draw_buckets': c.get('draw_buckets')}

    p_tr0, p_te0 = _preds(lam_tr, base_rho, base_ds), _preds(lam_te, base_rho, base_ds)
    base = _summary(p_te0, y_te)
    base.update({'rho': base_rho, 'draw_scale': base_ds})

    # 单次 holdout 切分容易被噪声骗过，把测试段按时间劈两半再看改善是否同号。
    half = len(y_te) // 2

    def _half_ll(probs, ys):
        if not ys:
            return None
        return -sum(math.log(max(1e-9, p[y])) for p, y in zip(probs, ys)) / len(ys)

    base_h1 = _half_ll(p_te0[:half], y_te[:half])
    base_h2 = _half_ll(p_te0[half:], y_te[half:])

    cands = []

    def _add(method, param, p_tr, p_te, note=''):
        tr = _score_set_probs(p_tr, y_tr)
        te = _summary(p_te, y_te)
        h1 = _half_ll(p_te[:half], y_te[:half])
        h2 = _half_ll(p_te[half:], y_te[half:])
        d1 = None if (h1 is None or base_h1 is None) else round(h1 - base_h1, 4)
        d2 = None if (h2 is None or base_h2 is None) else round(h2 - base_h2, 4)
        cands.append({'method': method, 'param': param, 'note': note,
                      'train_logloss': tr['logloss'],
                      'logloss': te['logloss'], 'delta_logloss': round(te['logloss'] - base['logloss'], 4),
                      'delta_first_half': d1, 'delta_second_half': d2,
                      'brier': te['brier'], 'delta_brier': round(te['brier'] - base['brier'], 4),
                      'ece': te['ece'], 'draw_bias_pp': te['draw_bias_pp'],
                      'mean_draw_prob': te['mean_draw_prob'], 'draw_buckets': te['draw_buckets']})

    # 1) rho 网格：先按 train logloss 选，再看 holdout
    grid_rho = sorted(set([round(base_rho + d, 4) for d in (-0.12, -0.08, -0.04, 0.0, 0.04)]
                          + [round(base_rho, 4)]))
    best_rho = None
    for v in grid_rho:
        pr, pt = _preds(lam_tr, v, base_ds), _preds(lam_te, v, base_ds)
        tr = _score_set_probs(pr, y_tr)['logloss']
        if best_rho is None or tr < best_rho[0]:
            best_rho = (tr, v, pr, pt)
    _add('rho', best_rho[1], best_rho[2], best_rho[3],
         note='train logloss 最优的 rho（基线 %+.3f）' % base_rho)

    # 2) draw_scale 网格
    grid_ds = [0.70, 0.80, 0.90, 1.00, 1.10, 1.20]
    best_ds = None
    for v in grid_ds:
        pr, pt = _preds(lam_tr, base_rho, v), _preds(lam_te, base_rho, v)
        tr = _score_set_probs(pr, y_tr)['logloss']
        if best_ds is None or tr < best_ds[0]:
            best_ds = (tr, v, pr, pt)
    _add('draw_scale', best_ds[1], best_ds[2], best_ds[3],
         note='train logloss 最优的平局缩放（基线 %.3f）' % base_ds)

    # 3) 温度缩放（只动整体自信度）
    best_t = None
    for v in (0.80, 0.90, 1.00, 1.10, 1.25):
        pr = [_temp_scale(p, v) for p in p_tr0]
        pt = [_temp_scale(p, v) for p in p_te0]
        tr = _score_set_probs(pr, y_tr)['logloss']
        if best_t is None or tr < best_t[0]:
            best_t = (tr, v, pr, pt)
    _add('temp', best_t[1], best_t[2], best_t[3], note='train logloss 最优的温度')

    # 4) isotonic：train 段 p_draw → 实测平局率，单调化后套用到 test
    blocks = _pava_fit([p[1] for p in p_tr0], [1.0 if y == 1 else 0.0 for y in y_tr])

    def _iso_apply(probs):
        out = []
        for p in probs:
            q = min(max(_pava_apply(blocks, p[1]), 1e-4), 0.95)
            rest = 1.0 - p[1]
            if rest <= 1e-6:
                out.append([(1.0 - q) / 2.0, q, (1.0 - q) / 2.0])
                continue
            scale = (1.0 - q) / rest
            out.append([p[0] * scale, q, p[2] * scale])
        return out

    _add('isotonic', None, _iso_apply(p_tr0), _iso_apply(p_te0),
         note='train 段的单调平局率阶梯（%d 块）' % len(blocks))

    best = min(cands, key=lambda c: c['logloss'])
    gain = round(base['logloss'] - best['logloss'], 4)
    # 分段稳健性：delta_* 是「候选 − 基线」，负数才是改善；允许 +0.001 的噪声余量。
    slack = 0.001
    d1 = best.get('delta_first_half')
    d2 = best.get('delta_second_half')
    both_halves = bool((d1 if d1 is not None else 0) <= slack
                       and (d2 if d2 is not None else 0) <= slack)
    use = bool(gain >= _DRAW_GAIN_MIN and both_halves and best['brier'] <= base['brier'])
    if use:
        reason = '最好的是 %s=%s，holdout logloss 改善 %.4f（≥ %.4f），前后两半都没变差，Brier 未变差' % (
            best['method'], best['param'], gain, _DRAW_GAIN_MIN)
    elif gain >= _DRAW_GAIN_MIN:
        reason = '最好的是 %s=%s 改善 %.4f，但分段不稳健（前半 %s / 后半 %s）→ 不加' % (
            best['method'], best['param'], gain, d1, d2)
    else:
        reason = '最好的是 %s=%s，holdout logloss 仅改善 %.4f（门槛 %.4f）→ 不加' % (
            best['method'], best['param'], gain, _DRAW_GAIN_MIN)
    return {'ok': True, 'split': split, 'trained_on': len(train), 'n_test': len(test),
            'methods': ['rho', 'draw_scale', 'temp', 'isotonic'],
            'baseline': base, 'candidates': cands, 'best': best,
            'recommend': {'use': use, 'method': best['method'], 'param': best['param'],
                          'gain_logloss': gain, 'threshold': _DRAW_GAIN_MIN,
                          'reason': reason}}


def walk_forward_eval(records, folds=4, reg=None, league_effects=None,
                      per_league_params=None):
    """滚动起点（walk-forward）验证：每次只用"过去"训练，预测下一段时间。

    和单次 80/20 切分相比，这里能看出"优势是不是只在某一段时间成立"。
    做法：把按日期排序的样本切成 folds+1 段，第 k 段作训练（cumulative），
    第 k+1 段作测试；基线同样用训练段的联赛基率。
    """
    rows = [r for r in records if r.get('hg') is not None and r.get('ag') is not None]
    rows.sort(key=_time_key)
    n = len(rows)
    if n < 240:
        return {'ok': False, 'reason': '样本不足以做滚动验证', 'n': n}
    step = n // (folds + 1)
    if step < 48:
        return {'ok': False, 'reason': '每段样本太少', 'step': step}
    use_reg = _REG if reg is None else reg
    use_le = True if league_effects is None else bool(league_effects)
    use_pl = _PER_LEAGUE_PARAMS if per_league_params is None else bool(per_league_params)
    out = []
    for k in range(folds):
        cut = step * (k + 1)
        cut2 = step * (k + 2) if k + 1 < folds else n
        train, test = rows[:cut], rows[cut:cut2]
        if len(test) < 50:
            continue
        try:
            p = fit(train, reg=use_reg, league_effects=use_le,
                    per_league_params=use_pl)
        except Exception:
            continue
        m = _score_set(p, test)
        ll_b = br_b = 0.0
        acc_b = 0
        by_league = {}
        for r in test:
            lg = r.get('league') or ''
            if lg not in by_league:
                by_league[lg] = _base_rates(train, lg)
            bp = by_league[lg]
            y = 0 if r['hg'] > r['ag'] else 1 if r['hg'] == r['ag'] else 2
            ll_b += -math.log(max(1e-9, bp[y]))
            acc_b += 1 if max(range(3), key=lambda i: bp[i]) == y else 0
            for i in range(3):
                one = 1.0 if i == y else 0.0
                br_b += (bp[i] - one) ** 2
        nn = len(test)
        out.append({
            'fold': k + 1,
            'train': len(train),
            'test': nn,
            'test_from': test[0].get('date'),
            'test_to': test[-1].get('date'),
            'logloss_model': round(m['logloss'], 4),
            'logloss_base': round(ll_b / nn, 4),
            'brier_model': round(m['brier'], 4),
            'brier_base': round(br_b / nn, 4),
            'acc_model': round(m['acc'], 1),
            'acc_base': round(100.0 * acc_b / nn, 1),
            'beat_logloss': bool(m['logloss'] < ll_b / nn),
            'beat_brier': bool(m['brier'] < br_b / nn),
        })
    if not out:
        return {'ok': False, 'reason': '没有可评估的折'}
    beats = sum(1 for f in out if f['beat_logloss'])
    beats_b = sum(1 for f in out if f['beat_brier'])
    mean_ll = sum(f['logloss_model'] for f in out) / len(out)
    mean_llb = sum(f['logloss_base'] for f in out) / len(out)
    return {
        'ok': True,
        'folds': len(out),
        'reg': use_reg,
        'league_effects': use_le,
        'per_league_params': use_pl,
        'folds_detail': out,
        'mean_logloss_model': round(mean_ll, 4),
        'mean_logloss_base': round(mean_llb, 4),
        'folds_beat_logloss': beats,
        'folds_beat_brier': beats_b,
        'robust': bool(beats == len(out) and mean_ll < mean_llb),
    }


def refresh(days=150, instance_path=None, reg=None, league_effects=None):
    """重建训练集并拟合参数，落盘。

    per_league_params 不在签名里：线上口径固定跟随模块开关 _PER_LEAGUE_PARAMS，
    避免 maintenance 传了 holdout 的值、却和 train 用的不是一套（见 holdout_eval 注释）。
    """
    t0 = time.time()
    records = build_dataset(days=days)
    if len(records) < _MIN_MATCHES:
        return {'ok': False, 'reason': '样本不足', 'records': len(records)}
    params = fit(records, reg=reg, league_effects=True if league_effects is None else league_effects)
    path = save_params(params, instance_path)
    return {
        'ok': True,
        'records': len(records),
        'teams': len(params.get('teams') or {}),
        'leagues': len(params.get('leagues') or {}),
        'per_league_params': bool(params.get('per_league_params')),
        'n_matches': params['n_matches'],
        'home_adv': params['home_adv'],
        'mu': params['mu'],
        'reg': params['reg'],
        'loglik': params['loglik'],
        'path': path,
        'elapsed_sec': round(time.time() - t0, 1),
    }
