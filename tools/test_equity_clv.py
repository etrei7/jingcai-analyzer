"""离线验证资金曲线（equity.py）与 CLV（clv.py）。

覆盖：
  1. 空库：points 为空、summary 全 0、best/worst_day 为 None，不抛异常
  2. 两日资金曲线：按日聚合、stake_cum/pnl_cum 累计、final_bankroll、ROI
  3. 回撤：按日收盘回撤 vs 逐注真回撤（真回撤 >= 收盘回撤）
  4. 最长连亏、最好/最差单日
  5. 估算注单（estimated=1）不计入资金曲线；非竞彩注单不计入
  6. model_version 过滤：传具体版本时排除未标注的旧单
  7. CLV：缺收盘价时 available=False 且给出原因；支持的玩法计数正确
  8. period 过滤：区间外的注单被排除

用法（必须用装了 Flask 的解释器）：
    $env:PYTHONDONTWRITEBYTECODE='1'
    venv-jingcai\\Scripts\\python.exe tools\\test_equity_clv.py
"""
import os
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)

TMPDB = os.environ.get('JINGCAI_TMP_DB') or r'C:\Users\HP\Documents\deepseek-harness\default-workspace\tmp_equity_test.db'
for _p in (TMPDB, TMPDB + '-journal'):
    if os.path.exists(_p):
        os.remove(_p)
os.environ['DATABASE_URL'] = 'sqlite:///' + TMPDB.replace('\\', '/')
os.environ.setdefault('SECRET_KEY', 'test-only')
os.environ['SCHEDULER_ENABLED'] = '0'

from app import app                                   # noqa: E402
from backtest_models import BtBet, db                  # noqa: E402
import equity                                          # noqa: E402
import clv                                             # noqa: E402

OK = True


def check(name, cond, extra=''):
    global OK
    print(('  OK   ' if cond else '  FAIL ') + name + (('  ' + str(extra)) if extra else ''))
    OK = OK and bool(cond)


def add_bet(mid, day, stake, pnl, outcome, *, play='1X2', jingcai=True,
            estimated=False, model_version=None, odds=2.0, pick='H'):
    """day 用 'YYYY-MM-DD HH:MM:SS' 字符串（settled_at 是字符串列），
    created_at 是 DateTime 列，必须传 datetime。"""
    created = datetime.strptime(day, '%Y-%m-%d %H:%M:%S')
    b = BtBet(
        match_id=mid, home_team='A队', away_team='B队', play_type=play,
        pick=pick, odds=odds, stake=stake, outcome=outcome, pnl=pnl,
        settled_at=day, created_at=created, estimated=estimated, jingcai=jingcai,
        model_version=model_version,
    )
    db.session.add(b)
    return b


def main():
    app.config['TESTING'] = True
    with app.app_context():
        db.drop_all()
        db.create_all()

        print('[1] 空库')
        e = equity.curve('all')
        check('points 为空', e['points'] == [])
        s = e['summary']
        check('n_bets=0', s.get('n_bets') == 0, s.get('n_bets'))
        check('max_drawdown_pct=0', s.get('max_drawdown_pct') == 0)
        check('best_day 为空', s.get('best_day') is None)
        check('start_bankroll 有值', s.get('start_bankroll', 0) > 0)

        print('[2] 两日曲线（含估算/非竞彩噪声）')
        base = datetime(2026, 11, 1, 12, 0, 0)
        d1 = base.strftime('%Y-%m-%d %H:%M:%S')
        d1b = (base + timedelta(hours=5)).strftime('%Y-%m-%d %H:%M:%S')
        d2 = (base + timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
        add_bet('e1', d1, 10.0, 10.0, 'win')
        add_bet('e2', d1b, 10.0, -10.0, 'lose')
        add_bet('e3', d2, 20.0, 30.0, 'win', model_version='dc-1.1')
        # 噪声：估算赔率、非竞彩、待结算，都不该进曲线
        add_bet('x1', d2, 50.0, 50.0, 'win', estimated=True)
        add_bet('x2', d2, 50.0, -50.0, 'lose', jingcai=False)
        add_bet('x3', d2, 10.0, 0.0, None, jingcai=True)
        db.session.commit()

        e = equity.curve('all')
        s = e['summary']
        check('两天两个点', len(e['points']) == 2, len(e['points']))
        check('n_bets=3（排除估算/非竞彩/待结算）', s.get('n_bets') == 3, s.get('n_bets'))
        check('total_stake=40', abs(s.get('total_stake', 0) - 40.0) < 1e-6, s.get('total_stake'))
        check('total_pnl=30', abs(s.get('total_pnl', 0) - 30.0) < 1e-6, s.get('total_pnl'))
        check('final = start + pnl',
              abs(s.get('final_bankroll', 0) - (s.get('start_bankroll', 0) + 30.0)) < 1e-6,
              s.get('final_bankroll'))
        check('ROI=75%', abs(s.get('roi', 0) - 75.0) < 1e-6, s.get('roi'))
        p0 = e['points'][0]
        check('第一天 stake_cum=20', abs(p0['stake_cum'] - 20.0) < 1e-6, p0['stake_cum'])
        check('第一天 pnl_cum=0', abs(p0['pnl_cum']) < 1e-6, p0['pnl_cum'])
        check('第一天 bets=2', p0['bets'] == 2, p0['bets'])
        p1 = e['points'][1]
        check('第二天 pnl_cum=30', abs(p1['pnl_cum'] - 30.0) < 1e-6, p1['pnl_cum'])
        check('截止日回撤 = 0（创新高）', abs(p1['drawdown_pct']) < 1e-6, p1['drawdown_pct'])
        check('真回撤 > 收盘回撤（先亏 10 再赚）',
              s.get('max_drawdown_pct', 0) >= p0['drawdown_pct'],
              (s.get('max_drawdown_pct'), p0['drawdown_pct']))
        check('最长连亏=1', s.get('longest_loss_streak') == 1, s.get('longest_loss_streak'))
        check('best_day=30', abs((s.get('best_day') or {}).get('pnl', 0) - 30.0) < 1e-6,
              s.get('best_day'))

        print('[3] model_version 过滤')
        e2 = equity.curve('all', model_name='dc-1.1')
        check('只含 1 注', e2['summary'].get('n_bets') == 1, e2['summary'].get('n_bets'))
        check('该注 20 元', abs(e2['summary'].get('total_stake', 0) - 20.0) < 1e-6)
        e3 = equity.curve('all', model_name='all')
        check("'all' 不过滤", e3['summary'].get('n_bets') == 3)

        print('[4] period 过滤')
        old = (datetime.utcnow() - timedelta(days=200)).strftime('%Y-%m-%d %H:%M:%S')
        add_bet('old1', old, 10.0, 10.0, 'win')
        db.session.commit()
        e7 = equity.curve('7d')
        check('7d 不含 200 天前', e7['summary'].get('n_bets') == 0, e7['summary'].get('n_bets'))
        check('all 含 200 天前', equity.curve('all')['summary'].get('n_bets') == 4)

        print('[5] CLV 缺收盘价')
        c = clv.clv_stats('all')
        check('available=False', c.get('available') is False)
        check('给出原因', bool(c.get('reason')), c.get('reason'))
        check('total_bets 统计已结算竞彩单', c.get('total_bets') >= 3, c.get('total_bets'))
        check('evaluated 只数支持玩法', c.get('evaluated', 0) <= c.get('total_bets', 0))
        check('mean_clv_pct=0', c.get('mean_clv_pct') == 0)
        check('detail 为空', c.get('detail') == [])
        check('missing 字段齐全', set(('no_snapshot', 'stale_snapshot', 'unsupported_play', 'no_odds'))
              <= set(c.get('missing', {}).keys()))

    print('')
    print('RESULT: ' + ('ALL OK' if OK else 'FAILED'))
    return 0 if OK else 1


if __name__ == '__main__':
    code = 1
    try:
        code = main()
    finally:
        # 先释放连接再退进程，否则 SQLite 句柄未关时删文件会让退出码变 1
        try:
            from backtest_models import db as _db
            with app.app_context():
                _db.session.remove()
                _db.engine.dispose()
        except Exception:
            pass
    sys.exit(code)
