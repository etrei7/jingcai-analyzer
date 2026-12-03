"""缓存单飞 + 异步回测任务的集成测试（需要 Flask）。

跑法：
  set DATABASE_URL=sqlite:///...\\tmp_cache_job.db & set SCHEDULER_ENABLED=0
  venv-jingcai\\Scripts\\python.exe tools\\test_cache_job.py
"""
import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP_DB = os.environ.get('JINGCAI_TMP_DB') or os.path.join(
    ROOT, 'tmp_cache_job_test.db')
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


def main():
    import app as app_mod
    import cache

    app = app_mod.app
    app.config['TESTING'] = True

    # ---------- 1) 缓存单飞 ----------
    orig_build = cache._build_payload_with_timeout
    cache._cache.clear()
    cache._release('build')
    calls = {'n': 0}

    def slow_build(timeout=15):
        calls['n'] += 1
        time.sleep(0.8)
        return {'stats': {'source': '真实数据', 'total_matches': 1}, 'matches': []}

    cache._build_payload_with_timeout = slow_build
    results = {}

    def worker(name):
        results[name] = cache.get_data()

    t1 = threading.Thread(target=worker, args=('first',))
    t1.start()
    time.sleep(0.15)          # 让第一个请求先抢到租约并进入构建
    t2 = threading.Thread(target=worker, args=('second',))
    t2.start()
    t1.join()
    t2.join()

    check('并发只构建一次', calls['n'] == 1, 'builds=%d' % calls['n'])
    check('两个请求都拿到数据', len(results) == 2 and all(r for r in results.values()))

    # 租约释放后可以再次构建
    cache._cache.clear()
    cache.get_data()
    check('租约释放后可重建', calls['n'] == 2, 'builds=%d' % calls['n'])

    # 没有缓存且别人正在构建时，第二个请求等待后复用结果
    cache._cache.clear()
    cache._release('build')
    calls['n'] = 0
    wait_results = {}

    def slow_build2(timeout=15):
        calls['n'] += 1
        time.sleep(0.4)
        return {'stats': {'source': '真实数据'}, 'matches': [], 'tag': 'built'}

    cache._build_payload_with_timeout = slow_build2
    th = threading.Thread(target=lambda: wait_results.setdefault('a', cache.get_data()))
    th.start()
    time.sleep(0.1)
    got = cache.get_data()      # 应等待并复用
    th.join()
    check('等待者复用别人构建的结果', got.get('tag') == 'built', repr(got)[:80])

    cache._build_payload_with_timeout = orig_build

    # ---------- 2) 异步回测任务 ----------
    client = app.test_client()

    # 未配置令牌 -> 403
    os.environ.pop('BT_RUN_TOKEN', None)
    r = client.post('/api/backtest/run')
    check('无 BT_RUN_TOKEN 时 403', r.status_code == 403, 'code=%d' % r.status_code)

    # 配置令牌但令牌错 -> 403
    os.environ['BT_RUN_TOKEN'] = 'secret-token'
    r = client.post('/api/backtest/run', headers={'X-Admin-Token': 'wrong'})
    check('令牌错误 403', r.status_code == 403, 'code=%d' % r.status_code)

    # 正确令牌 -> 202 + job_id（用假的 run_full，避免联网）
    import data_pipeline
    orig_run_full = data_pipeline.run_full
    ran = {'n': 0}

    def fake_run_full():
        ran['n'] += 1
        time.sleep(0.3)
        return {'success': True, 'pipeline': 'fake'}

    data_pipeline.run_full = fake_run_full
    r = client.post('/api/backtest/run', headers={'X-Admin-Token': 'secret-token'})
    body = r.get_json() or {}
    check('正确令牌 202', r.status_code == 202, 'code=%d' % r.status_code)
    job_id = body.get('job_id')
    check('返回 job_id 与轮询地址', bool(job_id) and '/status' in (body.get('poll') or ''))

    # 立刻查询 -> running 或 done
    r2 = client.get('/api/backtest/run/status?job_id=%s' % job_id,
                    headers={'X-Admin-Token': 'secret-token'})
    check('状态查询 200', r2.status_code == 200, 'code=%d' % r2.status_code)
    check('状态字段齐全', 'status' in (r2.get_json() or {}).get('job', {}))

    # 等任务完成 -> done
    for _ in range(40):
        r3 = client.get('/api/backtest/run/status?job_id=%s' % job_id,
                        headers={'X-Admin-Token': 'secret-token'})
        if (r3.get_json() or {}).get('job', {}).get('status') in ('done', 'error'):
            break
        time.sleep(0.1)
    job = (r3.get_json() or {}).get('job', {})
    check('任务最终 done', job.get('status') == 'done', json.dumps(job, ensure_ascii=False)[:120])
    check('任务记录了 pipeline 结果', (job.get('result') or {}).get('pipeline') == 'fake')

    # 未知 job -> 404
    r4 = client.get('/api/backtest/run/status?job_id=nope',
                    headers={'X-Admin-Token': 'secret-token'})
    check('未知任务 404', r4.status_code == 404, 'code=%d' % r4.status_code)

    data_pipeline.run_full = orig_run_full
    os.environ.pop('BT_RUN_TOKEN', None)

    # ---------- 3) /api/model-calib ----------
    r5 = client.get('/api/model-calib')
    body5 = r5.get_json() or {}
    check('model-calib 200', r5.status_code == 200, 'code=%d' % r5.status_code)
    check('model-calib 有 report/hint 字段', 'report' in body5 and ('hint' in body5 or body5.get('report')))

    failed = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(('  OK  ' if ok else '  FAIL') + ' ' + name + (('  [' + detail + ']') if detail and not ok else ''))
    print('RESULT: %s (%d checks)' % ('ALL OK' if not failed else 'FAILED %d' % len(failed), len(CHECKS)))

    code = 0 if not failed else 1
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
    sys.exit(code)


if __name__ == '__main__':
    main()
