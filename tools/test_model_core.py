# -*- coding: utf-8 -*-
"""model_core 回归测试：拟合能否还原已知强度、概率是否自洽、融合是否按权重。

跑法（Flask 不参与，但统一用 venv 里的 python）：
    $env:PYTHONDONTWRITEBYTECODE='1'
    venv-jingcai\\Scripts\\python.exe tools\\test_model_core.py
"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import model_core as mc

OK = 0
FAIL = 0


def check(name, cond, detail=''):
    global OK, FAIL
    if cond:
        OK += 1
        print('  OK   %s %s' % (name, detail))
    else:
        FAIL += 1
        print('  FAIL %s %s' % (name, detail))


def _pois(lam, rnd):
    # 逆变换采样足够（λ 很小）
    L = pow(2.718281828459045, -lam)
    k, p = 0, 1.0
    while True:
        k += 1
        p *= rnd.random()
        if p <= L:
            return k - 1


def synthetic(n_teams=12, n_rounds=26, seed=7):
    rnd = random.Random(seed)
    teams = ['T%02d' % i for i in range(n_teams)]
    strength = {t: (rnd.uniform(-0.45, 0.45), rnd.uniform(-0.45, 0.45)) for t in teams}
    mu, ha = 0.30, 0.22
    recs = []
    for r in range(n_rounds):
        for i in range(0, n_teams, 2):
            h = teams[i]
            a = teams[i + 1] if i + 1 < n_teams else teams[0]
            if h == a:
                continue
            if r % 2 == 1:          # 交替主客，否则主场优势与固定配对混淆
                h, a = a, h
            att_h, def_h = strength[h]
            att_a, def_a = strength[a]
            lam_h = pow(2.718281828459045, mu + ha + att_h - def_a)
            lam_a = pow(2.718281828459045, mu + att_a - def_h)
            recs.append({'home': h, 'away': a, 'hg': _pois(lam_h, rnd), 'ag': _pois(lam_a, rnd),
                         'weight': 1.0})
    return teams, strength, recs


print('[1] 由已知强度生成的比赛能否还原强弱顺序')
teams, strength, recs = synthetic()
params = mc.fit(recs, max_iter=300)
check('样本量', params['n_matches'] == len(recs), params['n_matches'])
check('主场优势为正', params['home_adv'] > 0, params['home_adv'])
# 真实净实力 = att - def；拟合的 att-def 应与真实值正相关
pairs = []
for t in teams:
    true_net = strength[t][0] - strength[t][1]
    fit_net = params['teams'][t]['att'] - params['teams'][t]['def']
    pairs.append((true_net, fit_net))
pairs.sort()
n = len(pairs)


def _rank_corr(xs, ys):
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0] * len(v)
        for pos, i in enumerate(order):
            r[i] = pos
        return r
    rx, ry = ranks(xs), ranks(ys)
    mx = sum(rx) / len(rx)
    my = sum(ry) / len(ry)
    cov = sum((rx[i] - mx) * (ry[i] - my) for i in range(len(rx)))
    vx = sum((rx[i] - mx) ** 2 for i in range(len(rx))) ** 0.5
    vy = sum((ry[i] - my) ** 2 for i in range(len(ry))) ** 0.5
    return cov / (vx * vy) if vx and vy else 0.0


corr = _rank_corr([p[0] for p in pairs], [p[1] for p in pairs])
check('强弱排序正相关（Spearman>0.6）', corr > 0.6, round(corr, 3))

print('[2] 概率自洽')
mp = mc.outcome_probs(1.6, 1.1)
check('1X2 归一', abs(mp['home'] + mp['draw'] + mp['away'] - 1.0) < 1e-9)
check('主强于客', mp['home'] > mp['away'], round(mp['home'], 3))
check('总进球分布归一', abs(sum(mp['totals'].values()) - 1.0) < 1e-9)
check('平局概率合理区间', 0.15 < mp['draw'] < 0.40, round(mp['draw'], 3))

print('[3] 融合按权重')
mc.save_params(dict(params, weight=0.35), instance_path=os.path.dirname(os.path.abspath(__file__)))
# 参数文件写到上面的目录会污染仓库，这里改写到临时目录
import tempfile
tmpdir = tempfile.mkdtemp()
mc.save_params(dict(params, weight=0.35), instance_path=tmpdir)
p = mc.predict_match(teams[0], teams[1], win_odds=2.0, draw_odds=3.4, lose_odds=3.6, instance_path=tmpdir)
check('返回结构', p and p['p_home'] + p['p_draw'] + p['p_away'] == 1.0)
check('融合权重生效', abs(p['weight'] - 0.35) < 1e-9, p['weight'])
check('模型与市场都给了', bool(p['p_model']) and bool(p['p_market']))
p2 = mc.predict_match(teams[0], teams[1], win_odds=2.0, draw_odds=3.4, lose_odds=3.6, instance_path=tmpdir)
check('两次调用一致', p['p_home'] == p2['p_home'])
check('未知球队仍能出概率（att/def=0）',
      bool(mc.predict_match('NOT_A_TEAM', 'T00', instance_path=tmpdir)))

print('[4] 时间切分验证')
ev = mc.holdout_eval(recs, split=0.7)
check('评估可用', ev.get('ok') is True, ev.get('reason', ''))
check('测试集非空', (ev.get('n_test') or 0) >= 30, ev.get('n_test'))
check('概率指标有值', isinstance(ev.get('logloss_model'), float) and isinstance(ev.get('brier_model'), float))
check('模型优于基率（合成数据应有信号）', bool(ev.get('beat_base_logloss')) or bool(ev.get('beat_base_brier')),
      '%s vs %s' % (ev.get('logloss_model'), ev.get('logloss_base')))
check('平局概率质量合理（不是恒 0）', ev.get('mean_draw_prob', 0) >= 10, ev.get('mean_draw_prob'))

print('[5] 滚动起点验证（walk-forward）')
teams2, _str2, recs2 = synthetic(n_teams=12, n_rounds=80, seed=11)
wf = mc.walk_forward_eval(recs2, folds=4)
check('滚动验证可用', wf.get('ok') is True, wf.get('reason', ''))
check('至少 2 折', (wf.get('folds') or 0) >= 2, wf.get('folds'))
check('每折都有训练/测试段',
      all(f.get('train', 0) >= f.get('test', 0) > 0 for f in wf.get('folds_detail') or []))
check('至少一半的折优于基率', (wf.get('folds_beat_logloss') or 0) * 2 >= (wf.get('folds') or 1),
      '%s/%s' % (wf.get('folds_beat_logloss'), wf.get('folds')))
check('平均 logloss 优于基率', wf.get('mean_logloss_model', 9) < wf.get('mean_logloss_base', 0),
      '%s vs %s' % (wf.get('mean_logloss_model'), wf.get('mean_logloss_base')))

print('[6] 边界')
try:
    mc.fit(recs[:20])
    check('样本不足应报错', False)
except ValueError:
    check('样本不足应报错', True)
check('无参数文件返回 None', mc.predict_match('A', 'B', instance_path=os.path.join(tmpdir, 'nope')) is None)

print('[7] 概率分档报告（calibration_report）')
# 带联赛与日期的时间序列样本：calibration_report 需要时间切分
recs3 = [dict(r, league='L1', date='2025-%02d-01' % (i // 40 % 12 + 1), id=i)
         for i, r in enumerate(recs2)]
cal = mc.calibration_report(recs3, split=0.75)
check('报告可用', cal.get('ok') is True, cal.get('reason', ''))
check('结构完整',
      all(k in cal for k in ('buckets', 'draw_buckets', 'ece', 'mce', 'n_test', 'trained_on',
                             'mean_max_prob', 'mean_draw_prob', 'actual_draw_rate', 'draw_bias_pp')))
check('ECE 为有限数且非负',
      isinstance(cal.get('ece'), float) and 0 <= cal['ece'] < 100, cal.get('ece'))
check('置信档共 10 档', len(cal['buckets']) == 10, len(cal['buckets']))
check('分档样本和等于总数', sum(b['n'] for b in cal['buckets']) == cal['n_test'],
      (sum(b['n'] for b in cal['buckets']), cal['n_test']))
check('平局档共 5 档且样本和等于总数',
      len(cal['draw_buckets']) == 5 and sum(b['n'] for b in cal['draw_buckets']) == cal['n_test'])
check('平局档给出实测平局率',
      any(b['actual'] is not None for b in cal['draw_buckets']),
      ['%s:%s' % (b['label'], b['actual']) for b in cal['draw_buckets']])
check('平局偏差 = 预测均值 − 实测率',
      abs(cal['draw_bias_pp'] - round(cal['mean_draw_prob'] - cal['actual_draw_rate'], 1)) <= 0.11,
      '%s / %s / %s' % (cal['mean_draw_prob'], cal['actual_draw_rate'], cal['draw_bias_pp']))
cal2 = mc.calibration_report(recs3, split=0.75, params=params)
check('可直传线上参数评估（不再拟合）', cal2.get('ok') is True and cal2['trained_on'] == cal['trained_on'])

print('[8] 每联赛 att/def（per_league_params）')
check('默认关闭', params['per_league_params'] is False and params['league_teams'] == {})
pl = mc.fit(recs3, reg=3.0, per_league_params=True)
check('开关可跑通', pl['per_league_params'] is True and 'L1' in (pl.get('league_teams') or {}),
      list((pl.get('league_teams') or {}).keys()))
check('联赛内球队有独立 att/def',
      bool(pl['league_teams']['L1']) and 'att' in list(pl['league_teams']['L1'].values())[0])
tmpdir2 = tempfile.mkdtemp()
mc.save_params(pl, instance_path=tmpdir2)
back = mc.load_params(instance_path=tmpdir2)
check('参数文件可回读',
      back.get('per_league_params') is True and bool(back.get('league_teams')),
      back.get('per_league_min_matches'))
t1 = teams2[0]
pm_pl = mc.predict_match(t1, teams2[1], 'L1', instance_path=tmpdir2)
check('回读后能用联赛参数出概率',
      bool(pm_pl) and abs(sum(pm_pl['p_model']) - 1.0) < 0.01 and pm_pl['covered'] is True,
      pm_pl and pm_pl['p_model'])
base_fit = mc.fit(recs3, reg=3.0, per_league_params=False)
check('关闭时与默认完全一致（回归）',
      abs(base_fit['loglik'] - mc.fit(recs3, reg=3.0)['loglik']) < 1e-12
      and base_fit['league_teams'] == {},
      base_fit['loglik'])
sw = mc.holdout_sweep(recs3, split=0.75, regs=(3.0,), per_league=(False, True))
check('holdout_sweep 两套都跑通',
      sw.get('ok') is True and len([r for r in sw['rows'] if r.get('ok')]) == 2, sw.get('best'))

print('[9] 平局校准诊断')
dc = mc.draw_calibration(recs3, split=0.75)
check('诊断可用', dc.get('ok') is True, dc.get('reason', ''))
check('四类校正都给出结果',
      [c['method'] for c in dc.get('candidates') or []] == ['rho', 'draw_scale', 'temp', 'isotonic'],
      [c['method'] for c in dc.get('candidates') or []])
check('基线平局档实测率有输出',
      all(b['actual'] is not None or b['n'] == 0 for b in dc['baseline']['draw_buckets']))
check('给出明确建议（加/不加）',
      dc['recommend']['use'] in (True, False) and bool(dc['recommend']['reason']),
      dc['recommend']['reason'])
check('每条候选都报 holdout logloss 变化',
      all(isinstance(c['delta_logloss'], float) for c in dc['candidates']))

print('[10] 向后兼容')
frozen = {'version': 'dc-1.1', 'trained_at': '2026-01-01 00:00:00', 'n_matches': 200,
          'mu': 0.2753, 'home_adv': 0.1744, 'rho': -0.08, 'weight': 0.2,
          'teams': {'A': {'att': 0.2, 'def': -0.1}, 'B': {'att': -0.15, 'def': 0.05}},
          'leagues': {'L1': 0.06}}
tmpdir3 = tempfile.mkdtemp()
mc.save_params(frozen, instance_path=tmpdir3)
fp = mc.predict_match('A', 'B', 'L1', 2.1, 3.3, 3.4, instance_path=tmpdir3)
check('冻结数值不变',
      [fp['p_home'], fp['p_draw'], fp['p_away']] == [0.4565, 0.2732, 0.2703]
      and fp['p_model'] == [0.5077, 0.2369, 0.2554] and fp['p_market'] == [0.4437, 0.2823, 0.274],
      [fp['p_home'], fp['p_draw'], fp['p_away']])
old = dict(frozen)
for k in ('draw_scale', 'per_league_params', 'league_teams'):
    old.pop(k, None)
import json
with open(os.path.join(tmpdir3, 'model_params.json'), 'w', encoding='utf-8') as f:
    json.dump(old, f, ensure_ascii=False)
op = mc.predict_match('A', 'B', 'L1', 2.1, 3.3, 3.4, instance_path=tmpdir3)
check('旧参数文件缺新字段仍可用',
      bool(op) and op['rho'] == -0.08 and op['draw_scale'] == 1.0, op and op['draw_scale'])
import inspect
sig = list(inspect.signature(mc.predict_match).parameters)
check('predict_match 参数顺序不变',
      sig == ['home', 'away', 'league', 'win_odds', 'draw_odds', 'lose_odds', 'instance_path'], sig)
check('load/save/refresh 签名不变',
      list(inspect.signature(mc.load_params).parameters) == ['instance_path']
      and list(inspect.signature(mc.save_params).parameters) == ['params', 'instance_path']
      and list(inspect.signature(mc.refresh).parameters) == ['days', 'instance_path', 'reg', 'league_effects'])
check('holdout_eval 并入 calibration',
      isinstance(ev.get('calibration'), dict) and ev['calibration']['n'] == ev['n_test']
      and ev['calibration'].get('ece') is not None,
      ev.get('calibration') and ev['calibration'].get('ece'))
check('holdout_eval 报 best_per_league_params', 'best_per_league_params' in ev, ev.get('best_per_league_params'))

print()
if FAIL:
    print('RESULT: %d FAILED / %d passed' % (FAIL, OK))
    sys.exit(1)
print('RESULT: ALL OK (%d checks)' % OK)
