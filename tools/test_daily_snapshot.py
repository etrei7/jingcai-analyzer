# -*- coding: utf-8 -*-
"""每日推荐快照定时任务（tools/daily_job.py --task snapshot）的离线测试。

跑法：
  python -X utf8 tools/test_daily_snapshot.py
"""
import importlib.util
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP_DB = os.environ.get('JINGCAI_TMP_DB') or os.path.join(
    tempfile.gettempdir(), 'jingcai_tmp_snapshot_test.db')
os.environ['DATABASE_URL'] = 'sqlite:///' + TMP_DB.replace('\\', '/')
os.environ['SCHEDULER_ENABLED'] = '0'
os.environ.setdefault('MAINT_ENABLED', '0')
if os.path.exists(TMP_DB):
    try:
        os.remove(TMP_DB)
    except OSError:
        pass

CHECKS = []


def check(name, cond, detail=''):
    CHECKS.append((name, bool(cond), detail))


def _load_daily_job():
    p = os.path.join(ROOT, 'tools', 'daily_job.py')
    spec = importlib.util.spec_from_file_location('daily_job_under_test', p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    os.environ['SKIP_WARMUP'] = '1'
    import app as app_mod  # noqa: F401  （导入即初始化 db）
    import cache
    dj = _load_daily_job()

    check('snapshot 任务已注册', 'snapshot' in dj.TASKS and callable(dj.TASKS['snapshot']),
          repr(sorted(dj.TASKS)))

    calls = {'n': 0}
    fake = {'matches': [{'x': 1}, {'x': 2}], 'recommendations': [{'a': 1}],
            'stats': {'source': '竞彩官方', 'update_time': '2026-12-21 12:00:00'}}
    ctx = {}

    def fake_build():
        import flask
        calls['n'] += 1
        ctx['has_app_context'] = flask.has_app_context()
        return fake

    saved = []
    orig_build, orig_save = cache._build_payload, cache._save_snapshot
    try:
        cache._build_payload = fake_build
        cache._save_snapshot = lambda p: saved.append(p)
        cache._cache.clear()

        res = dj.TASKS['snapshot']()
        check('同步调用一次 _build_payload', calls['n'] == 1, 'n=%d' % calls['n'])
        check('build 在 Flask app context 内执行', ctx.get('has_app_context') is True, repr(ctx))
        check('返回 matches/recommendations 数量',
              res.get('matches') == 2 and res.get('recommendations') == 1, repr(res))
        check('返回数据源与更新时间',
              res.get('source') == '竞彩官方' and res.get('update_time') == '2026-12-21 12:00:00',
              repr(res))
        check('写入内存缓存', (cache._cache.get('data') or {}).get('payload') is fake)
        check('落盘快照被调用', saved == [fake])

        # 降级/模拟数据：不覆盖旧缓存、不落盘（也不能把模拟数据写进历史 —— 由 _build_payload 内部守卫）
        old = {'tag': 'old'}
        cache._cache['data'] = {'ts': 0, 'payload': old}
        saved.clear()
        cache._build_payload = lambda: {'matches': [], 'recommendations': [],
                                        'stats': {'source': '模拟数据'}}
        dj.TASKS['snapshot']()
        check('降级数据不覆盖旧缓存', cache._cache['data']['payload'] is old)
        check('降级数据不落盘', saved == [], repr(saved))
    finally:
        cache._build_payload = orig_build
        cache._save_snapshot = orig_save

    failed = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(('  OK  ' if ok else '  FAIL') + ' ' + name +
              (('  [' + detail + ']') if detail and not ok else ''))
    print('RESULT: %s (%d checks)' % ('ALL OK' if not failed else 'FAILED %d' % len(failed), len(CHECKS)))

    try:
        from models import db
        db.session.remove()
        db.engine.dispose()
    except Exception:
        pass
    try:
        if os.path.exists(TMP_DB):
            os.remove(TMP_DB)
    except OSError:
        pass
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()
