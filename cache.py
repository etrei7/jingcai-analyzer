"""内存缓存模块：缓存赛事分析结果，避免每次请求都重新拉取外部 API。
解决 PythonAnywhere 免费版访问慢、冷启动卡顿的问题。
竞彩官方数据优先级最高，Bzzoiro 兜底。数据逻辑（分析、渲染、保存）不变，仅做结果缓存。
"""
import json
import logging
import os
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)

# 全局缓存
_cache = {}
# 磁盘快照的内存副本：(mtime, size) -> bytes
_snap_memo = None
# 单飞用「时间租约」而不是 threading.Lock：PA 用 fork 起 worker，模块级锁一旦在
# 父进程/导入期被持有，子进程会继承一个"永远上锁"的互斥量（bizzoiro_client 的
# 富化死锁就是这么来的）。租约是纯数据，fork 后最多多构建一次，不会永久阻塞。
_build_lease_until = 0.0
_BUILD_LEASE = 45.0
# 国际赔率缓存（后台线程拉取，避免阻塞主 payload 构建）
_intl_cache = {}
_intl_pending = False
_intl_lease_until = 0.0
_INTL_LEASE = 120.0
# 默认缓存有效期（秒）；竞彩官方赔率更新较快，适中TTL避免频繁重建
_CACHE_TTL = 180
# 冷启动时请求最多愿意等多久（秒）。PA 免费版只有一个 uWSGI worker：
# 一个请求阻塞 15 秒，后面排队的每个请求都得陪跑 15 秒，浏览器并发四五个请求
# 就会表现为「网站一直在加载」。所以宁可先返回 {"warming": true} 让前端重试，
# 也不能让单 worker 的请求线程在外部 API 上干等。
_COLD_WAIT = 2.5


def _claim(which):
    """抢占一次构建租约；返回 True 表示该由本请求/本线程构建。"""
    global _build_lease_until, _intl_lease_until
    t = time.monotonic()
    if which == 'build':
        if _build_lease_until and t < _build_lease_until:
            return False
        _build_lease_until = t + _BUILD_LEASE
        return True
    if _intl_lease_until and t < _intl_lease_until:
        return False
    _intl_lease_until = t + _INTL_LEASE
    return True


def _release(which):
    global _build_lease_until, _intl_lease_until
    if which == 'build':
        _build_lease_until = 0.0
    else:
        _intl_lease_until = 0.0


def match_event_id(m):
    """国际赔率缓存用的场次键：优先 Bzzoiro 事件ID，其次原始编号。

    2026-11-30 修复：这里原先只读 raw_event_id，而竞彩场次的 raw_event_id 是
    「周一001」这类编号，永远不在缓存里（缓存按数字事件ID存），导致 /api/data
    路径一直没有国际盘。与 app.py 的统一取法保持一致。
    """
    return str(m.get('bz_event_id') or m.get('raw_event_id') or '')


def _refresh_intl_async(matches):
    """后台线程拉取国际博彩公司赔率；完成后注入当前已缓存的 payload。
    不阻塞主构建（主构建超时会降级为模拟数据，代价太大）。"""
    global _intl_pending
    if not _claim('intl'):
        return
    _intl_pending = True

    def work():
        global _intl_pending
        try:
            from bizzoiro_client import fetch_intl_odds_for_matches
            res = fetch_intl_odds_for_matches(matches, max_matches=8)
            if res:
                _intl_cache.update(res)
                if len(_intl_cache) > 400:
                    for _k in list(_intl_cache.keys())[:len(_intl_cache) - 400]:
                        _intl_cache.pop(_k, None)
                cached = _cache.get('data')
                if cached and cached.get('payload'):
                    try:
                        from analysis import recompute_sharp_after_intl
                    except Exception:
                        recompute_sharp_after_intl = None
                    for m in cached['payload'].get('matches', []):
                        eid = match_event_id(m)
                        if eid in res:
                            m['intl_odds'] = res[eid]
                            if res[eid].get('movement'):
                                m['odds_movement'] = res[eid]['movement']
                            # 国际盘是后补的，锐盘价值必须跟着重算，
                            # 否则页面有国际盘、价值面板却说「没有基准」。
                            if recompute_sharp_after_intl:
                                recompute_sharp_after_intl(m, res[eid])
                logger.info('[cache] 国际赔率后台更新 %d 场', len(res))
        except Exception as e:
            logger.warning('[cache] 国际赔率后台失败: %s', e)
        finally:
            _intl_pending = False
            _release('intl')

    threading.Thread(target=work, daemon=True).start()


def _snapshot_path():
    """payload 的磁盘快照路径（instance/payload.json）。

    为什么要有磁盘快照：PA 免费版单 worker 一旦在请求里卡住，harakiri 会直接
    杀掉整个 worker（整站 502/超时）。把最近一次成功的 payload 落盘后，
    请求端只读文件即可，构建失败/进程重启都不会让接口悬在那里。
    """
    try:
        from flask import current_app
        return os.path.join(current_app.instance_path, 'payload.json')
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance', 'payload.json')


def _save_snapshot(payload):
    try:
        import atomic_json
        path = _snapshot_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic_json.dump(path, {'ts': now(), 'payload': payload})
    except Exception as e:
        logger.warning('[cache] 快照写入失败: %s', e)


def load_snapshot(max_age=None):
    """读磁盘快照；max_age 为空表示不限制新鲜度。"""
    try:
        path = _snapshot_path()
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not data.get('payload'):
            return None
        if max_age is not None and (now() - float(data.get('ts') or 0)) > max_age:
            return None
        return data['payload']
    except Exception:
        return None


def snapshot_bytes(max_age=None):
    """直接返回快照文件的原始字节（连同 mtime 做一次内存缓存）。

    请求端只做一次磁盘读/加一层内存引用，不碰任何序列化与业务对象：
    PA 免费版只有一个 worker，任何一次"卡住的 jsonify"都会把整站拖死。
    """
    global _snap_memo
    try:
        path = _snapshot_path()
        st = os.stat(path)
        key = (st.st_mtime, st.st_size)
        memo = _snap_memo
        if memo and memo[0] == key:
            return memo[1]
        with open(path, 'rb') as fh:
            raw = fh.read()
        if max_age is not None:
            try:
                meta = json.loads(raw.decode('utf-8'))
                if (now() - float(meta.get('ts') or 0)) > max_age:
                    return None
            except Exception:
                return None
        _snap_memo = (key, raw)
        return raw
    except Exception:
        return None


def now():
    return time.time()


def _budget(fn, sec, label=''):
    """在独立线程里跑一段可能很慢的外部调用，最多等 sec 秒。

    PA 免费版只有一个 worker：payload 构建里任何一个"逐场打外网"的步骤
    没有上限，就会把整站拖住（实测一次构建 45~80 秒，期间 /health 都超时）。
    这里只保证"不无限等"，超时后线程继续跑完、就地写入的结果仍会被用到。
    """
    t0 = time.time()
    done = {'ok': False}

    def run():
        try:
            fn()
            done['ok'] = True
        except Exception as exc:
            logger.warning('[cache] %s 失败: %s', label or '外部调用', exc)

    th = threading.Thread(target=run, daemon=True, name='budget-%s' % (label or 'task'))
    th.start()
    th.join(sec)
    if th.is_alive():
        logger.warning('[cache] %s 超过 %.1fs，先继续（后台会自己跑完）', label or '外部调用', sec)
    logger.info('[cache] %s 用时 %.1fs ok=%s', label or '外部调用', time.time() - t0, done['ok'])
    return done['ok']


def _build_payload():
    """从主/备数据源构建完整的分析 payload（与 app.get_data 逻辑一致，但集中在此）。
    说明：PythonAnywhere 服务器端直连 sporttery.cn 会 403（白名单限制），
    因此后端缓存仅走 Bzzoiro 数据源；竞彩官方数据由浏览器前端直连并提供。
    """
    matches = []
    source = ''
    data_priority = ''
    data_note = ''
    standings = {}
    predictions = {}

    # Bzzoiro 兜底（后端可直接访问；短超时避免缓存重建卡顿）
    data_priority = 'secondary'
    data_note = '数据源：Bzzoiro 第三方数据'
    try:
        from bizzoiro_client import fetch_events, fetch_standings_for_matches, fetch_predictions
        matches = fetch_events(limit=15)
        if matches and len(matches) >= 3:
            source = 'Bzzoiro API'
            data_priority = 'secondary'
            data_note = '数据源：Bzzoiro 第三方数据'
            try:
                standings = fetch_standings_for_matches(matches)
                predictions = fetch_predictions()
            except Exception:
                pass
    except Exception as e:
        logger.warning('[cache] Bzzoiro 拉取失败: %s', e)
        matches = []

    # API-Football 富化：补充基本面数据（排名/状态/主客场/净胜球），
    # 这些是最缺的高价值信号，用于高信心判断与预测。
    # 逐场打外网且没有上限，必须给预算，否则一次构建能把单 worker 拖住一分钟。
    try:
        from api_football_client import match_row, enrich_form_data

        def _afb():
            injected = 0
            for m in matches:
                hrow, arow = match_row(m)
                hd, ad = enrich_form_data(hrow, arow)
                if not hd and not ad:
                    continue
                # 直接注入到 match，供 analysis 的 _fundamental_pick 使用
                if hd:
                    m['home_rank'] = m.get('home_rank') or hd.get('rank')
                    m['home_form'] = m.get('home_form') or hd.get('form') or ''
                    m['home_xgd'] = m.get('home_xgd') or hd.get('goals_diff')
                    m['home_played'] = m.get('home_played') or hd.get('played')
                    m.setdefault('_afb_home', hd)
                if ad:
                    m['away_rank'] = m.get('away_rank') or ad.get('rank')
                    m['away_form'] = m.get('away_form') or ad.get('form') or ''
                    m['away_xgd'] = m.get('away_xgd') or ad.get('goals_diff')
                    m['away_played'] = m.get('away_played') or ad.get('played')
                    m.setdefault('_afb_away', ad)
                injected += 1
            if injected:
                logger.info('[cache] API-Football 富化 %d 场基本面', injected)

        _budget(_afb, 3.0, 'API-Football 富化')
    except Exception as e:
        logger.warning('[cache] API-Football 富化失败: %s', e)

    # 赔率快照追踪：批量记录「初盘→即时」变动（一次读写），供模型判断与前端展示
    try:
        from odds_tracker import track_many
        _items = [(m.get('raw_event_id') or m.get('match_id'),
                   m.get('win_odds'), m.get('draw_odds'), m.get('lose_odds')) for m in matches]
        _om = track_many(_items)
        for m in matches:
            _mid = str(m.get('raw_event_id') or m.get('match_id') or '')
            if _mid in _om:
                m['odds_move'] = _om[_mid]
    except Exception as e:
        logger.warning('[cache] 赔率追踪失败: %s', e)

    # 国际盘口对比：先从后台缓存注入（避免阻塞），再触发后台刷新
    try:
        for m in matches:
            eid = match_event_id(m)
            if eid in _intl_cache:
                m['intl_odds'] = _intl_cache[eid]
                if _intl_cache[eid].get('movement'):
                    m['odds_movement'] = _intl_cache[eid]['movement']
        _refresh_intl_async(matches)
    except Exception as e:
        logger.warning('[cache] 国际赔率注入失败: %s', e)
    # 真实历史交锋 + 近况（从 Bzzoiro 已完赛事件计算，带缓存）
    # 同样是逐场外网调用，给 6 秒预算：拿不到就先用现有数据出结论。
    try:
        from bizzoiro_client import fetch_h2h_and_form
        _budget(lambda: fetch_h2h_and_form(matches), 6.0, '交锋/近况')
    except Exception as e:
        logger.warning('[cache] 交锋/近况注入失败: %s', e)

    # 模拟数据最终兜底
    if not matches or len(matches) < 3:
        from data_generator import generate_matches as generate_mock_matches
        matches = generate_mock_matches(12)
        source = '模拟数据'
        data_priority = 'fallback'
        data_note = '降级源：模拟数据（所有外部API不可用）'

    from analysis import analyze_matches, generate_parlay_recommendations, generate_total_goals_recommendations
    analyzed = analyze_matches(matches, standings, predictions)
    try:
        from calibration import apply_calibration
        apply_calibration(analyzed)
    except Exception as e:
        logger.warning('[cache] 信心校准失败: %s', e)
    recommendations = generate_parlay_recommendations(analyzed)
    total_goals_recs = generate_total_goals_recommendations(analyzed)
    try:
        from value_engine import generate_value_recommendations
        value_recs = generate_value_recommendations(analyzed)
    except Exception:
        value_recs = []

    try:
        from history import save_predictions, get_stats
        # 仅真实数据源写入历史，模拟数据不污染战绩
        if source in ('竞彩官方', 'Bzzoiro API'):
            save_predictions(analyzed)
        history_stats = get_stats()
    except Exception as e:
        logger.warning('[cache] 保存预测/统计失败: %s', e)
        history_stats = {}

    # 推荐闸门：与 /api/analyze 同一套规则（历史评估 pause/suspect 的玩法不进推荐）。
    # 服务端页面（/api/data）也必须过闸门，否则会出现"浏览器看到被拦、服务器页面照样推荐"。
    policy_info = None
    try:
        from reco_policy import apply_policy
        recommendations, total_goals_recs, value_recs, policy_info = apply_policy(
            recommendations, total_goals_recs, value_recs)
    except Exception as e:
        logger.warning('[cache] 推荐闸门失败（按原样展示）: %s', e)

    try:
        from daily_report import build_report
        daily_report = build_report(analyzed, recommendations, value_recs,
                                    {'source': source}, policy=policy_info)
    except Exception as e:
        logger.warning('[cache] daily_report 失败: %s', e)
        daily_report = None

    try:
        from analysis import hit_board as _hit_board
        hit_board = _hit_board(analyzed)
    except Exception as e:
        logger.warning('[cache] hit_board 失败: %s', e)
        hit_board = None

    try:
        from edge_board import build_board
        edge_board = build_board(analyzed)
    except Exception as e:
        logger.warning('[cache] edge_board 失败: %s', e)
        edge_board = None

    return {
        'matches': analyzed,
        'recommendations': recommendations,
        'total_goals_recs': total_goals_recs,
        'value_recs': value_recs,
        'daily_report': daily_report,
        'edge_board': edge_board,
        'hit_board': hit_board,
        'policy': policy_info,
        'history_stats': history_stats,
        'stats': {
            'total_matches': len(analyzed),
            'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'source': source,
            'data_priority': data_priority,
            'data_note': data_note,
        }
    }


def _is_fallback(payload):
    """判断 payload 是否为降级（模拟/超时）数据。"""
    try:
        return str((payload or {}).get('stats', {}).get('source', '')).startswith('模拟')
    except Exception:
        return False


def _spawn_build():
    """起一个后台线程构建 payload；调用方必须已经持有 build 租约（_claim('build')）。

    构建成功才写入缓存；降级 payload 不覆盖已有的真实缓存。线程结束后释放租约。
    """
    def work():
        app_ctx = None
        try:
            from app import app as _app
            app_ctx = _app.app_context()
            app_ctx.push()
        except Exception as _e:
            logger.warning('[cache] 构建线程获取应用上下文失败: %s', _e)
        try:
            payload = _build_payload()
            old = _cache.get('data')
            if _is_fallback(payload) and old and not _is_fallback(old['payload']):
                logger.warning('[cache] 后台构建降级，保留旧的真实缓存')
            else:
                _cache['data'] = {'ts': now(), 'payload': payload}
                logger.info('[cache] 后台构建完成')
                # 落一份磁盘快照：请求端在内存缓存缺失/进程重启后也能立刻出数
                _save_snapshot(payload)
        except Exception as e:
            logger.warning('[cache] 后台构建失败: %s', e)
        finally:
            if app_ctx is not None:
                try:
                    app_ctx.pop()
                except Exception:
                    pass
            _release('build')

    threading.Thread(target=work, daemon=True, name='cache-build').start()


def warm_async():
    """进程启动时预热一次（由 app.py 的 warmup 线程调用），让首个访客不用等构建。"""
    if _cache.get('data'):
        return False
    if not _claim('build'):
        return False
    _spawn_build()
    logger.info('[cache] 启动预热已触发')
    return True


def get_data(force=False, ttl=None, max_wait=None):
    """读取缓存数据。**任何情况下都不让请求线程长时间阻塞。**

    三种情形：
    1. 缓存新鲜 → 直接返回；
    2. 有旧缓存但过期（或 force）→ 立即返回旧数据，同时后台刷新（stale-while-revalidate）；
    3. 完全没缓存 → 触发后台构建，最多等 `max_wait`（默认 2.5 秒），还不行就返回 None，
       由调用方回一个 {"warming": true} 让前端重试。
    """
    ttl = ttl if ttl is not None else _CACHE_TTL
    max_wait = _COLD_WAIT if max_wait is None else max_wait
    cached = _cache.get('data')

    if cached and not force and (now() - cached['ts']) < ttl:
        logger.info('[cache] 命中缓存 age=%.1fs', now() - cached['ts'])
        return cached['payload']

    if cached and not force:
        # 过期但可用：先给旧数据，后台更新。避免"刷新时用户盯着转圈"。
        if _claim('build'):
            _spawn_build()
        logger.info('[cache] 返回旧缓存并后台刷新 age=%.1fs', now() - cached['ts'])
        return cached['payload']

    started = False
    if _claim('build'):
        _spawn_build()
        started = True

    deadline = time.monotonic() + max(0.0, max_wait)
    while time.monotonic() < deadline:
        time.sleep(0.2)
        c = _cache.get('data')
        if c:
            logger.info('[cache] 冷启动等待 %.1fs 后拿到数据', max_wait - (deadline - time.monotonic()))
            return c['payload']

    c = _cache.get('data')
    if c:
        return c['payload']
    if force and cached:
        return cached['payload']
    logger.warning('[cache] 冷启动未在 %.1fs 内完成（started=%s），本次返回空，前端将重试',
                   max_wait, started)
    return None


def build_snapshot():
    """同步构建一次 payload 并写入推荐历史（供每日定时快照任务调用）。

    背景：推荐历史 predictions_history.json 只在「有人访问 /api/data 构建缓存」
    或「调用 /api/analyze」时写入；一整天没人访问的话，当天推荐就不会留档
    （2026-11-25 全天零请求 → 历史里缺了 11-25）。PA Scheduled Task 每天调用一次
    本函数，保证每天都有一份当日推荐快照，不再依赖访客。
    调用方需已进入 Flask app context（_build_payload → save_predictions 需要）。
    模拟/降级数据不会写入历史，也不会覆盖已有真实缓存。
    """
    payload = _build_payload()
    try:
        if _is_fallback(payload):
            logger.warning('[cache] 定时快照是模拟/降级数据，不覆盖缓存、不写历史')
        else:
            _cache['data'] = {'ts': now(), 'payload': payload}
            try:
                _save_snapshot(payload)
            except Exception as _e:
                logger.warning('[cache] 定时快照落盘失败: %s', _e)
    except Exception as e:
        logger.warning('[cache] 定时快照保存失败: %s', e)
    return payload


def _build_payload_with_timeout(timeout=15):
    """在独立线程构建 payload，超时则返回降级 payload（避免阻塞请求）。"""
    result = {'payload': None, 'done': False}

    def target():
        # 构建线程不在 Flask 请求里，必须自己压入应用上下文：
        # _build_payload 会走到 build_report -> calibration.get_calibration -> BtBet.query，
        # 没有上下文会抛 "Working outside of application context"（表现为 /api/calibration 报错、
        # 同类场次命中率全部为空）。失败不阻断构建，仅告警。
        app_ctx = None
        try:
            from app import app as _app
            app_ctx = _app.app_context()
            app_ctx.push()
        except Exception as _e:
            logger.warning('[cache] 构建线程获取应用上下文失败: %s', _e)
        try:
            result['payload'] = _build_payload()
        except Exception as e:
            logger.warning('[cache] 构建失败: %s', e)
        finally:
            if app_ctx is not None:
                try:
                    app_ctx.pop()
                except Exception:
                    pass
            result['done'] = True

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if result['done'] and result['payload'] is not None:
        return result['payload']
    # 超时降级
    logger.warning('[cache] 构建超时，返回降级数据')
    try:
        from data_generator import generate_matches as generate_mock_matches
        matches = generate_mock_matches(12)
    except Exception:
        matches = []
    from analysis import analyze_matches, generate_parlay_recommendations, generate_total_goals_recommendations
    analyzed = analyze_matches(matches, {}, {})
    return {
        'matches': analyzed,
        'recommendations': generate_parlay_recommendations(analyzed),
        'total_goals_recs': generate_total_goals_recommendations(analyzed),
        'value_recs': [],
        'daily_report': None,
        'history_stats': {},
        'stats': {
            'total_matches': len(analyzed),
            'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'source': '模拟数据 (数据源超时)',
            'data_priority': 'fallback',
            'data_note': '数据源超时降级',
        }
    }


def warmup():
    """预拉取（供定时任务/启动时调用）。"""
    try:
        get_data(force=True)
        logger.info('[cache] 预拉取完成')
    except Exception as e:
        logger.warning('[cache] 预拉取失败: %s', e)
