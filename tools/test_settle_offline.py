"""离线验证结算链路与统计口径（不联网、不碰线上库）。

覆盖：
  1. _parse_ev_dt / _pick_by_date 的日期消歧（同名球队 7 天两场，不能按"第一个赛果"结算）
  2. settle_finished 端到端：ID/队名兜底 + 比分快照 + 多候选消歧 + 无日期时放弃结算
  3. _eval_play：OU 走盘退本金、TG、CS、HTFT 基本判定
  4. compute_summary：period 真过滤、估算赔率不计入总注数、void 单列不入亏损
  5. calibration._stat：盈亏平衡率用 mean(1/odds) 而不是 1/mean(odds)
  6. backfill_halftime：HTFT 半场比分回填、缺半场不改判、幂等、歧义放弃
  7. settlement_coverage：覆盖率口径与按玩法分组
  8. 匹配质量守卫：>3 天多候选放弃、单候选仍结算、skipped 统计暴露

用法（必须用装了 Flask 的解释器，并禁止写 __pycache__）：
    $env:PYTHONDONTWRITEBYTECODE='1'
    venv-jingcai\\Scripts\\python.exe tools\\test_settle_offline.py
"""
import os
import sys
import types
from datetime import datetime, timedelta, timezone

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)

import tempfile
TMPDB = os.environ.get('JINGCAI_TMP_DB') or os.path.join(tempfile.gettempdir(), 'jingcai_tmp_settle.db')
for _p in (TMPDB, TMPDB + '-journal'):
    if os.path.exists(_p):
        os.remove(_p)
os.environ['DATABASE_URL'] = 'sqlite:///' + TMPDB.replace('\\', '/')
os.environ.setdefault('SECRET_KEY', 'test-only')
os.environ['SCHEDULER_ENABLED'] = '0'   # 测试进程不要拉起后台调度线程

from app import app                                    # noqa: E402
import backtest as bt                                  # noqa: E402
import bizzoiro_client as bz                           # noqa: E402
import calibration                                     # noqa: E402
import data_pipeline as dp                             # noqa: E402
from backtest_models import BtBet, db                  # noqa: E402

OK = True


def check(name, cond, extra=''):
    global OK
    print(('  OK   ' if cond else '  FAIL ') + name + (('  ' + str(extra)) if extra else ''))
    OK = OK and bool(cond)


def _utc(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def main():
    print('[1] 日期解析 / 消歧')
    ev = {'commence_utc': '2026-11-23T11:30:00Z'}
    check('commence_utc 可解析', dp._parse_ev_dt(ev) == datetime(2026, 11, 23, 11, 30))
    check('无日期字段返回 None', dp._parse_ev_dt({'home_team': 'x'}) is None)

    base = datetime(2026, 11, 23, 20, 0)
    near = {'commence_utc': _utc(base - timedelta(hours=2))}
    far = {'commence_utc': _utc(base - timedelta(days=9))}
    check('唯一候选直接采用', dp._pick_by_date([near], base) is near)
    check('多候选按最近日期', dp._pick_by_date([far, near], base) is near)
    check('超出窗口的候选被排除', dp._pick_by_date([far], base + timedelta(days=30)) is far)
    check('多候选且无日期信息则放弃', dp._pick_by_date([{}, {}], base) is None)

    print('[1b] _settle_window 日期窗口')
    _wnow = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)
    class _B(object):
        def __init__(self, ca):
            self.created_at = ca
    _w1 = dp._settle_window([_B(datetime(2026, 12, 8, 12, 0)), _B(datetime(2026, 12, 15, 3, 0))], now=_wnow)
    check('窗口 = 最早注单创建日-2天 .. 最晚注单创建日+2天', _w1 == ('2026-12-06', '2026-12-17'), _w1)
    _w2 = dp._settle_window([], now=_wnow)
    check('无待结算回退近 7 天', _w2 == ('2026-12-14', '2026-12-21'), _w2)
    _w3 = dp._settle_window([_B(datetime(2026, 1, 1, 0, 0))], now=_wnow)
    check('窗口不超过 max_days 上限', _w3[0] == '2026-11-06', _w3)

    print('[2] settle_finished 端到端')
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today_ev = {
        'id': '9001', 'home_team': '甲队', 'away_team': '乙队', 'status': 'finished',
        'home_score': 2, 'away_score': 1, 'home_score_ht': 1, 'away_score_ht': 0,
        'commence_utc': _utc(now - timedelta(hours=1)),
    }
    old_ev = {
        'id': '9002', 'home_team': '甲队', 'away_team': '乙队', 'status': 'finished',
        'home_score': 0, 'away_score': 3,
        'commence_utc': _utc(now - timedelta(days=6)),
    }
    # 同名对阵、都没有日期字段 → 无法消歧，必须放弃结算
    amb_a = {'id': '9101', 'home_team': '丙队', 'away_team': '丁队', 'status': 'finished',
             'home_score': 1, 'away_score': 0}
    amb_b = {'id': '9102', 'home_team': '丙队', 'away_team': '丁队', 'status': 'finished',
             'home_score': 0, 'away_score': 1}
    # 未开赛事件：接口同样返回 200，比分是 0-0 默认值 —— 绝不能按平局结算
    upcoming_ev = {'id': '9201', 'home_team': '戊队', 'away_team': '己队', 'status': 'notstarted',
                   'home_score': 0, 'away_score': 0}

    with app.app_context():
        db.create_all()
        today_bet = BtBet(match_id='周一201', home_team='甲队', away_team='乙队',
                          play_type='1X2', pick='H', odds=1.8, stake=1.0,
                          jingcai=True, created_at=now)
        old_bet = BtBet(match_id='周一202', home_team='甲队', away_team='乙队',
                        play_type='1X2', pick='H', odds=1.8, stake=1.0,
                        jingcai=True, created_at=now - timedelta(days=6))
        amb_bet = BtBet(match_id='周一203', home_team='丙队', away_team='丁队',
                        play_type='1X2', pick='H', odds=1.9, stake=1.0,
                        jingcai=True, created_at=now)
        up_bet = BtBet(match_id='9201', home_team='戊队', away_team='己队',
                       play_type='1X2', pick='H', odds=2.0, stake=1.0,
                       jingcai=True, created_at=now)
        db.session.add_all([today_bet, old_bet, amb_bet, up_bet])
        db.session.commit()

        bz.API_KEY = 'offline-test'
        _win_calls = []
        def _fake_ff(**kw):
            _win_calls.append(kw)
            return [today_ev, old_ev, amb_a, amb_b, upcoming_ev]
        bz.fetch_finished_events = _fake_ff
        n = dp.settle_finished()
        db.session.expire_all()
        _exp_from = (now - timedelta(days=8)).strftime('%Y-%m-%d')
        check('按待结算注单窗口拉赛果（覆盖 6 天前的旧注单，而非固定近 7 天）',
              bool(_win_calls) and _win_calls[0].get('date_from') <= _exp_from
              and _win_calls[0].get('limit', 0) >= 4000,
              _win_calls[:1])
        db.session.expire_all()

        t = BtBet.query.filter_by(match_id='周一201').first()
        o = BtBet.query.filter_by(match_id='周一202').first()
        a = BtBet.query.filter_by(match_id='周一203').first()

        check('结算了 2 条（第三条歧义放弃）', n == 2, 'n=%s' % n)
        check('今天的注单按今天赛果判胜', t.outcome == 'win' and abs((t.pnl or 0) - 0.8) < 1e-9,
              '%s/%s' % (t.outcome, t.pnl))
        check('6 天前的注单按 6 天前赛果判负（不串场）', o.outcome == 'lose' and abs((o.pnl or 0) + 1.0) < 1e-9,
              '%s/%s' % (o.outcome, o.pnl))
        check('比分快照已写入', (t.home_score, t.away_score, t.home_score_ht, t.away_score_ht) == (2, 1, 1, 0),
              (t.home_score, t.away_score, t.home_score_ht, t.away_score_ht))
        check('歧义场次保持未结算', a.outcome is None and a.settled_at is None,
              '%s/%s' % (a.outcome, a.settled_at))
        u = BtBet.query.filter_by(match_id='9201').first()
        check('未开赛的 0-0 事件不结算（不做"踢完没有"判断会误判平局）',
              u.outcome is None and u.settled_at is None, '%s/%s' % (u.outcome, u.settled_at))
        check('is_finished_event 认得 finished', dp.is_finished_event({'status': 'finished'}))
        check('is_finished_event 拒绝 notstarted 与 0-0',
              not dp.is_finished_event({'status': 'notstarted', 'home_score': 0, 'away_score': 0}))
        check('is_finished_event 无状态字段时不放行', not dp.is_finished_event({'home_score': 1, 'away_score': 0}))

        print('[3] _eval_play 边界')
        ou = BtBet(match_id='T1', play_type='OU', pick='O30', odds=1.95, stake=1.0, jingcai=True)
        check('大小球走盘退本金', bt._eval_play(ou, 'H', 2, 1, None, None, 1.0) == ('void', 0.0))
        ou2 = BtBet(match_id='T2', play_type='OU', pick='O25', odds=1.95, stake=1.0, jingcai=True)
        check('大小球大球命中', bt._eval_play(ou2, 'H', 2, 1, None, None, 1.0)[0] == 'win')
        tg = BtBet(match_id='T3', play_type='TG', pick='3', odds=4.0, stake=1.0, jingcai=True)
        check('总进球精确命中', bt._eval_play(tg, 'H', 2, 1, None, None, 1.0)[0] == 'win')
        cs = BtBet(match_id='T4', play_type='CS', pick='2-1', odds=7.0, stake=1.0, jingcai=True)
        check('比分命中', bt._eval_play(cs, 'H', 2, 1, None, None, 1.0)[0] == 'win')
        htft = BtBet(match_id='T5', play_type='HTFT', pick='HH', odds=9.0, stake=1.0, jingcai=True)
        check('半全场命中', bt._eval_play(htft, 'H', 2, 1, 1, 0, 1.0)[0] == 'win')
        check('半全场缺半场比分判作废', bt._eval_play(htft, 'H', 2, 1, None, None, 1.0) == ('void', 0.0))

        print('[4] compute_summary 口径')
        for b in BtBet.query.filter(BtBet.match_id.like('周一2%')).all():
            db.session.delete(b)
        db.session.commit()
        d7 = _utc(datetime.now() - timedelta(days=1))
        d30 = _utc(datetime.now() - timedelta(days=30))
        rows = [
            BtBet(match_id='S1', play_type='1X2', pick='H', odds=2.0, stake=1.0, pnl=1.0,
                  outcome='win', settled_at=d7, jingcai=True, estimated=False),
            BtBet(match_id='S2', play_type='1X2', pick='H', odds=2.0, stake=1.0, pnl=-1.0,
                  outcome='lose', settled_at=d7, jingcai=True, estimated=False),
            BtBet(match_id='S3', play_type='1X2', pick='H', odds=2.0, stake=1.0, pnl=0.0,
                  outcome='void', settled_at=d7, jingcai=True, estimated=False),
            BtBet(match_id='S4', play_type='CS', pick='1-0', odds=8.0, stake=1.0, pnl=7.0,
                  outcome='win', settled_at=d7, jingcai=True, estimated=True),
            BtBet(match_id='S5', play_type='1X2', pick='H', odds=2.0, stake=1.0, pnl=1.0,
                  outcome='win', settled_at=d30, jingcai=True, estimated=False),
            BtBet(match_id='S6', play_type='1X2', pick='H', odds=2.0, stake=1.0, jingcai=True),
        ]
        db.session.add_all(rows)
        db.session.commit()

        s_all = bt.compute_summary('all')
        check('估算赔率不计入总注数', s_all['total_bets'] == 4, s_all['total_bets'])
        check('void 单列且不计入亏损', s_all['voids'] == 1 and s_all['losses'] == 1, s_all['losses'])
        check('命中率只按胜负计算', s_all['hit_rate'] == 66.7, s_all['hit_rate'])
        check('ROI 只按已决注单本金', abs(s_all['roi'] - 33.3) < 1e-6, s_all['roi'])
        check('估算玩法单独计数', s_all['estimated_total'] == 1, s_all['estimated_total'])
        check('待结算数量（含未开赛被拒结算的那条）', s_all['pending'] == 2, s_all['pending'])

        s7 = bt.compute_summary('7d')
        check('period=7d 真正过滤掉 30 天前的注单', s7['total_bets'] == 3, s7['total_bets'])
        check('period=7d 命中率', s7['hit_rate'] == 50.0, s7['hit_rate'])

        print('[5] calibration 盈亏平衡率')
        d = {}
        calibration._add(d, 'k', types.SimpleNamespace(odds=1.5, outcome='win'))
        calibration._add(d, 'k', types.SimpleNamespace(odds=3.0, outcome='lose'))
        st = calibration._stat(d['k'])
        check('用 mean(1/odds) 得 50.0%', st['required_rate'] == 50.0, st['required_rate'])
        check('1/mean 的旧算法会是 44.4%', round((1 / st['avg_odds']) * 100, 1) == 44.4, st['avg_odds'])
        check('赔率缺失不进 break-even', calibration._stat(
            {'n': 1, 'wins': 0, 'odds_sum': 0.0, 'inv_sum': 0.0, 'inv_n': 0})['required_rate'] == 0.0)

        print('[6] backfill_halftime 半场比分回填')
        for _old in BtBet.query.all():
            db.session.delete(_old)
        db.session.commit()
        now6 = datetime.now(timezone.utc).replace(tzinfo=None)

        def _iso(d):
            return d.strftime('%Y-%m-%dT%H:%M:%SZ')

        # 9301：有半场比分 → 能救回；9302：只有全场 → 保持作废；9304：未开赛 → 不动
        ht_ev = {'id': '9301', 'home_team': '戊队', 'away_team': '己队', 'status': 'finished',
                 'home_score': 2, 'away_score': 1, 'home_score_ht': 1, 'away_score_ht': 0,
                 'event_date': _iso(now6 - timedelta(hours=2))}
        no_ht_ev = {'id': '9302', 'home_team': '戊队', 'away_team': '己队', 'status': 'finished',
                    'home_score': 1, 'away_score': 1}
        pending_ev = {'id': '9304', 'home_team': '庚队', 'away_team': '辛队', 'status': 'notstarted',
                      'home_score': 0, 'away_score': 0}
        # 周一204：队名+日期唯一命中
        ev_204 = {'id': '9404', 'home_team': '队A', 'away_team': '队B', 'status': 'finished',
                  'home_score': 2, 'away_score': 1, 'home_score_ht': 1, 'away_score_ht': 0,
                  'event_date': _iso(now6 - timedelta(days=1))}
        # 周一205：±3 天窗口内 2 个候选 + 窗口外 1 个 → 无法确认，必须放弃
        ev_205a = {'id': '9505', 'home_team': '多队', 'away_team': '歧队', 'status': 'finished',
                   'home_score': 1, 'away_score': 0, 'home_score_ht': 1, 'away_score_ht': 0,
                   'event_date': _iso(now6 - timedelta(days=1))}
        ev_205b = {'id': '9506', 'home_team': '多队', 'away_team': '歧队', 'status': 'finished',
                   'home_score': 0, 'away_score': 1, 'home_score_ht': 0, 'away_score_ht': 1,
                   'event_date': _iso(now6 - timedelta(days=2))}
        ev_205c = {'id': '9507', 'home_team': '多队', 'away_team': '歧队', 'status': 'finished',
                   'home_score': 3, 'away_score': 0, 'home_score_ht': 2, 'away_score_ht': 0,
                   'event_date': _iso(now6 - timedelta(days=12))}
        # 周一206：唯一候选，即使日期差 8 天也按唯一候选结算
        ev_206 = {'id': '9608', 'home_team': '远队', 'away_team': '单队', 'status': 'finished',
                  'home_score': 0, 'away_score': 0, 'home_score_ht': 0, 'away_score_ht': 0,
                  'event_date': _iso(now6 - timedelta(days=8))}

        def _ht_bet(mid, home, away, pick, created, outcome='void'):
            return BtBet(match_id=mid, home_team=home, away_team=away, play_type='HTFT',
                         pick=pick, odds=9.0 if pick == 'HH' else 7.0, stake=1.0,
                         outcome=outcome, pnl=0.0,
                         settled_at=(_utc(created) if outcome else None),
                         jingcai=True, created_at=created)

        db.session.add_all([
            _ht_bet('9301', '戊队', '己队', 'HH', now6 - timedelta(hours=2)),
            _ht_bet('9302', '戊队', '己队', 'HH', now6 - timedelta(hours=3)),
            _ht_bet('周一204', '队A', '队B', 'HH', now6 - timedelta(days=1)),
            _ht_bet('9304', '庚队', '辛队', 'HH', now6 - timedelta(hours=4), outcome=None),
            _ht_bet('周一205', '多队', '歧队', 'HH', now6 - timedelta(days=1)),
            _ht_bet('周日206', '远队', '单队', 'DD', now6 - timedelta(days=1)),
        ])
        db.session.commit()
        # 注意：206 用 '周日206' 而事件里的 id 不同，避免被当成数字ID直查

        _id_events = {'9301': ht_ev, '9302': no_ht_ev, '9304': pending_ev}
        _orig_get = requests.get

        def _fake_get(url, **kw):
            _eid = str(url).rstrip('/').split('/')[-1]
            _ev = _id_events.get(_eid)
            if _ev is None:
                return types.SimpleNamespace(status_code=404, json=lambda: {})
            return types.SimpleNamespace(status_code=200, json=lambda: _ev)

        requests.get = _fake_get
        _orig_fetch = bz.fetch_finished_events
        _name_events = [ev_204, ev_205a, ev_205b, ev_205c, ev_206]
        bz.fetch_finished_events = lambda date_from=None, date_to=None, limit=400, **kw: list(_name_events)
        try:
            st = dp.backfill_halftime(days=90, limit=400)
            db.session.expire_all()

            b1 = BtBet.query.filter_by(match_id='9301').first()
            check('半场比分能回填 HTFT（void → win）',
                  b1.outcome == 'win' and abs((b1.pnl or 0) - 8.0) < 1e-9,
                  '%s/%s' % (b1.outcome, b1.pnl))
            check('bt_bets 四列比分快照写入正确',
                  (b1.home_score, b1.away_score, b1.home_score_ht, b1.away_score_ht) == (2, 1, 1, 0),
                  (b1.home_score, b1.away_score, b1.home_score_ht, b1.away_score_ht))
            b2 = BtBet.query.filter_by(match_id='9302').first()
            check('拿不到半场比分不改判（保持 void，不写假快照）',
                  b2.outcome == 'void' and b2.home_score_ht is None,
                  '%s/%s' % (b2.outcome, b2.home_score_ht))
            b3 = BtBet.query.filter_by(match_id='周一204').first()
            check('队名+日期唯一命中也能回填', b3.outcome == 'win' and abs((b3.pnl or 0) - 8.0) < 1e-9,
                  '%s/%s' % (b3.outcome, b3.pnl))
            b4 = BtBet.query.filter_by(match_id='9304').first()
            check('未开赛事件不回填（保持待结算）',
                  b4.outcome is None and b4.settled_at is None, '%s/%s' % (b4.outcome, b4.settled_at))
            b5 = BtBet.query.filter_by(match_id='周一205').first()
            check('±3 天窗口内多候选 → 放弃结算并计入 skipped',
                  b5.outcome == 'void' and st.get('skipped') == 1,
                  '%s/skipped=%s' % (b5.outcome, st.get('skipped')))
            b6 = BtBet.query.filter_by(match_id='周日206').first()
            check('单候选（日期偏远）仍结算', b6.outcome == 'win' and abs((b6.pnl or 0) - 6.0) < 1e-9,
                  '%s/%s' % (b6.outcome, b6.pnl))
            check('回填统计字段齐全且 filled+still_missing+skipped==scanned',
                  st.get('scanned') == 6 and st.get('filled') == 3 and st.get('checked') == 4
                  and st.get('still_missing') == 2 and st.get('skipped') == 1
                  and st.get('no_ht') == 1
                  and st['filled'] + st['still_missing'] + st['skipped'] == st['scanned'],
                  st)
            check('按来源计数正确（事件ID 2 条 / 队名 2 条）',
                  st.get('by_id') == 2 and st.get('by_name') == 2,
                  'by_id=%s by_name=%s' % (st.get('by_id'), st.get('by_name')))
            st2 = dp.backfill_halftime(days=90, limit=400)
            db.session.expire_all()
            b1b = BtBet.query.filter_by(match_id='9301').first()
            check('重复调用幂等（不再救回、已定结论不变）',
                  st2.get('filled') == 0 and st2.get('scanned') == 3 and b1b.outcome == 'win',
                  'filled=%s scanned=%s outcome=%s' % (st2.get('filled'), st2.get('scanned'), b1b.outcome))
        finally:
            requests.get = _orig_get
            bz.fetch_finished_events = _orig_fetch

        print('[7] settlement_coverage 覆盖率')
        for _old in BtBet.query.all():
            db.session.delete(_old)
        db.session.commit()
        db.session.add_all([
            BtBet(match_id='C1', play_type='1X2', pick='H', odds=2.0, stake=1.0, outcome='win',
                  pnl=1.0, settled_at=_utc(now6), home_score=2, away_score=0,
                  home_score_ht=1, away_score_ht=0, jingcai=True),
            BtBet(match_id='C2', play_type='1X2', pick='H', odds=2.0, stake=1.0, outcome='lose',
                  pnl=-1.0, settled_at=_utc(now6), home_score=0, away_score=1, jingcai=True),
            BtBet(match_id='C3', play_type='1X2', pick='H', odds=2.0, stake=1.0, outcome='win',
                  pnl=1.0, settled_at=_utc(now6), jingcai=True),
            BtBet(match_id='C4', play_type='HTFT', pick='HH', odds=5.0, stake=1.0, outcome='win',
                  pnl=4.0, settled_at=_utc(now6), home_score=2, away_score=1,
                  home_score_ht=1, away_score_ht=0, jingcai=True),
            BtBet(match_id='C5', play_type='HTFT', pick='HH', odds=5.0, stake=1.0, jingcai=True),
        ])
        db.session.commit()
        cov = dp.settlement_coverage()
        check('覆盖率总量正确（total=5/settled=4/with_score=3）',
              (cov['total'], cov['settled'], cov['with_score']) == (5, 4, 3),
              (cov['total'], cov['settled'], cov['with_score']))
        check('score_ratio 达标（3/4=75.0）', cov['score_ratio'] == 75.0, cov['score_ratio'])
        check('ht_ratio 达标（2/4=50.0）', cov['ht_ratio'] == 50.0, cov['ht_ratio'])
        check('按玩法给 with_score 比例（1X2=66.67 / HTFT=100.0）',
              cov['by_play'].get('1X2', {}).get('score_ratio') == 66.67
              and cov['by_play'].get('HTFT', {}).get('score_ratio') == 100.0,
              cov.get('by_play'))
        check('覆盖率字段齐全', all(k in cov for k in ('total', 'settled', 'with_score', 'with_ht',
                                                   'score_ratio', 'ht_ratio', 'by_play')))

        print('[8] 匹配质量守卫（>3 天多候选放弃）')
        _m = datetime(2026, 11, 23, 20, 0)
        _a = {'id': 'A1', 'commence_utc': _utc(_m - timedelta(days=1))}
        _b = {'id': 'A2', 'commence_utc': _utc(_m - timedelta(days=2))}
        _c = {'id': 'A3', 'commence_utc': _utc(_m - timedelta(days=10))}
        check('窗口内 2 候选 + 窗口外 1 候选 → 放弃', dp._pick_by_date([_a, _b, _c], _m) is None)
        check('单候选（超窗）仍结算', dp._pick_by_date([_c], _m) is _c)
        _near = {'id': 'A4', 'commence_utc': _utc(_m - timedelta(hours=2))}
        check('窗口内唯一候选 + 窗口外候选 → 取窗口内', dp._pick_by_date([_near, _c], _m) is _near)
        check('event_date（线上真实字段）可解析',
              dp._parse_ev_dt({'event_date': '2026-11-23T11:30:00Z'}) == datetime(2026, 11, 23, 11, 30))

        for _old in BtBet.query.all():
            db.session.delete(_old)
        db.session.commit()
        _amb1 = {'id': '9801', 'home_team': '壬队', 'away_team': '癸队', 'status': 'finished',
                 'home_score': 1, 'away_score': 0}
        _amb2 = {'id': '9802', 'home_team': '壬队', 'away_team': '癸队', 'status': 'finished',
                 'home_score': 0, 'away_score': 1}
        db.session.add(BtBet(match_id='周一299', home_team='壬队', away_team='癸队', play_type='1X2',
                             pick='H', odds=1.9, stake=1.0, jingcai=True, created_at=now6))
        db.session.commit()
        bz.fetch_finished_events = lambda **kw: [_amb1, _amb2]
        st8 = dp.settle_finished(return_stats=True)
        db.session.expire_all()
        _b8 = BtBet.query.filter_by(match_id='周一299').first()
        check('settle_finished(return_stats=True) 暴露 skipped',
              isinstance(st8, dict) and st8.get('skipped') == 1 and st8.get('settled') == 0, st8)
        check('歧义注单保持未结算', _b8.outcome is None and _b8.settled_at is None, '%s' % _b8.outcome)
        check('默认返回值仍是 int（兼容 maintenance / daily_job）', isinstance(dp.settle_finished(), int))

    print('RESULT: ' + ('ALL OK' if OK else 'FAIL'))
    try:
        os.remove(TMPDB)
    except OSError:
        pass
    return 0 if OK else 1


if __name__ == '__main__':
    sys.exit(main())
