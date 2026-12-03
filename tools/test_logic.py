"""核心逻辑回归测试（无需数据库/网络）。改动分析或结算逻辑后建议运行。

用法：
  python tools/test_logic.py
退出码：0=通过，1=有失败
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import analysis as an
import backtest as bt

FAIL = 0


def check(name, cond, detail=''):
    global FAIL
    if cond:
        print('  OK   %s' % name)
    else:
        FAIL += 1
        print('  FAIL %s %s' % (name, detail))


class _B:
    def __init__(self, pt, pick, odds=1.9):
        self.play_type = pt
        self.pick = pick
        self.odds = odds


def ev(b, hs, aw, hht=None, awt=None):
    actual = 'H' if hs > aw else 'A' if hs < aw else 'D'
    return bt._eval_play(b, actual, hs, aw, hht, awt, 1.0)


def main():
    print('[1] 数学模型归一化 / 边界')
    check('poisson 归一', abs(sum(an._poisson_prob(k, 2.5) for k in range(30)) - 1) < 1e-6)
    for lh, la in [(1.5, 1.1), (2.3, 0.7), (0.9, 0.9), (3.5, 0.3)]:
        p = an._dixon_coles_probs(lh, la)
        check('DixonColes 归一 %s' % ((lh, la),), p is not None and abs(sum(p) - 1) < 1e-6)
    check('devig 归一', abs(sum(an._devig(2.1, 3.4, 3.2)) - 1) < 1e-6)
    check('kelly 分数凯利封顶 0.05', abs(an._kelly(0.5, 3.0) - 0.05) < 1e-9)
    check('kelly 1/4 期望 0.025', abs(an._kelly(0.4, 3.0) - 0.025) < 1e-9)
    check('kelly 负值→0', an._kelly(0.3, 3.0) == 0.0)
    check('kelly 边界(odds<=1/None)', an._kelly(0.5, 1) == 0.0 and an._kelly(None, 2) == 0.0)

    print('[2] 结算（各玩法）')
    check('1X2 命中', ev(_B('1X2', 'H'), 2, 1)[0] == 'win')
    check('1X2 未中', ev(_B('1X2', 'H'), 1, 1)[0] == 'lose')
    check('AH 主让1 2-0 让胜中', ev(_B('AH', 'H|-1'), 2, 0)[0] == 'win')
    check('AH 主让1 2-1 让平挂', ev(_B('AH', 'H|-1'), 2, 1)[0] == 'lose')
    check('AH 主让1 1-1 挂', ev(_B('AH', 'H|-1'), 1, 1)[0] == 'lose')
    check('AH 主让1 2-1 让平中', ev(_B('AH', 'D|-1'), 2, 1)[0] == 'win')
    check('AH 主受让1 1-1 中', ev(_B('AH', 'H|1'), 1, 1)[0] == 'win')
    check('AH 不让球 0盘等同1X2', ev(_B('AH', 'H|0'), 2, 1)[0] == 'win')
    check('CS 命中', ev(_B('CS', '1-0'), 1, 0)[0] == 'win')
    check('CS 未中', ev(_B('CS', '1-0'), 2, 0)[0] == 'lose')
    check('HTFT 命中', ev(_B('HTFT', 'HH'), 2, 0, 1, 0)[0] == 'win')
    check('HTFT 未中', ev(_B('HTFT', 'HH'), 2, 0, 0, 0)[0] == 'lose')
    check('HTFT 缺半场→void', ev(_B('HTFT', 'HH'), 2, 0, None, None)[0] == 'void')

    print('[3] 半全场赔率反推')
    r = an._htft_from_odds({'hafu_hh': 3.2, 'hafu_hd': 15, 'hafu_ha': 26, 'hafu_dh': 7.5,
                            'hafu_dd': 6.0, 'hafu_da': 9.5, 'hafu_ah': 15, 'hafu_ad': 6.5, 'hafu_aa': 4.5})
    check('pick=胜胜 & 来源竞彩', bool(r) and r['pick'] == '胜胜' and r['source'] == '竞彩官方')
    check('不足3项→None', an._htft_from_odds({'hafu_hh': 3.2, 'hafu_dd': 6.0}) is None)

    print('[4] 让球线方向一致性')
    def _hc(wo, do, lo):
        return an._compute_handicap({'win_odds': wo, 'draw_odds': do, 'lose_odds': lo}, None, 0.5, 0.5, 0, 0)
    strong_home = _hc(1.30, 5.5, 9.0)
    even = _hc(2.70, 3.2, 2.60)
    strong_away = _hc(9.0, 5.5, 1.30)
    check('强主队 line<=0', strong_home['handicap_line'] <= 0)
    check('强客队 line>=0', strong_away['handicap_line'] >= 0)
    check('势均力敌 line==0', even['handicap_line'] == 0)
    check('hcp_pick 结构完整', all(k in strong_home['hcp_pick'] for k in ('option', 'prob', 'odds', 'side')))
    check('让球赔率在合理区间[1.05,16.7]',
          all(1.05 <= _safe <= 16.7 for _safe in (strong_home['handicap_win_odds'],
                                                  strong_home['handicap_draw_odds'],
                                                  strong_home['handicap_lose_odds'])))

    print('[5] 串关组合生成（A 方案：双闸门）')
    def _leg(mid, p, o):
        return {'match_id': mid, 'league': 'L', 'home_team': mid + 'H', 'away_team': mid + 'A',
                'started': False,
                'bet_hint': {'text': '独赢 主胜 @%s' % o, 'market': '1x2', 'side': 'home',
                             'label': '胜', 'odds': o, 'prob': p,
                             'ev': round(p * o - 1, 4), 'no_bet': False}}
    m1 = _leg('周一001', 0.70, 1.50)
    m2 = _leg('周一002', 0.68, 1.55)
    m3 = _leg('周一003', 0.66, 1.60)
    low_p = _leg('周一004', 0.60, 1.50)   # 命中率不够
    neg_ev = _leg('周一005', 0.80, 1.15)  # 命中率高但期望为负
    recs = an.generate_parlay_recommendations([m1, m2, m3, low_p, neg_ev, {'match_id': 'x1'}])
    check('有双闸门方案', len(recs) >= 1)
    check('方案类型为双闸门', all(r['plan_type'].startswith('双闸门') for r in recs))
    check('联合期望为正', all(r['combined_ev'] > 0 for r in recs))
    check('联合命中=各腿相乘', abs(recs[0]['combined_prob'] - 0.70 * 0.68) < 1e-6)
    check('不合格腿被剔除',
          all('周一004' not in r['name'] and '周一005' not in r['name'] for r in recs))
    check('每腿概率≥65%且期望≥0',
          all((leg.get('prob') or 0) >= 0.65 and (leg.get('ev') or 0) >= 0
              for r in recs for leg in r['matches_detail']))
    check('空输入返回空', an.generate_parlay_recommendations([]) == [])

    print('[6] 缺字段/None 不崩')
    bad_cases = [
        {'match_id': 'x1'},
        {'match_id': 'x2', 'win_odds': None, 'draw_odds': None, 'lose_odds': None},
        {'match_id': 'x3', 'home_team': None, 'away_team': None, 'league': None,
         'win_odds': 2.0, 'draw_odds': 3.3, 'lose_odds': 3.5},
        {'match_id': 'x4', 'home_team': 'A', 'away_team': 'B',
         'win_odds': 1.01, 'draw_odds': 100, 'lose_odds': 100},
    ]
    for bad in bad_cases:
        try:
            an.analyze_single_match(dict(bad))
            check('归一化 %s' % bad['match_id'], True)
        except Exception as e:
            check('归一化 %s' % bad['match_id'], False, '%s: %s' % (type(e).__name__, e))

    print('[7] 假赔率 / EV / 前视防护')
    # 让球：只有官方 hhad 赔率才是真盘，模型推算必须标 estimated（否则串关返奖被放大）
    base = {'win_odds': 2.0, 'draw_odds': 3.3, 'lose_odds': 3.5, 'handicap_line': -1,
            'handicap': '-1', 'handicap_win_odds': 1.8, 'handicap_draw_odds': 3.6,
            'handicap_lose_odds': 4.2}

    def _hcp_est(m):
        for o in an._match_play_options(m):
            if o['play'].startswith('让球'):
                return o['estimated']
        return None

    check('模型让球标 estimated', _hcp_est(dict(base, hcp_pick={'source': '模型估算'})) is True)
    check('官方让球不标 estimated', _hcp_est(dict(base, hcp_pick={'source': '官方盘口'})) is False)
    # 价值判断必须用 EV，而不是百分点差
    va = an._value_analysis(1.5, 4.0, 7.0, 1.6, 0.9)
    check('value_analysis 含 EV 字段',
          all(k in va for k in ('ev_home', 'ev_draw', 'ev_away', 'best_ev')))
    check('value_available 与 best_ev 一致',
          va.get('value_available') == (va.get('best_ev', 0) > 0))
    check('value_source 标注市场推导', va.get('value_source') == 'market_implied')
    # 高抽水（三路同价）时即便百分点差为正，EV 也全为负 → 不得标"有价值"
    heavy_vig = an._value_analysis(1.05, 1.05, 1.05, 1.5, 1.0)
    check('高抽水不判为有价值', heavy_vig.get('value_available') is False)

    print('[8] 仓位闸门：低信心日不得出现"稳健可多投"')
    low = an._stake_plan(2.16, 0.30)
    check('低信心封顶 2%', low['pct'] == 2.0, low['pct'])
    check('低信心措辞为小注试探', '低信心' in low['note'], low['note'])
    mid = an._stake_plan(2.67, 0.50)
    check('中信心封顶 3.5%', mid['pct'] == 3.5, mid['pct'])
    high = an._stake_plan(2.16, 0.70)
    check('高信心才允许稳健可多投', '稳健可多投' in high['note'] and high['pct'] <= 6.0, high['note'])
    risky = an._stake_plan(12.0, 0.70)
    check('高赔仍是高风险小额', '高风险' in risky['note'], risky['note'])
    # 等级闸门：平均信心被高赔热门拉高时，仍按校准等级压档
    lv_mid = an._stake_plan(2.9, 0.66, '', ['中', '中'])
    check('含中档腿封顶 3.5%', lv_mid['pct'] == 3.5, lv_mid['pct'])
    check('含中档腿措辞为常规仓位', '信心中等' in lv_mid['note'], lv_mid['note'])
    lv_low = an._stake_plan(2.9, 0.66, '', ['高', '低'])
    check('含低档腿封顶 2%', lv_low['pct'] == 2.0, lv_low['pct'])
    lv_high = an._stake_plan(2.9, 0.66, '', ['高', '高'])
    check('全高档仍允许稳健可多投', '稳健可多投' in lv_high['note'], lv_high['note'])
    lv_jackpot = an._stake_plan(245.0, 0.66, '', ['高', '高', '中', '中'])
    check('超高赔必须提示高风险', '高风险' in lv_jackpot['note'], lv_jackpot['note'])

    print('[9] 选题口径：按单位风险期望收益（凯利分数）选，不按概率、也不按裸 EV')
    # 主胜概率最高（47%）但 1.6 的赔率没有价值；客胜 24% 配 5.2 的赔率凯利分数最高
    opt, edge, evs, no_bet = an._pick_by_ev(
        {'胜': 0.47, '平': 0.29, '负': 0.24}, {'胜': 1.60, '平': 3.80, '负': 5.20})
    check('不选概率最高的主胜', opt == '负', opt)
    check('EV 值可复现', abs(edge - (0.24 * 5.2 - 1)) < 1e-6, edge)
    check('有合格选项不算 no_bet', no_bet is False)
    # 裸 EV 最大的高赔冷门必须被赔率上限挡掉（赔率 10 时 12% 的概率误差就值 120% EV）
    opt_j, edge_j, _ev_j, no_bet_j = an._pick_by_ev(
        {'胜': 0.50, '平': 0.28, '负': 0.12}, {'胜': 1.70, '平': 3.30, '负': 10.0})
    check('高赔冷门不因裸 EV 入选', opt_j != '负' or no_bet_j is True, (opt_j, edge_j))
    # 全负期望：一律 no_bet，但仍给出概率最高的那个选项用于展示
    opt2, edge2, _ev2, no_bet2 = an._pick_by_ev(
        {'胜': 0.50, '平': 0.28, '负': 0.22}, {'胜': 1.70, '平': 3.20, '负': 4.60})
    check('全负期望标 no_bet', no_bet2 is True, edge2)
    check('no_bet 仍返回可展示的选项', opt2 in ('胜', '平', '负'), opt2)
    # 概率低于 15% 的选项不参选（样本太稀，无法验证）
    opt_l, _ed_l, _ev_l, _nb_l = an._pick_by_ev(
        {'胜': 0.62, '平': 0.26, '负': 0.12}, {'胜': 1.50, '平': 3.90, '负': 7.0})
    check('低概率高赔不参选', opt_l != '负', opt_l)
    # 赔率缺失的选项不得被选中
    opt3, edge3, evs3, _ = an._pick_by_ev(
        {'胜': 0.40, '平': 0.30, '负': 0.30}, {'胜': None, '平': 3.6, '负': 0.0})
    check('缺赔率的选项不参选', opt3 == '平', (opt3, edge3))
    check('缺赔率记为 -9', evs3['胜'] == -9.0 and evs3['负'] == -9.0, evs3)

    print('[10] 下注建议：把「方向」翻译成「具体买哪一注」')
    # 融合概率 = 0.2*模型 + 0.8*市场 → [0.588, 0.256, 0.156]
    mc = {'lam_h': 1.9, 'lam_a': 0.9, 'p_model': [0.62, 0.24, 0.14],
          'p_market': [0.58, 0.26, 0.16], 'weight': 0.2, 'version': 'test'}
    m_win = {'predicted_option': '胜', 'win_odds': 1.75, 'draw_odds': 4.2, 'lose_odds': 6.5}
    h = an._build_bet_hint(m_win, mc)
    check('正期望时给独赢', h and h['market'] == '独赢' and h['no_bet'] is False, h and h['text'])
    check('EV 与概率一致', h and abs(h['ev'] - (0.588 * 1.75 - 1)) < 1e-3, h and h['ev'])
    check('文本含赔率', h and '@' in h['text'], h and h['text'])
    check('reach ≥ 选中项概率', h and h['reach'] >= h['prob'] - 1e-9, h and (h['reach'], h['prob']))
    # 低赔但不值：1.42 的融合概率 0.588 → EV −16.5%，必须明确不建议
    m_low = {'predicted_option': '胜', 'win_odds': 1.42, 'draw_odds': 4.2, 'lose_odds': 6.5}
    h2 = an._build_bet_hint(m_low, mc)
    check('低赔但负期望 → no_bet', h2 and h2['no_bet'] is True, h2 and h2['ev'])
    # 有官方让球盘时会在独赢/让球之间挑；但只有官方盘口才算真盘
    m_ah = dict(m_win, official_hcp_line=-1, official_hcp_win=2.9,
                official_hcp_draw=3.3, official_hcp_lose=2.15,
                hcp_pick={'source': '官方盘口'})
    h3 = an._build_bet_hint(m_ah, mc)
    check('官方让球参与比选', h3 and (h3['market'].startswith('让球') or h3['market'] == '独赢'), h3 and h3['text'])
    check('让球方向与推荐一致', h3 and h3['side'] in ('胜', '让胜'), h3 and h3['side'])
    # 模型推算的让球（非官方）不得作为可下注选项
    m_fake = dict(m_win, official_hcp_line=-1, official_hcp_win=2.9,
                  official_hcp_draw=3.3, official_hcp_lose=2.15,
                  hcp_pick={'source': '模型估算'})
    h4 = an._build_bet_hint(m_fake, mc)
    check('非官方让球不参与', h4 and h4['market'] == '独赢', h4 and h4['market'])
    # 无模型 → 不编造建议
    check('无模型返回 None', an._build_bet_hint(m_win, None) is None)
    # 赔率缺失 → None
    check('无赔率返回 None',
          an._build_bet_hint({'predicted_option': '胜'}, mc) is None)
    # 方向为「负」时只在客胜/让负之间选
    m_away = {'predicted_option': '负', 'win_odds': 4.2, 'draw_odds': 3.4, 'lose_odds': 2.5}
    h5 = an._build_bet_hint(m_away, mc)
    check('方向为负时选客胜侧', h5 and h5['side'] in ('负', '让负'), h5 and h5['text'])
    # 让球概率必须与泊松矩阵一致：让 0 球时让胜概率≈主胜概率
    ph0, pd0, pa0 = an._ah_probs_from_lambdas(1.6, 1.1, 0.0)
    check('让 0 球时三项归一', abs(ph0 + pd0 + pa0 - 1.0) < 2e-2, (ph0, pd0, pa0))
    ph1, _, pa1 = an._ah_probs_from_lambdas(1.6, 1.1, -1.0)
    check('主让一球后让胜概率下降', ph1 < ph0 and pa1 > pa0, (ph1, ph0, pa1, pa0))

    # [11] 命中优先（HIT_MODE）：方向与榜单都按概率取，不再按 EV 取
    mc_hit = {'p_home': 0.60, 'p_draw': 0.22, 'p_away': 0.18,
              'lam_h': 1.8, 'lam_a': 0.9, 'weight': 0.2}
    m_hit = {'match_id': 'T1', 'home_team': 'A', 'away_team': 'B',
             'win_odds': 1.55, 'draw_odds': 3.9, 'lose_odds': 5.0}
    hp = an.build_hit_picks(m_hit, mc_hit)
    check('HIT 有候选', len(hp) >= 1, hp)
    top = hp[0] if hp else {}
    check('HIT 取命中最高边', top.get('market') == '1X2' and top.get('label') == '\u80dc', top)
    check('HIT 概率过线', top.get('prob', 0) >= an.HIT_FLOOR['1X2'], top.get('prob'))
    check('HIT 带期望标注', 'hit_note' in top, top.get('hit_note'))
    check('HIT 概率取市场与模型较大者', abs(top.get('prob', 0) - 0.60) < 0.05, top.get('prob'))
    # 异常概率（模型 75%、市场隐含 34%）必须被拦截，不能刷出假命中
    mc_bad = dict(mc_hit, p_home=0.75, p_draw=0.15, p_away=0.10)
    m_bad = {'match_id': 'T2', 'home_team': 'A', 'away_team': 'B',
             'win_odds': 2.60, 'draw_odds': 3.4, 'lose_odds': 2.9}
    check('HIT 异常概率被拦', an.build_hit_picks(m_bad, mc_bad) == [], an.build_hit_picks(m_bad, mc_bad))
    # 半全场要能出票：市场把「胜胜」压到 1.40
    m_hf = dict(m_hit, hafu_hh=1.40, hafu_hd=4.2, hafu_ha=9.0, hafu_dh=6.5,
                hafu_dd=6.0, hafu_da=9.5, hafu_ah=9.5, hafu_ad=9.0, hafu_aa=8.0)
    hf = an.build_hit_picks(m_hf, mc_hit)
    check('HIT 含半全场', any(p['market'] == 'HTFT' for p in hf), hf)
    # hit_board 用 hit_picks 展开，且负期望行标 no_bet
    board = an.hit_board([dict(m_hit, hit_picks=hp)], min_prob=0.55, limit=8)
    check('HIT 榜单用 hit_picks', len(board) >= 1 and board[0]['market'] == '1X2', board[:1])
    check('HIT 负期望标 no_bet', all(r['no_bet'] for r in board if r['ev'] < 0), board[:1])

    print('[12] 让球λ来自模型 / 净胜球口径')
    def _hc(lam_h=None, lam_a=None):
        return an._compute_handicap({'win_odds': 2.0, 'draw_odds': 3.3, 'lose_odds': 3.5},
                                    None, 0.5, 0.5, 0, 0, None, None,
                                    lam_h=lam_h, lam_a=lam_a)
    h_model = _hc(2.4, 0.5)
    check('模型λ驱动让球线到 -2', h_model['handicap_line'] == -2, h_model)
    check('模型λ被原样使用', abs(h_model['lambdas']['home'] - 2.4) < 1e-9
          and abs(h_model['lambdas']['away'] - 0.5) < 1e-9, h_model.get('lambdas'))
    check('模型λ来源标记', h_model['lambda_source'] == 'model' and h_model['fallback_reason'] is None)
    # 0.5 一档边界：1.49→-1、1.50→-2、-1.50→+2、0.49→0
    check('net 1.49 落 -1', _hc(2.0, 0.51)['handicap_line'] == -1)
    check('net 1.50 落 -2', _hc(2.0, 0.50)['handicap_line'] == -2)
    check('net -1.50 落 +2', _hc(0.50, 2.0)['handicap_line'] == 2)
    check('net 0.49 落 0', _hc(1.0, 0.51)['handicap_line'] == 0)
    h_fb = _hc()
    check('无模型λ→回退并带原因', h_fb['lambda_source'] == 'odds_fallback'
          and bool(h_fb['fallback_reason']) and h_fb['lambdas']['home'] > 0, h_fb.get('fallback_reason'))
    # result['model'] 必须能溯源：模型不可用时 fallback=true + 原因
    try:
        import model_core
        _orig_pm = model_core.predict_match
        model_core.predict_match = lambda *a, **k: None
        r_fb = an.analyze_single_match({'match_id': 'FB1', 'home_team': 'A', 'away_team': 'B',
                                        'league': '英超', 'win_odds': 2.0, 'draw_odds': 3.3,
                                        'lose_odds': 3.5, 'match_time': '2026-12-03 20:00'})
        check('result.model.fallback 标记', r_fb['model']['fallback'] is True
              and bool(r_fb['model']['fallback_reason'])
              and r_fb['model']['handicap_lambda_source'] == 'odds_fallback', r_fb.get('model'))
        model_core.predict_match = _orig_pm
    except Exception as e:
        check('result.model.fallback 标记', False, '%s: %s' % (type(e).__name__, e))
    # 净胜球权重 0.1-0.15，且不再凭空加主队 +0.15
    fd = an._fundamental_pick(None, None, '', '', None, None, 8, 0,
                              None, None, None, None, None, None, 3, 0)
    check('净胜球信号权重≤0.15', fd['signals'].get('gd', ('', 0))[1] <= 0.15
          and 'xg' not in fd['signals'], fd['signals'])
    check('无主场加成：客队伤病优势应压过主队净胜球', fd['pick'] == 'A', fd)
    conf = an._team_confidence_10('', None, 8, 0.3, 0, 0)
    check('净胜球文案不再叫 xGD', '净胜球' in conf['reasons']['状态']
          and 'xGD' not in conf['reasons']['状态'], conf['reasons'])

    print('RESULT:', 'FAIL' if FAIL else 'ALL OK')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
