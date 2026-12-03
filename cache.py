"""内存缓存模块：缓存赛事分析结果，避免每次请求都重新拉取外部 API。
解决 PythonAnywhere 免费版访问慢、冷启动卡顿的问题。
竞彩官方数据优先级最高，Bzzoiro 兜底。数据逻辑（分析、渲染、保存）不变，仅做结果缓存。
"""
import logging
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)

# 全局缓存
_cache = {}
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


def now():
    return time.time()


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
    try:
        from api_football_client import match_row, enrich_form_data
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
    try:
        from bizzoiro_client import fetch_h2h_and_form
        fetch_h2h_and_form(matches)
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


def get_data(force=False, ttl=None):
    """读取缓存数据；缓存过期或 force 时重建。

    同一时刻只允许一个构建：用时间租约抢占（`_claim('build')`），拿不到租约时
    有旧缓存就复用旧的、没有就短等一会儿（最多 3 秒），绝不让第二个请求也去
    打外部 API —— 单 worker 上双构建会把两个请求一起拖死。
    """
    ttl = ttl if ttl is not None else _CACHE_TTL
    cached = _cache.get('data')
    if cached and (now() - cached['ts']) < ttl and not force:
        logger.info('[cache] 命中缓存 age=%.1fs', now() - cached['ts'])
        return cached['payload']

    if not _claim('build'):
        if cached:
            logger.info('[cache] 构建进行中，复用旧缓存')
            return cached['payload']
        # 冷启动且别人正在建：等一下，避免同一个访问高峰把外部 API 打爆
        for _ in range(6):
            time.sleep(0.5)
            c = _cache.get('data')
            if c:
                logger.info('[cache] 等待后拿到别人构建的缓存')
                return c['payload']
        logger.warning('[cache] 等待超时，本次请求自行构建')

    logger.info('[cache] 重建数据（冷启动/过期）')
    try:
        payload = _build_payload_with_timeout()
    finally:
        _release('build')

    cached = _cache.get('data')
    # 本次构建降级为模拟数据、但存在较新的真实缓存 → 沿用旧缓存，避免展示假数据
    if (_is_fallback(payload) and cached and not _is_fallback(cached['payload'])
            and (now() - cached['ts']) < 1800):
        logger.warning('[cache] 构建降级，沿用 %.0fs 前的真实缓存', now() - cached['ts'])
        return cached['payload']
    _cache['data'] = {'ts': now(), 'payload': payload}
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
