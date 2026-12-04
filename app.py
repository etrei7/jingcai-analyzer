import logging
import json
import os
import secrets
import threading
import time
import uuid
from datetime import datetime

from flask import Flask, jsonify, render_template, request

from config import Config
from models import db
from data_generator import generate_matches as generate_mock_matches
from analysis import analyze_matches, generate_parlay_recommendations, generate_total_goals_recommendations
from scheduler import init_scheduler
from history import save_predictions, get_stats, add_bet_record, get_history_records
from bizzoiro_client import _parse_event_to_match, _assign_match_ids, LEAGUE_NAME_MAP
import backtest_models  # noqa: F401  确保回测表 bt_* 随 db.create_all() 创建

logging.basicConfig(level=logging.INFO)

app = Flask(__name__)
app.config.from_object(Config)
# 请求体上限：/api/analyze 是唯一写入口且无鉴权，不设上限时一个超大 JSON 就能打满内存
app.config.setdefault('MAX_CONTENT_LENGTH', 4 * 1024 * 1024)


@app.errorhandler(413)
def _too_large(_e):
    return jsonify({'success': False, 'error': '请求体过大（上限 4MB）'}), 413

# 安全：生产环境（非 DEBUG）禁止使用默认 SECRET_KEY，改用随机生成的会话密钥，
# 避免硬编码密钥泄露导致 session 伪造风险。
if not os.environ.get('FLASK_DEBUG', '0') == '1':
    if app.config.get('SECRET_KEY') == 'jingcai-dev-secret-2024':
        app.config['SECRET_KEY'] = secrets.token_hex(32)
        logging.warning('[安全] 使用默认 SECRET_KEY，已自动替换为随机密钥（重启后会话将失效；建议设置环境变量 SECRET_KEY）')

db.init_app(app)

# 异步回测任务表：{job_id: {status, stage, started_at, finished_at, result, error}}
# 只存在进程内（PA 单 worker 足够）；重启后任务丢失是预期的——它本来就是一次性动作。
_RUN_JOBS = {}


def _start_watchdog():
    """实例目录出现 WATCHDOG 文件时，周期性把所有线程栈写进 instance/stacks.txt。

    为什么不用 faulthandler：PA 会把 stderr 的每一行拆成独立的日志行，
    栈信息被拆成"File / 路径 / , line / 12 / in / foo"这种碎片，根本没法读。
    这里自己遍历 sys._current_frames() 并格式化，直接落盘，一次读全。
    """
    try:
        path = os.path.join(app.instance_path, 'WATCHDOG')
        if not os.path.exists(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                sec = int((fh.read() or '').strip() or 20)
        except Exception:
            sec = 20
        sec = max(5, min(sec, 300))
        out = os.path.join(app.instance_path, 'stacks.txt')

        def loop():
            import sys
            import traceback
            import time as _t
            while True:
                _t.sleep(sec)
                try:
                    chunks = ['===== %s =====' % datetime.now().strftime('%H:%M:%S')]
                    for tid, frame in list(sys._current_frames().items()):
                        chunks.append('--- thread %s ---' % tid)
                        chunks.extend(''.join(traceback.format_stack(frame)).rstrip().splitlines())
                    with open(out, 'a', encoding='utf-8') as fh:
                        fh.write('\n'.join(chunks) + '\n')
                except Exception:
                    pass

        threading.Thread(target=loop, daemon=True, name='watchdog').start()
        logging.warning('[watchdog] 已开启：每 %ds 写线程栈到 %s', sec, out)
    except Exception as exc:  # 诊断代码绝不影响启动
        logging.warning('[watchdog] 启动失败: %s', exc)


_start_watchdog()


@app.before_request
def _lazy_maintenance():
    """免费版 PA 没有 Scheduled Tasks：借访问触发补跑结算/资讯（见 maintenance.py）。
    只挂在只读页面入口上，POST 写入路径不受影响，且内部有间隔与并发保护。"""
    request._dsh_t0 = time.monotonic()
    if request.method != 'GET' or request.path not in ('/', '/api/data'):
        return None
    try:
        import maintenance
        maintenance.maybe_run(app)
    except Exception as e:  # 维护失败绝不影响正常请求
        logging.warning('[维护] 触发失败: %s', e)
    return None


@app.after_request
def _log_slow_request(resp):
    """慢请求日志：单 worker 站点上，一个 5 秒以上的请求就是全站卡顿的头号嫌疑。

    把 path 与耗时写进 server.log，事后不用猜是哪个接口把 worker 占住了。
    """
    try:
        t0 = getattr(request, '_dsh_t0', None)
        if t0 is not None:
            cost = time.monotonic() - t0
            if cost >= 5.0:
                logging.warning('[slow] %s %s -> %s 用时 %.1fs', request.method,
                                request.full_path[:120], resp.status_code, cost)
    except Exception:
        pass
    return resp


def _migrate_bt_bets():
    """轻量迁移：为已有数据库的 bt_bets 补充 estimated 列（区分真实/估算赔率），
    避免表结构变更后查询报 "no such column"。并对历史估算赔率玩法（HTFT/CS）回填标记。"""
    try:
        from sqlalchemy import inspect, text
        insp = inspect(db.engine)
        cols = [c['name'] for c in insp.get_columns('bt_bets')]
        need_backfill = False
        if 'estimated' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN estimated BOOLEAN DEFAULT 0"))
                conn.commit()
            need_backfill = True
            logging.info('[迁移] bt_bets 已补充 estimated 列')
        if 'jingcai' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN jingcai BOOLEAN DEFAULT 0"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 jingcai 列（旧记录默认非竞彩，不再计入战绩）')
        if 'predicted_prob' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN predicted_prob FLOAT"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 predicted_prob 列（价值盘校准评估）')
        if 'confidence_level' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN confidence_level VARCHAR(10)"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 confidence_level 列（信心校准）')
        if 'league' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN league VARCHAR(50)"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 league 列（同类场次校准）')
        if 'news_flag' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN news_flag BOOLEAN DEFAULT 0"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 news_flag 列（A/B 对比）')
        if 'lineup_flag' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN lineup_flag BOOLEAN DEFAULT 0"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 lineup_flag 列（A/B 对比）')
        # 比分快照列：让每条已结算记录都能事后复核，否则结算错误与模型错误无法区分
        for _col in ('home_score', 'away_score', 'home_score_ht', 'away_score_ht'):
            if _col not in cols:
                with db.engine.connect() as conn:
                    conn.execute(text("ALTER TABLE bt_bets ADD COLUMN %s INTEGER" % _col))
                    conn.commit()
                logging.info('[迁移] bt_bets 已补充 %s 列（结算比分快照）', _col)
        # 回填历史估算玩法（半全场 HTFT / 比分 CS）为 estimated=1，
        # 修复旧记录被误计入真实赔率 ROI 的问题
        with db.engine.connect() as conn:
            res = conn.execute(text(
                "UPDATE bt_bets SET estimated = 1 WHERE play_type IN ('HTFT','CS') AND (estimated IS NULL OR estimated = 0)"
            ))
            if res.rowcount:
                conn.commit()
                logging.info('[迁移] 回填 %d 条估算赔率记录为 estimated=1', res.rowcount)
        # 模型版本 / 权重：用于「按模型版本对比战绩」与加权复盘。
        # 旧记录留空（NULL）归入「未标注」，不参与版本优劣比较。
        if 'model_version' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN model_version VARCHAR(32)"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 model_version 列（按版本复盘）')
        if 'model_weight' not in cols:
            with db.engine.connect() as conn:
                conn.execute(text("ALTER TABLE bt_bets ADD COLUMN model_weight FLOAT"))
                conn.commit()
            logging.info('[迁移] bt_bets 已补充 model_weight 列（加权复盘）')
    except Exception as e:
        logging.warning('[迁移] bt_bets estimated 列检查/回填失败: %s', e)


# instance 目录必须存在：config.py 用绝对路径指向 instance/jingcai.db，而 .gitignore 排除了
# instance/ 且全仓没有 makedirs，新环境首次 import 会直接建库失败（整站 502）。
try:
    import os as _os
    _os.makedirs(app.instance_path, exist_ok=True)
except Exception as _e:  # 只读文件系统下也不应阻断启动，仅告警
    logging.warning('[启动] instance 目录创建失败: %s', _e)

try:
    with app.app_context():
        db.create_all()
        # 轻量迁移：为已有数据库的 bt_bets 补充 estimated 列（区分真实/估算赔率），
        # 避免表结构变更后查询报 "no such column"。
        _migrate_bt_bets()
except Exception as _e:
    # 建库失败不再让整个进程起不来：/health 会暴露 db 状态，便于定位
    logging.error('[启动] 数据库初始化失败: %s', _e)

init_scheduler(app)


def _record_parlays_safe(recs, source):
    """记录串关方案用于串关级命中率追踪（失败不影响主流程）。"""
    try:
        import parlay_tracker
        parlay_tracker.record_parlays(recs, source=source)
    except Exception as e:
        logging.warning('[API] parlay record failed: %s', e)


def _apply_calibration_safe(matches):
    """按历史命中率保守校准信心等级（样本不足时不干预）。"""
    try:
        from calibration import apply_calibration
        apply_calibration(matches)
    except Exception as e:
        logging.warning('[API] calibration failed: %s', e)


def _apply_post_analyze(matches):
    """分析后处理：信心/同类场次校准 + 资讯信号 + 官方首发（只读展示）。"""
    _apply_calibration_safe(matches)
    try:
        import news_ingest
        news_ingest.apply_to_matches(matches)
    except Exception as e:
        logging.warning('[API] news apply failed: %s', e)
    try:
        import lineup_client
        if lineup_client.attach(matches):
            for m in matches:
                lu = m.get('lineup')
                if lu:
                    m['ai_preview'] = (m.get('ai_preview') or '') + \
                        '（官方首发已确认：主 %s / 客 %s）' % (
                            (lu.get('home') or {}).get('formation') or '?',
                            (lu.get('away') or {}).get('formation') or '?')
    except Exception as e:
        logging.warning('[API] lineup apply failed: %s', e)


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/history')
def history_page():
    return render_template('history.html')


@app.route('/daily')
def daily_page():
    return render_template('daily.html')


@app.route('/settings')
def settings_page():
    return render_template('settings.html')


@app.route('/api/data')
def get_data():
    # 优先读内存缓存（定时任务预拉取），解决冷启动/多次请求性能问题
    try:
        from cache import get_data as get_cached_data
        force = request.args.get('force', '').lower() == '1'
        logging.info('[api/data] 进入 force=%s', force)
        payload = get_cached_data(force=force)
        if payload:
            # 先量好体积再序列化：单 worker 上"序列化巨量 payload"同样是卡死源
            try:
                size = len(json.dumps(payload, ensure_ascii=False, default=str))
            except Exception as e:
                logging.warning('[api/data] payload 预序列化失败: %s', e)
                size = -1
            logging.info('[api/data] payload 就绪 size=%s matches=%s',
                         size, len(payload.get('matches') or []))
            t0 = time.monotonic()
            resp = jsonify(payload)
            logging.info('[api/data] jsonify 完成 用时 %.2fs', time.monotonic() - t0)
            return resp
        # 读不到内存缓存时先用磁盘快照兜底（构建中断/进程重启都不影响出数）
        try:
            from cache import load_snapshot
            snap = load_snapshot()
            if snap:
                logging.info('[api/data] 使用磁盘快照 matches=%d', len(snap.get('matches') or []))
                return jsonify(snap)
        except Exception as e:
            logging.warning('[api/data] 快照读取失败: %s', e)
        # 冷启动还没建完：立刻回一个小响应，前端按 warming 重试。
        # 绝不在请求线程里同步抓上游——PA 免费版只有 1 个 worker，
        # 一个请求卡 15 秒就会让整站排队（表现为"网站一直在加载"）。
        return jsonify({
            'success': True,
            'warming': True,
            'matches': [],
            'recommendations': [],
            'total_goals_recs': [],
            'value_recs': [],
            'parlays': [],
            'stats': {'source': '正在预热', 'data_priority': 'warming'},
            'retry_after_ms': 2500,
            'note': '数据正在后台准备，请稍候（页面会自动重试）',
        })
    except Exception as e:
        logging.warning('[API] 缓存读取失败，降级直连: %s', e)
        # 注意：这里绝不回落到"请求线程里同步抓上游"。曾经这样做，
        # 结果单 worker 被卡满 300 秒、被 harakiri，整站表现为打不开。
        return jsonify({
            'success': False,
            'warming': True,
            'matches': [],
            'service': 'warming',
            'retry_after_ms': 3000,
            'error': '数据还在准备，请稍后重试',
        })
    matches = []
    source = ''

    # 优先：竞彩官方 API（真实场单 + 赔率）
    try:
        from jingcai_scraper import fetch_jingcai_matches
        matches = fetch_jingcai_matches()
        if matches and len(matches) >= 3:
            source = '竞彩官方'
            data_priority = 'primary'
            data_note = '主数据源：中国体育彩票官方赔率'
            logging.info('[API] 竞彩官方 %d 场', len(matches))
    except Exception:
        pass

    # 次选：Bzzoiro API
    if not matches or len(matches) < 3:
        data_priority = 'secondary'
        data_note = '备用源：Bzzoiro 第三方数据（竞彩官方API不可用）'
        try:
            from bizzoiro_client import fetch_events
            matches = fetch_events(limit=15)
            if matches and len(matches) >= 3:
                source = 'Bzzoiro API'
                logging.info('[API] Bzzoiro %d 场', len(matches))
        except Exception:
            matches = []

    # 最后：模拟数据
    if not matches or len(matches) < 3:
        matches = generate_mock_matches(12)
        source = '模拟数据'
        data_priority = 'fallback'
        data_note = '降级源：模拟数据（所有外部API不可用）'

    # 附加数据（standings + predictions 仅 Bzzoiro 模式有效）
    standings = {}
    predictions = {}
    if source == 'Bzzoiro API':
        try:
            from bizzoiro_client import fetch_standings_for_matches, fetch_predictions
            standings = fetch_standings_for_matches(matches)
            predictions = fetch_predictions()
        except Exception:
            pass
        try:
            from bizzoiro_client import fetch_h2h_and_form
            fetch_h2h_and_form(matches)
        except Exception:
            pass

    analyzed = analyze_matches(matches, standings, predictions)
    _apply_post_analyze(analyzed)

    # 联赛排名增强：用 thesportsdb(备选 Bzzoiro) 填充每场 home_rank/away_rank
    try:
        from rankings import enhance_matches
        enhance_matches(analyzed)
    except Exception as e:
        logging.warning('[API] 排名增强失败: %s', e)

    recommendations = generate_parlay_recommendations(analyzed)
    total_goals_recs = generate_total_goals_recommendations(analyzed)
    try:
        from value_engine import generate_value_recommendations
        value_recs = generate_value_recommendations(analyzed)
    except Exception:
        value_recs = []

    # 仅真实数据源（竞彩官方 / Bzzoiro）写入历史，模拟数据不污染战绩
    if source in ('竞彩官方', 'Bzzoiro API'):
        try:
            save_predictions(analyzed)
        except Exception:
            pass
    # 回测/串关只统计竞彩官方开售场次（不记录体彩不开的 Bzzoiro 场次）
    if source == '竞彩官方':
        _record_parlays_safe(recommendations, source)
        try:
            from data_pipeline import record_jingcai_plays
            record_jingcai_plays(analyzed)
        except Exception as e:
            logging.warning('[API] jingcai backtest record failed: %s', e)
        try:
            from value_engine import record_value_picks
            record_value_picks(analyzed)
        except Exception as e:
            logging.warning('[API] value record failed: %s', e)
    history_stats = get_stats()
    # 推荐闸门：历史评估已否定（pause）或不可投注（估算赔率）的玩法不进推荐列表。
    # 顺序先记录回测（保留证据）再过滤展示，避免"过滤后不记录"导致证据丢失。
    policy_info = None
    try:
        from reco_policy import apply_policy
        recommendations, total_goals_recs, value_recs, policy_info = apply_policy(
            recommendations, total_goals_recs, value_recs)
    except Exception as e:
        logging.warning('[API] 推荐闸门失败（按原样展示）: %s', e)
    try:
        from daily_report import build_report
        daily_report = build_report(analyzed, recommendations, value_recs,
                                    {'source': source}, policy=policy_info)
    except Exception as e:
        logging.warning('[API] daily_report failed: %s', e)
        daily_report = None

    return jsonify({
        'policy': policy_info,
        'matches': analyzed,
        'recommendations': recommendations,
        'total_goals_recs': total_goals_recs,
        'value_recs': value_recs,
        'daily_report': daily_report,
        'edge_board': _edge_board_safe(analyzed),
        'hit_board': _hit_board_safe(analyzed),
        'history_stats': history_stats,
        'stats': {
            'total_matches': len(analyzed),
            'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'source': source,
            'data_priority': data_priority,
            'data_note': data_note,
        }
    })
    # /api/data end


@app.route('/api/cache-refresh')
def cache_refresh():
    """前端手动刷新时强制重建缓存（?1 触发）。"""
    try:
        from cache import get_data as get_cached_data
        payload = get_cached_data(force=True)
        # 如果返回模拟数据，标记让前端知道需要重新拉取
        if payload and payload.get('stats', {}).get('source', '').startswith('模拟'):
            return jsonify({'success': True, 'cached': True, 'update_time': payload['stats']['update_time'], 'is_mock': True})
        return jsonify({'success': True, 'cached': True, 'update_time': payload['stats']['update_time']})
    except Exception as e:
        logging.warning('[API] cache-refresh: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/jingcai-token')
def get_jingcai_token():
    from jingcai_scraper import refresh_jingcai_token
    token = refresh_jingcai_token()
    if token:
        return jsonify({'token': token, 'success': True})
    return jsonify({'token': None, 'success': False})


@app.route('/api/jingcai')
def get_jingcai():
    """后端代理竞彩官方场单+赔率：同源返回，规避浏览器 CORS；
    服务器端若能访问 sporttery 则优先，否则返回空（前端降级到缓存源）。"""
    try:
        from jingcai_scraper import fetch_jingcai_matches
        matches = fetch_jingcai_matches()
        return jsonify({'matches': matches or [], 'count': len(matches or []), 'odds_time': ''})
    except Exception as e:
        logging.warning('[API] /api/jingcai 失败: %s', e)
        return jsonify({'matches': [], 'count': 0, 'error': str(e)})


@app.route('/api/realtime')
def get_realtime():
    """实时数据接口：支持 source 切换数据源。返回 matches + analyses(按matchNum索引)。"""
    source = request.args.get('source', 'sporttery')
    matches = []
    source_name = ''

    def _analyzed_payload(matches, source):
        try:
            from bizzoiro_client import fetch_h2h_and_form
            fetch_h2h_and_form(matches)
        except Exception:
            pass
        analyzed = analyze_matches(matches, None, {})
        _apply_post_analyze(analyzed)
        try:
            from rankings import enhance_matches
            enhance_matches(analyzed)
        except Exception:
            pass
        recommendations = generate_parlay_recommendations(analyzed)
        total_goals_recs = generate_total_goals_recommendations(analyzed)
        analyses = {}
        for m in analyzed:
            analyses[m.get('match_id', '')] = {
                'recommendation': {
                    'direction': m.get('predicted_option', ''),
                    'confidence': m.get('confidence_level', ''),
                    'confidenceScore': m.get('home_confidence', m.get('away_confidence', 0)),
                    'detail': m.get('ai_preview', ''),
                },
                'over25_prob': m.get('over25_prob', 0),
                'expected_goals': m.get('expected_goals', 0),
                'market_tendency': m.get('market_tendency', ''),
            }
        try:
            save_predictions(analyzed)
        except Exception:
            pass
        if source in ('sporttery', 'jingcai', ''):
            _record_parlays_safe(recommendations, 'realtime:' + str(source))
        return analyses, recommendations, total_goals_recs

    try:
        if source in ('sporttery', 'jingcai', ''):
            from jingcai_scraper import fetch_jingcai_matches
            matches = fetch_jingcai_matches()
            if matches and len(matches) >= 3:
                source_name = '竞彩官方'
        elif source == 'bzzoiro':
            from bizzoiro_client import fetch_events
            matches = fetch_events(limit=15)
            if matches and len(matches) >= 3:
                source_name = 'Bzzoiro API'
        else:
            from bizzoiro_client import fetch_events
            matches = fetch_events(limit=15)
            if matches and len(matches) >= 3:
                source_name = 'Bzzoiro API'
    except Exception as e:
        logging.warning(f'[realtime] 数据源 {source} 失败: {e}')
        matches = []

    if not matches or len(matches) < 3:
        matches = generate_mock_matches(12)
        source_name = '模拟数据'

    analyses, recommendations, total_goals_recs = _analyzed_payload(matches, source)
    return jsonify({
        'success': True,
        'source': source,
        'source_name': source_name,
        'matches': matches,
        'analyses': analyses,
        'recommendations': recommendations,
        'total_goals_recs': total_goals_recs,
        'history_stats': get_stats(),
        'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    })


@app.route('/api/team-data')
def get_team_data():
    """球队扩展数据接口：根据对阵球队+联赛返回排名等扩展信息。
    排名来源：thesportsdb 优先（6小时缓存），Bzzoiro standings 备选。按 (home,away,league) 缓存。"""
    home = request.args.get('homeTeam', '')
    away = request.args.get('awayTeam', '')
    league = request.args.get('league', '')

    home_rank = away_rank = None
    home_src = away_src = ''
    try:
        from rankings import get_team_rank
        if league:
            home_rank, home_src = get_team_rank(league, home)
            away_rank, away_src = get_team_rank(league, away)
            if home_rank is None and home:
                # 归一化兜底：队名可能是英文或含连字符
                pass
    except Exception as e:
        logging.warning('[team-data] 排名获取失败: %s', e)

    # 排名详情（含节选数据：积分、近况、净胜球等）
    home_detail = away_detail = None
    try:
        from rankings import get_league_rank_map
        rank_map, _src = get_league_rank_map(league)
    except Exception:
        rank_map = {}

    def _team_detail(name):
        if not rank_map:
            return None
        from rankings import _match_rank, _norm
        # 简化：仅当能匹配到排名时返回基础详情
        r = _match_rank(name, rank_map)
        return {'rank': r} if r is not None else None

    home_detail = _team_detail(home) if home else None
    away_detail = _team_detail(away) if away else None

    return jsonify({
        'success': True,
        'data': {
            'homeTeam': home,
            'awayTeam': away,
            'league': league,
            'homeRank': home_rank,
            'awayRank': away_rank,
            'homeRankSource': home_src,
            'awayRankSource': away_src,
            'teamRanks': {'home': home_rank, 'away': away_rank},
            'recentForm': {'home': [], 'away': []},
            'headToHead': [],
            'keyPlayers': {'home': [], 'away': []},
            'note': '排名来源：thesportsdb（免费，仅前5名）/ Bzzoiro 备选',
        }
    })


@app.route('/api/history')
def get_history():
    """历史战绩读取接口：返回统计 + 完整记录列表。"""
    return jsonify({'success': True, 'data': {'stats': get_stats(), 'records': get_history_records()}})


@app.route('/api/save-history', methods=['POST'])
def save_history():
    """保存用户投注记录（Coze 兼容：matchNum/playType/direction/odds/teams/recommendation）。"""
    payload = request.get_json(silent=True) or {}
    records = payload.get('records', [])
    added = 0
    for r in records:
        try:
            if add_bet_record(r):
                added += 1
        except Exception as e:
            logging.warning(f'[save-history] {e}')
    return jsonify({'success': True, 'saved': len(records), 'added': added, 'history_stats': get_stats()})


_MAX_JC_MATCHES = 200
_FIELD_MAX = {'match_id': 40, 'home_team': 40, 'away_team': 40, 'league': 40,
              'ai_preview': 600, 'venue_name': 60, 'venue_city': 40,
              'home_coach': 40, 'away_coach': 40}


def _sanitize_match(m):
    """入口收口：截断超长字符串、剥离控制字符。
    这些字段会被原样入库并进入前端 innerHTML，不在这里限长就等于接受任意负载。"""
    for k, n in _FIELD_MAX.items():
        v = m.get(k)
        if isinstance(v, str):
            v = ''.join(ch for ch in v if ch in ('\n', '\t') or ch >= ' ').strip()
            m[k] = v[:n]
    return m


def _edge_board_safe(matches, limit=8):
    """Edge 差值榜：失败时返回 None，绝不因为展示层聚合而拖垮 /api/analyze。"""
    try:
        from edge_board import build_board
        return build_board(matches, limit=limit)
    except Exception as e:
        logging.warning('[API] edge_board failed: %s', e)
        return None


def _hit_board_safe(matches, min_prob=0.65, limit=5):
    """高命中候选榜（实现见 analysis.hit_board）：失败时返回 None，不影响主响应。"""
    try:
        import analysis
        return analysis.hit_board(matches, min_prob=min_prob, limit=limit)
    except Exception as e:
        logging.warning('[API] hit_board failed: %s', e)
        return None


@app.route('/api/analyze', methods=['POST'])
def analyze_data():
    try:
        return _analyze_data_impl()
    except Exception:
        logging.exception('[analyze] 崩溃')
        return jsonify({'success': False,
                        'error': '分析服务内部错误，请稍后重试（已记录日志）'}), 500


def _analyze_data_impl():
    data = request.get_json(silent=True) or {}

    # 路径1：竞彩官方数据直接分析
    jc_matches = data.get('jingcai_matches', [])
    if jc_matches and not isinstance(jc_matches, list):
        return jsonify({'success': False, 'error': 'jingcai_matches 必须是数组'}), 400
    if isinstance(jc_matches, list):
        if len(jc_matches) > _MAX_JC_MATCHES:
            return jsonify({'success': False,
                            'error': '场次过多（上限 %d）' % _MAX_JC_MATCHES}), 413
        # 逐条类型校验：非 dict 元素直接丢弃，避免后续 setdefault 抛 500
        jc_matches = [_sanitize_match(m) for m in jc_matches if isinstance(m, dict)]
    if jc_matches:
        client_time = data.get('client_time', '')
        odds_time = data.get('odds_time', '')
        fetch_ts = datetime.now().strftime('%H:%M:%S')
        if odds_time:
            fetch_ts = f'{odds_time[:5]}'
        elif client_time:
            try:
                ct = datetime.fromisoformat(client_time.replace('Z', '+00:00'))
                fetch_ts = ct.astimezone().strftime('%H:%M:%S')
            except Exception:
                pass
        matches = jc_matches
        # 补充缺失字段
        for m in matches:
            m.setdefault('handicap', '0')
            m.setdefault('league_id', None)
            m.setdefault('home_team_id', None)
            m.setdefault('away_team_id', None)
            m.setdefault('match_time', m.get('time', '')[:5])
            m.setdefault('raw_event_id', m.get('match_id', ''))
            m.setdefault('injuries', {'home': [], 'away': [], 'home_count': 0, 'away_count': 0})
            m.setdefault('referee', {'name': '待定', 'strictness': '未知', 'avg_yellows': 0, 'avg_reds': 0, 'games': 0})
            m.setdefault('weather', {'code': None, 'desc': '未知', 'temp': None, 'wind': None, 'impact': '无明显影响'})
            m.setdefault('travel_distance_km', None)
            m.setdefault('is_derby', False)
            m.setdefault('venue_name', ''); m.setdefault('venue_city', ''); m.setdefault('venue_capacity', None)
            m.setdefault('home_coach', ''); m.setdefault('away_coach', '')
            m.setdefault('ai_preview', '')
            m.setdefault('home_rank', None); m.setdefault('away_rank', None)
            m.setdefault('home_form', ''); m.setdefault('away_form', '')
            m.setdefault('home_xgd', None); m.setdefault('away_xgd', None)
            m.setdefault('home_confidence', 0); m.setdefault('away_confidence', 0)
            m.setdefault('home_breakdown', {}); m.setdefault('away_breakdown', {})
            m.setdefault('expected_total', 0); m.setdefault('top3_goals', [])
            m.setdefault('handicap_line', 0); m.setdefault('handicap_win_odds', 0); m.setdefault('handicap_draw_odds', 0); m.setdefault('handicap_lose_odds', 0)

        # 提取官方让球数据 hhad（若前端已传），仅附加不修改其他字段
        for m in matches:
            line = m.get('hhad_goal_line')
            w = m.get('hhad_win')
            d = m.get('hhad_draw')
            l = m.get('hhad_lose')
            if w or d or l:
                m['official_hcp_line'] = line
                m['official_hcp_win'] = w
                m['official_hcp_draw'] = d
                m['official_hcp_lose'] = l
            m.pop('hhad_goal_line', None); m.pop('hhad_win', None)
            m.pop('hhad_draw', None); m.pop('hhad_lose', None)

        # Bzzoiro 富化：伤病/裁判/天气/球队状态（不改编号赔率）
        # 外网接口在 PA 上可能长时间不返回（每个字段都是独立请求）。整段富化给一个总预算，
        # 超时就先用未富化的数据出结论——分析本身不依赖富化，富化只影响展示与少量先验，
        # 不能因为它让首页一直转圈。
        _enrich_budget = float(os.environ.get('ENRICH_BUDGET_SEC', '4') or 4)
        _enr_meta = {'budget': _enrich_budget}
        try:
            import copy as _copy
            import time as _time
            from concurrent.futures import ThreadPoolExecutor
            _plain = [_copy.deepcopy(m) for m in matches]
            _t0 = _time.time()

            def _enrich_all(_ms):
                try:
                    import bizzoiro_client as _bz
                    _enr_meta['cache_len'] = len(_bz._enrich_events_cache.get('list') or [])
                    # 赛事列表没缓存时，匹配必然 0 场，再逐场打 h2h 只是白烧预算，
                    # 而单 worker 上这段预算就是全站排队时间——直接跳过。
                    if not _bz._enrich_events_cache.get('list'):
                        _enr_meta['skipped'] = 'no_event_cache'
                        return _ms
                    _ms, _n = _bz.enrich_jingcai_matches(_ms)
                    _enr_meta['matched'] = _n
                except Exception as _e:
                    _enr_meta['err'] = str(_e)[:120]
                if _enr_meta.get('skipped'):
                    return _ms
                try:
                    from bizzoiro_client import fetch_h2h_and_form
                    fetch_h2h_and_form(_ms)
                except Exception:
                    pass
                return _ms

            _ex = ThreadPoolExecutor(max_workers=1)
            try:
                _fut = _ex.submit(_enrich_all, _plain)
                try:
                    matches = _fut.result(timeout=_enrich_budget)
                    _enr_meta['timed_out'] = False
                except Exception:
                    _enr_meta['timed_out'] = True
                    logging.warning('[analyze] 富化超过 %.0fs，先返回已完成的富化结果', _enrich_budget)
                    # _plain 是被就地刷新的：超时也保留已匹配到的伤停/天气/裁判
                    matches = _plain
            finally:
                _enr_meta['sec'] = round(_time.time() - _t0, 1)
                _ex.shutdown(wait=False)
        except Exception:
            pass

        # 赔率快照追踪：批量记录「初盘→即时」变动（一次读写，供模型与前端展示）
        try:
            from odds_tracker import track_many
            _items = [(m.get('raw_event_id') or m.get('match_id'),
                       m.get('win_odds'), m.get('draw_odds'), m.get('lose_odds')) for m in matches]
            _om = track_many(_items)
            for m in matches:
                _mid = str(m.get('raw_event_id') or m.get('match_id') or '')
                if _mid in _om:
                    m['odds_move'] = _om[_mid]
        except Exception:
            pass

        # 国际盘口：用队名匹配到的 Bzzoiro 事件ID，从后台缓存注入（不阻塞请求）
        try:
            from cache import _intl_cache, _intl_lock, _refresh_intl_async
            with _intl_lock:
                for m in matches:
                    eid = str(m.get('bz_event_id', '') or '')
                    if eid and eid in _intl_cache:
                        m['intl_odds'] = _intl_cache[eid]
                        if _intl_cache[eid].get('movement'):
                            m['odds_movement'] = _intl_cache[eid]['movement']
            _refresh_intl_async([x for x in matches if x.get('bz_event_id')])
            # 竞彩 vs 国际：归一化隐含概率差（>0 表示该结果竞彩赔率相对更划算）
            for m in matches:
                io = m.get('intl_odds')
                if not io:
                    continue
                best = io.get('best', {})
                jc = {'home': m.get('win_odds'), 'draw': m.get('draw_odds'), 'away': m.get('lose_odds')}
                if not all(best.get(k) for k in ('home', 'draw', 'away')):
                    continue
                if not all(jc[k] for k in ('home', 'draw', 'away')):
                    continue
                s_jc = sum(1.0 / jc[k] for k in jc)
                s_mkt = sum(1.0 / best[k] for k in ('home', 'draw', 'away'))
                if s_jc <= 0 or s_mkt <= 0:
                    continue
                edges = {k: round(((1.0 / best[k]) / s_mkt - (1.0 / jc[k]) / s_jc) * 100, 1)
                         for k in ('home', 'draw', 'away')}
                # 合理性校验：与竞彩差异过大（>25pp）多为事件错配，不采用国际盘
                if max(abs(edges['home']), abs(edges['draw']), abs(edges['away'])) > 25:
                    continue
                m['intl_value'] = {
                    'edges': edges,
                    'edge_home': edges['home'], 'edge_draw': edges['draw'], 'edge_away': edges['away'],
                    'jc_overround': round((s_jc - 1) * 100, 1),
                    'mkt_overround': round((s_mkt - 1) * 100, 1),
                }
        except Exception:
            pass

        source = '竞彩官方'
        # 结合 Bzzoiro 备用源：把 Bzzoiro 预测（期望进球/概率/信心）按 bz_event_id 映射到竞彩场次
        pred_map = {}
        try:
            from bizzoiro_client import fetch_predictions
            _preds = fetch_predictions()
            for m in matches:
                eid = str(m.get('bz_event_id') or '')
                key = str(m.get('raw_event_id') or m.get('match_id') or '')
                if eid and key and eid in _preds:
                    pred_map[key] = _preds[eid]
        except Exception as e:
            logging.warning('[API] bzzoiro predictions merge failed: %s', e)
        analyzed = analyze_matches(matches, None, pred_map)
        # 注：不在竞彩热路径调用 rankings.enhance_matches（thesportsdb 每联赛 12s 超时，
        # 60 场×20 联赛会打满单 worker）。排名由 Bzzoiro enrich_jingcai_matches 提供。
        _apply_post_analyze(analyzed)
        recommendations = generate_parlay_recommendations(analyzed)
        total_goals_recs = generate_total_goals_recommendations(analyzed)
        try: save_predictions(analyzed)
        except Exception: pass
        _record_parlays_safe(recommendations, '竞彩官方')
        try:
            from data_pipeline import record_jingcai_plays
            record_jingcai_plays(analyzed)
        except Exception as e:
            logging.warning('[API] jingcai backtest record failed: %s', e)
        try:
            from value_engine import generate_value_recommendations, record_value_picks
            value_recs = generate_value_recommendations(analyzed)
            record_value_picks(analyzed)
        except Exception as e:
            logging.warning('[API] value record failed: %s', e)
            value_recs = []
        policy_info = None
        try:
            from reco_policy import apply_policy
            recommendations, total_goals_recs, value_recs, policy_info = apply_policy(
                recommendations, total_goals_recs, value_recs)
        except Exception as e:
            logging.warning('[API] 推荐闸门失败（按原样展示）: %s', e)
        try:
            from daily_report import build_report
            daily_report = build_report(analyzed, recommendations, value_recs,
                                        {'source': source}, policy=policy_info)
        except Exception as e:
            logging.warning('[API] daily_report failed: %s', e)
            daily_report = None
        return jsonify({
            'policy': policy_info,
            'enrich': _enr_meta,
            'matches': analyzed, 'recommendations': recommendations,
            'total_goals_recs': total_goals_recs, 'value_recs': value_recs,
            'daily_report': daily_report,
            'edge_board': _edge_board_safe(analyzed),
            'hit_board': _hit_board_safe(analyzed),
            'history_stats': get_stats(),
            'stats': {'total_matches': len(analyzed),
                       'update_time': fetch_ts, 'source': source,
                       'data_priority': 'primary',
                       'data_note': '主数据源：中国体育彩票官方赔率'}  # jingcai path
        })

    # 路径2：Bzzoiro 原始数据 + 竞彩场单匹配
    raw_events = data.get('events', [])
    raw_predictions = data.get('predictions', [])
    jc_list = data.get('jingcai_list', [])

    if not raw_events:
        return jsonify({'error': '未提供任何赛事数据，请从赛事看板加载后再分析', 'success': False}), 400

    matches = []
    for e in raw_events:
        league_obj = e.get('league', {})
        league_name_en = ''
        if isinstance(league_obj, dict):
            if league_obj.get('is_women'):
                continue
            league_name_en = league_obj.get('name', '')
        if LEAGUE_NAME_MAP.get(league_name_en) is None and league_name_en:
            continue
        m = _parse_event_to_match(e)
        if m['win_odds'] <= 0 and m['draw_odds'] <= 0 and m['lose_odds'] <= 0:
            continue
        matches.append(m)

    if len(matches) < 3:
        matches = generate_mock_matches(12)
        source = '模拟数据 (真实比赛不足3场)'
    else:
        _assign_match_ids(matches)
        if jc_list:
            matches, jc_applied = _filter_by_jingcai(matches, jc_list)
            if jc_applied:
                source = 'Bzzoiro + 竞彩官方场单'
            else:
                source = 'Bzzoiro API (竞彩场单匹配失败)'
        else:
            source = 'Bzzoiro API (未获取竞彩场单)'

    pred_map = {}
    for p in raw_predictions:
        ev = p.get('event')
        eid = ev.get('id') if isinstance(ev, dict) else (int(ev) if isinstance(ev, (int, str)) else None)
        if eid:
            pred_map[str(eid)] = {
                'prob_home_win': p.get('prob_home_win'),
                'prob_draw': p.get('prob_draw'),
                'prob_away_win': p.get('prob_away_win'),
                'expected_home_goals': p.get('expected_home_goals', 0) or 0,
                'expected_away_goals': p.get('expected_away_goals', 0) or 0,
                'expected_goals': (p.get('expected_home_goals', 0) or 0) + (p.get('expected_away_goals', 0) or 0),
                'confidence': p.get('confidence'),
                'predicted_result': p.get('predicted_result'),
                'prob_over_25': p.get('prob_over_25'),
                'prob_btts': p.get('prob_btts_yes'),
            }

    analyzed = analyze_matches(matches, None, pred_map)
    _apply_post_analyze(analyzed)
    recommendations = generate_parlay_recommendations(analyzed)
    total_goals_recs = generate_total_goals_recommendations(analyzed)
    try:
        from value_engine import generate_value_recommendations
        value_recs = generate_value_recommendations(analyzed)
    except Exception:
        value_recs = []

    # 仅对真实数据源（Bzzoiro）写入历史，模拟数据不污染战绩
    # 注意：回测/串关不记录 Bzzoiro 场次（可能体彩未开售），只统计竞彩官方场次
    if 'Bzzoiro' in source:
        try:
            save_predictions(analyzed)
        except Exception:
            pass
    history_stats = get_stats()
    policy_info = None
    try:
        from reco_policy import apply_policy
        recommendations, total_goals_recs, value_recs, policy_info = apply_policy(
            recommendations, total_goals_recs, value_recs)
    except Exception as e:
        logging.warning('[API] 推荐闸门失败（按原样展示）: %s', e)
    try:
        from daily_report import build_report
        daily_report = build_report(analyzed, recommendations, value_recs,
                                    {'source': source}, policy=policy_info)
    except Exception as e:
        logging.warning('[API] daily_report failed: %s', e)
        daily_report = None

    return jsonify({
        'policy': policy_info,
        'matches': analyzed,
        'recommendations': recommendations,
        'total_goals_recs': total_goals_recs,
        'value_recs': value_recs,
        'daily_report': daily_report,
        'edge_board': _edge_board_safe(analyzed),
        'hit_board': _hit_board_safe(analyzed),
        'history_stats': history_stats,
        'stats': {
            'total_matches': len(analyzed),
            'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'source': source
        }
    })


def _filter_by_jingcai(matches, jc_list):
    """将 Bzzoiro 场次**按队名规约精确匹配**到竞彩官单（主客队名都必须匹配），
    过滤非竞彩场次并覆盖 match_id。

    准确性优先：旧实现按「联赛+顺序」硬匹配，容易把无关比赛配上竞彩编号，已弃用。
    现要求 jc_list 提供队名：
      - 新格式（推荐）：[{'id': '周日001', 'home': '曼联', 'away': '曼城', 'league': '英超'}, ...]
      - 旧格式 [id, league] 因缺队名**不再做顺序猜测**，直接跳过（避免错配）。
    无任一条目含队名时，返回 (matches, False)，由上层走「匹配失败」分支。
    """
    if not jc_list:
        return matches, False

    def _norm(s):
        return (s or '').replace(' ', '').replace('-', '').lower()

    def _cn(s):
        try:
            from team_alias import canon
            return canon(s)
        except Exception:
            return s or ''

    entries = []
    for item in jc_list:
        if isinstance(item, dict):
            jid = item.get('id') or item.get('match_id') or ''
            home = item.get('home') or item.get('home_team') or ''
            away = item.get('away') or item.get('away_team') or ''
            lg = item.get('league') or ''
        elif isinstance(item, list) and len(item) >= 2:
            jid, lg = item[0], item[1]
            home = away = ''   # 旧格式无队名 → 不参与匹配
        else:
            continue
        if not jid:
            continue
        entries.append({'id': jid, 'league': lg,
                        'h': _norm(_cn(home)), 'a': _norm(_cn(away))})

    named = [e for e in entries if e['h'] and e['a']]
    if not named:
        return matches, False

    matched = []
    used = set()
    for m in matches:
        h = _norm(_cn(m.get('home_team')))
        a = _norm(_cn(m.get('away_team')))
        if not h or not a:
            continue
        for e in named:
            if e['id'] in used:
                continue
            h_ok = (h == e['h'] or h in e['h'] or e['h'] in h)
            a_ok = (a == e['a'] or a in e['a'] or e['a'] in a)
            if h_ok and a_ok:
                m['match_id'] = e['id']
                used.add(e['id'])
                matched.append(m)
                break

    if matched:
        return matched, True
    return matches, False


@app.route('/robots.txt')
def robots():
    return """
User-agent: *
Disallow: /api/
Allow: /

# 本站内容仅供娱乐参考，非投注平台，不提供实质购彩服务。
""".strip()


@app.route('/health')
def health():
    """健康检查：除存活外，还要暴露数据库可写性与关键表行数，否则"502 但其实进程活着"无法排查。"""
    info = {'status': 'ok', 'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    try:
        from sqlalchemy import text
        with db.engine.connect() as conn:
            conn.execute(text('SELECT 1'))
        info['db'] = 'ok'
    except Exception as e:
        info['status'] = 'degraded'
        info['db'] = 'error: %s' % str(e)[:200]
    try:
        from backtest_models import BtBet
        info['bt_bets'] = BtBet.query.count()
        info['bt_bets_settled'] = BtBet.query.filter(BtBet.settled_at.isnot(None)).count()
    except Exception as e:
        info['status'] = 'degraded'
        info['bt_bets'] = 'error: %s' % str(e)[:120]
    try:
        import os as _os
        info['instance_writable'] = _os.access(app.instance_path, _os.W_OK)
    except Exception:
        info['instance_writable'] = None
    try:
        import maintenance
        info['maintenance'] = maintenance.status()
    except Exception:
        pass
    try:
        import bizzoiro_client
        _bz_info = bizzoiro_client.api_probe()
        info['bzzoiro'] = _bz_info
        info['bizzoiro'] = _bz_info
        info['intl_odds'] = bizzoiro_client.intl_debug()
        info['enrich'] = bizzoiro_client.enrich_state()
    except Exception as e:
        info['bzzoiro'] = {'ok': False, 'error': 'probe crashed: ' + str(e)[:200]}
        info['bizzoiro'] = info['bzzoiro']
    return jsonify(info)


@app.route('/api/odds-movement')
def odds_movement():
    """赔率变动（初赔→即赔，多家公司）：懒加载接口，避免拖慢首屏。
    参数 ids：逗号分隔的 raw_event_id（最多 12 场）。"""
    ids = request.args.get('ids', '')
    if not ids:
        return jsonify({'success': True, 'data': {}})
    id_list = [x.strip() for x in ids.split(',') if x.strip()][:12]
    try:
        from bizzoiro_client import fetch_odds_movement_for_matches
        from concurrent.futures import ThreadPoolExecutor
        data = {}

        def _one(mid):
            try:
                return fetch_odds_movement_for_matches([{'raw_event_id': mid}])
            except Exception:
                return {}

        with ThreadPoolExecutor(max_workers=6) as ex:
            for part in ex.map(_one, id_list):
                if part:
                    data.update(part)
        return jsonify({'success': True, 'data': data or {}})
    except Exception as e:
        logging.warning('[API] odds-movement: %s', e)
        return jsonify({'success': False, 'data': {}, 'error': str(e)})


@app.route('/api/odds-compare')
def odds_compare():
    """单场赔率对比：竞彩 vs 国际盘（去水公平价）。

    给前端「串关面板」用——用户选中一注时，列出这场各家/各类报价，
    以及竞彩相对公平价的偏差（正数=竞彩给高了，有肉；负数=买贵了）。
    数据来自 /api/data 的缓存 payload，不额外打上游，所以是"准实时"（分钟级）。
    """
    mid = (request.args.get('match_id') or '').strip()
    if not mid:
        return jsonify({'success': False, 'error': 'match_id required'}), 400
    matches = []
    try:
        from cache import get_data as _get_cached
        payload = _get_cached(force=False) or {}
        matches = payload.get('matches') or []
    except Exception as e:
        logging.warning('[API] odds-compare 缓存不可用: %s', e)
    m = None
    for x in matches:
        if str(x.get('match_id')) == mid:
            m = x
            break
    if not m:
        return jsonify({'success': False, 'error': '该场次不在当前缓存里（可能已开赛或已过期），刷新数据后再试'}), 404

    def _num(v):
        try:
            f = float(v)
            return f if f > 1.0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    jc = {'home': _num(m.get('win_odds')), 'draw': _num(m.get('draw_odds')), 'away': _num(m.get('lose_odds'))}
    hcp = {'line': m.get('official_hcp_line') or m.get('hhad_goal_line'),
           'home': _num(m.get('official_hcp_win') or m.get('hhad_win')),
           'draw': _num(m.get('official_hcp_draw') or m.get('hhad_draw')),
           'away': _num(m.get('official_hcp_lose') or m.get('hhad_lose'))}
    intl = m.get('intl_odds') or {}
    best = intl.get('best') or {}
    books = []
    for b in (intl.get('bookmakers') or []):
        try:
            books.append({'name': b.get('name') or b.get('code') or '未知',
                          'home': _num((b.get('home') or {}).get('odds')),
                          'draw': _num((b.get('draw') or {}).get('odds')),
                          'away': _num((b.get('away') or {}).get('odds'))})
        except Exception:
            continue
    fair = {'home': 0.0, 'draw': 0.0, 'away': 0.0}
    inv = 0.0
    for k in ('home', 'draw', 'away'):
        v = _num(best.get(k))
        if v > 1.0:
            inv += 1.0 / v
    if inv > 0:
        for k in ('home', 'draw', 'away'):
            v = _num(best.get(k))
            if v > 1.0:
                fair[k] = round(1.0 / ((1.0 / v) / inv), 2)
    edges = {}
    for k in ('home', 'draw', 'away'):
        if jc.get(k) and fair.get(k):
            edges[k] = round((jc[k] / fair[k] - 1.0) * 100, 1)
        else:
            edges[k] = None
    # 抽水对比：竞彩 vs 国际（差得越多，说明"杀"的空间越大）
    jc_inv = 0.0
    for k in ('home', 'draw', 'away'):
        if jc.get(k):
            jc_inv += 1.0 / jc[k]
    overround = {
        'jingcai': round((jc_inv - 1.0) * 100, 1) if jc_inv > 0 else None,
        'intl': round((inv - 1.0) * 100, 1) if inv > 0 else None,
        'diff_pp': round((jc_inv - inv) * 100, 1) if (jc_inv > 0 and inv > 0) else None,
    }
    return jsonify({
        'success': True,
        'match': {'match_id': m.get('match_id'), 'home_team': m.get('home_team'),
                  'away_team': m.get('away_team'), 'league': m.get('league'),
                  'match_time': m.get('match_time'), 'bz_event_id': m.get('bz_event_id')},
        'jingcai': jc, 'hcp': hcp,
        'intl': {'available': bool(books), 'count': len(books), 'bookmakers': books,
                 'best': best, 'implied_sum': (intl.get('meta') or {}).get('implied_sum'),
                 'filter': (intl.get('meta') or {}).get('filter')},
        'fair': fair, 'edges': edges, 'overround': overround,
        'note': ('国际盘来自 Bzzoiro 事件详情（单一口径的共识价）；'
                 '要同时列 7~8 家博彩公司需要再接一个多公司数据源'),
    })


@app.route('/api/db-check')
def db_check():
    """诊断接口：输出回测表行数。默认关闭（避免泄露数据库路径），
    需设置环境变量 DIAG_ENABLED=1 才启用。"""
    if os.environ.get('DIAG_ENABLED', '0') != '1':
        return jsonify({'error': 'not found'}), 404
    info = {}
    try:
        info['has_uri'] = bool(app.config.get('SQLALCHEMY_DATABASE_URI'))
    except Exception:
        pass
    try:
        from backtest import compute_summary
        s = compute_summary()
        info['pending'] = s.get('pending')
        info['total_bets'] = s.get('total_bets')
    except Exception as e:
        info['error'] = str(e)
    return jsonify(info)


@app.route('/api/backtest')
def backtest_stats():
    """回测战绩汇总：命中率 + ROI + 累计盈亏 + 样本量。供战绩面板读取。"""
    try:
        from backtest import compute_summary_cached
        play_type = request.args.get('play_type', 'all')
        period = request.args.get('period', 'all')
        s = compute_summary_cached(period=period, play_type=play_type)
        return jsonify(s)
    except Exception as e:
        logging.warning('[API] backtest: %s', e)
        return jsonify({'total_bets': 0, 'total_pnl': 0, 'roi': 0, 'hit_rate': 0, 'pending': 0})


@app.route('/api/play-review')
def play_review_api():
    """玩法级专业评估：命中率置信区间、盈亏线、显著性、月度稳定性与三档结论。

    与 /api/backtest 的区别：那个是"整体战绩"，这个是"每个玩法到底能不能用"。
    """
    try:
        import play_review
        period = request.args.get('period', 'all')
        data = play_review.review(period=period)
        return jsonify({'success': True, 'data': data})
    except Exception as e:
        logging.warning('[API] play-review: %s', e)
        return jsonify({'success': False, 'error': str(e)[:200], 'data': {'plays': []}})


@app.route('/api/equity')
def equity_api():
    """资金曲线与回撤：按日累计盈亏、当前本金、最大回撤、最长连亏。

    与 /api/backtest 的区别：那个回答"命中率多少"，这个回答"按这个仓位
    打下去，资金曲线长什么样、最难看的时候有多难看"。
    """
    try:
        import equity
        period = request.args.get('period', 'all')
        model_name = request.args.get('model_name') or None
        return jsonify({'success': True, 'data': equity.curve(period=period,
                                                             model_name=model_name)})
    except Exception as e:
        logging.warning('[API] equity: %s', e)
        return jsonify({'success': False, 'error': str(e)[:200],
                        'data': {'points': [], 'summary': {}}})


@app.route('/api/clv')
def clv_api():
    """CLV（收盘价对比）：下注时赔率 vs 临场收盘赔率，正=长期赢价。

    缺收盘价快照时如实返回 available=False + 原因，不估算、不编造。
    """
    try:
        import clv
        period = request.args.get('period', 'all')
        return jsonify({'success': True, 'data': clv.clv_stats(period=period)})
    except Exception as e:
        logging.warning('[API] clv: %s', e)
        return jsonify({'success': False, 'error': str(e)[:200],
                        'data': {'available': False, 'reason': '服务异常'}})


@app.route('/api/backtest/diag')
def backtest_diag():
    """回测数据体检：按玩法/结果计数、按信心等级平均赔率与命中率、最近 10 条 1X2 样本。"""
    try:
        from backtest_models import BtBet
        bets = BtBet.query.filter_by(jingcai=True).all()
        by_play = {}
        for b in bets:
            p = b.play_type or '?'
            d = by_play.setdefault(p, {'total': 0, 'win': 0, 'lose': 0, 'void': 0, 'pending': 0})
            d['total'] += 1
            if b.outcome in ('win', 'lose', 'void'):
                d[b.outcome] += 1
            else:
                d['pending'] += 1
        lv = {}
        for b in bets:
            if b.play_type != '1X2' or b.outcome not in ('win', 'lose'):
                continue
            k = b.confidence_level or '未分级'
            d = lv.setdefault(k, {'n': 0, 'odds': 0.0, 'wins': 0})
            d['n'] += 1
            d['odds'] += (b.odds or 0)
            if b.outcome == 'win':
                d['wins'] += 1
        for k, d in lv.items():
            d['avg_odds'] = round(d['odds'] / d['n'], 2) if d['n'] else 0
            d['hit_rate'] = round(d['wins'] / d['n'] * 100, 1) if d['n'] else 0
            d.pop('odds', None)
        samples = []
        for b in BtBet.query.filter_by(jingcai=True, play_type='1X2') \
                .order_by(BtBet.id.desc()).limit(10).all():
            samples.append({'match_id': b.match_id, 'home': b.home_team, 'away': b.away_team,
                            'pick': b.pick, 'odds': b.odds, 'outcome': b.outcome,
                            'confidence_level': b.confidence_level, 'league': b.league})
        return jsonify({'total': len(bets), 'by_play': by_play,
                        'by_confidence_1x2': lv, 'samples_1x2': samples})
    except Exception as e:
        logging.warning('[API] backtest diag: %s', e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/parlay-stats')
def parlay_stats():
    """串关级命中率/ROI 汇总：单场命中率≠串关命中率，此处独立统计每套方案。"""
    try:
        from parlay_tracker import parlay_summary_cached
        return jsonify(parlay_summary_cached())
    except Exception as e:
        logging.warning('[API] parlay-stats: %s', e)
        return jsonify({'total': 0, 'settled': 0, 'pending': 0, 'wins': 0, 'losses': 0,
                        'hit_rate': 0, 'total_stake': 0, 'total_pnl': 0, 'roi': 0, 'records': []})


@app.route('/api/value-stats')
def value_stats():
    """价值盘战绩：ROI/命中率 + Brier/log-loss（概率校准质量），供价值盘面板读取。"""
    try:
        from value_engine import value_summary
        return jsonify(value_summary())
    except Exception as e:
        logging.warning('[API] value-stats: %s', e)
        return jsonify({'total_bets': 0, 'wins': 0, 'losses': 0, 'pending': 0,
                        'hit_rate': 0, 'roi': 0, 'total_pnl': 0, 'brier': None,
                        'log_loss': None, 'scored': 0, 'records': []})


@app.route('/api/calibration')
def calibration_stats():
    """信心分级校准表：各信心等级的历史命中率 vs 盈亏平衡命中率（供前端展示）。"""
    try:
        from calibration import get_calibration
        return jsonify(get_calibration())
    except Exception as e:
        logging.warning('[API] calibration: %s', e)
        return jsonify({'buckets': {}, 'total': 0, 'min_n': 50, 'error': str(e)[:200]})


@app.route('/api/model-calib')
def model_calib():
    """模型概率分档（样本外）：回答"模型说 60% 的时候，实际真是 60% 吗"。

    数据来自维护任务写下的 instance/model_calib.json（用线上参数跑一次样本外评估），
    没有就退回 model_eval.json 里的 calibration（那次会重新拟合+扫参）。
    不做即时计算：构建数据集要联网拉上千场比分，页面等不起。
    """
    import json as _json
    inst = app.instance_path
    for name, key in (('model_calib.json', None), ('model_eval.json', 'calibration')):
        path = os.path.join(inst, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                data = _json.load(fh)
        except Exception as e:
            logging.warning('[API] model-calib 读取 %s 失败: %s', name, e)
            continue
        rep = data.get(key) if key else data
        if isinstance(rep, dict) and rep.get('ok'):
            return jsonify({'success': True, 'source': name, 'report': rep})
    return jsonify({'success': True, 'source': None, 'report': None,
                    'hint': '还没有分档报告：在服务器写 instance/MODEL_CALIB 后访问一次首页即可生成'})


@app.route('/api/ab-test')
def ab_test():
    """A/B 对比：有资讯/有首发 vs 无（竞彩 1X2 真实推荐）的命中率与 ROI。"""
    try:
        from backtest import ab_summary
        return jsonify(ab_summary())
    except Exception as e:
        logging.warning('[API] ab-test: %s', e)
        return jsonify({'total': 0})


@app.route('/api/news')
def news_summary():
    """资讯抓取概要（RSS 信号数量/覆盖球队/来源）。"""
    try:
        from news_ingest import summary
        return jsonify(summary())
    except Exception as e:
        logging.warning('[API] news: %s', e)
        return jsonify({'updated': '', 'items': 0, 'teams': 0, 'sources': []})


@app.route('/api/lineup')
def lineup_summary():
    """官方首发缓存概要（临近开赛窗口内拉取）。"""
    try:
        from lineup_client import summary
        return jsonify(summary())
    except Exception as e:
        logging.warning('[API] lineup: %s', e)
        return jsonify({'cached': 0})


@app.route('/api/news/refresh', methods=['POST'])
def news_refresh():
    """手动刷新资讯（RSS 抓取+分类+匹配）。"""
    try:
        from news_ingest import refresh
        n = refresh()
        return jsonify({'success': True, 'items': n})
    except Exception as e:
        logging.warning('[API] news/refresh: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/backtest/run', methods=['POST'])
def backtest_run():
    """手动触发一次流水线：拉取快照 + 结算已完赛（含历史预测与串关）。

    写操作必须带管理令牌：这个接口会发上百个外部请求并改写库里的结算结果，
    暴露在公网无鉴权等于把「谁都能重置我的战绩」写进产品里。
    令牌用环境变量 BT_RUN_TOKEN 配置；未配置时拒绝执行（fail-closed），
    避免"忘了配环境变量 = 默认开放"。

    2026-12-03：改为异步。整轮要跑几十秒到几分钟，而 PA 只有单 worker，
    同步执行期间任何页面请求都排在后面等（用户看到的就是"一直在加载"）。
    现在立刻返回 job_id，前端用 /api/backtest/run/status 轮询。
    """
    _err = _bt_run_auth()
    if _err is not None:
        return _err
    running = _running_job()
    if running:
        return jsonify({'success': False,
                        'error': '已有一轮回测在跑，请稍后再试',
                        'job_id': running['job_id'],
                        'poll': '/api/backtest/run/status?job_id=' + running['job_id']}), 409
    job_id = uuid.uuid4().hex[:12]
    _RUN_JOBS[job_id] = {'job_id': job_id, 'status': 'running',
                         'stage': 'pipeline', 'started_at': _now_str(),
                         'finished_at': None, 'result': None, 'error': None}
    _prune_jobs()
    threading.Thread(target=_run_job_worker, args=(job_id,), daemon=True).start()
    return jsonify({'success': True, 'job_id': job_id, 'status': 'running',
                    'poll': '/api/backtest/run/status?job_id=' + job_id}), 202


@app.route('/api/backtest/run/status')
def backtest_run_status():
    """查询异步回测进度。仅返回状态与结果，不触发任何写操作。"""
    _err = _bt_run_auth()
    if _err is not None:
        return _err
    job = _RUN_JOBS.get((request.args.get('job_id') or '').strip())
    if not job:
        return jsonify({'success': False, 'error': '没有这个任务（可能已被清理）'}), 404
    return jsonify({'success': True, 'job': dict(job)})


def _bt_run_auth():
    """写接口鉴权，返回 None 表示通过。"""
    token = os.environ.get('BT_RUN_TOKEN', '').strip()
    if not token:
        return jsonify({'success': False,
                        'error': '写接口未启用：请先在服务器设置 BT_RUN_TOKEN'}), 403
    given = (request.headers.get('X-Admin-Token') or
             request.args.get('token') or '').strip()
    if given != token:
        logging.warning('[API] backtest/run 拒绝：令牌不匹配')
        return jsonify({'success': False, 'error': '令牌无效'}), 403
    return None


def _running_job():
    for job in _RUN_JOBS.values():
        if job.get('status') == 'running':
            return job
    return None


def _prune_jobs(max_age=3600, keep=20):
    """清掉旧任务，避免内存里堆一辈子。"""
    if len(_RUN_JOBS) <= keep:
        return
    for jid, job in list(_RUN_JOBS.items()):
        if job.get('status') == 'running':
            continue
        try:
            from datetime import datetime as _dt
            ts = _dt.strptime(job.get('finished_at') or '', '%Y-%m-%d %H:%M:%S')
            if (datetime.now() - ts).total_seconds() > max_age:
                _RUN_JOBS.pop(jid, None)
        except Exception:
            _RUN_JOBS.pop(jid, None)


def _now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _run_job_worker(job_id):
    """后台跑整轮流水线；异常只落到 job 里，不抛到线程外。"""
    job = _RUN_JOBS.get(job_id)
    if job is None:
        return
    try:
        from data_pipeline import run_full
        job['stage'] = 'pipeline'
        res = run_full()
        try:
            from backtest import clear_summary_cache
            clear_summary_cache()
        except Exception:
            pass
        job['stage'] = 'settle-history'
        try:
            from scheduler import daily_settlement
            daily_settlement()
        except Exception as e:
            logging.warning('[API] history settle: %s', e)
        job['stage'] = 'equity'
        try:
            import equity
            with app.app_context():
                equity.curve()  # 触发一次计算，让 /api/equity 直接命中
        except Exception as e:
            logging.warning('[API] equity warm: %s', e)
        job.update({'status': 'done', 'result': res, 'finished_at': _now_str()})
        logging.info('[API] backtest job %s 完成', job_id)
    except Exception as e:
        logging.warning('[API] backtest job %s 失败: %s', job_id, e)
        job.update({'status': 'error', 'error': str(e)[:300],
                    'finished_at': _now_str()})


def _warm_enrich_events():
    """启动时从磁盘恢复富化赛事列表并后台刷新。

    PA 免费版 worker 会被回收，进程内缓存一冷，"富化 0 场"就周期性出现；
    在启动线程里先恢复，第一批请求就能带上伤停/天气/裁判。
    """
    try:
        import bizzoiro_client as _bz
        with app.app_context():
            _bz._load_enrich_events_disk()
            _bz._refresh_enrich_events_async(40)
        logging.info('[warmup] 富化赛事列表已恢复')
    except Exception as e:
        logging.warning('[warmup] 富化列表恢复失败: %s', e)


def _warm_payload():
    """启动时后台预构建一次 /api/data 的 payload。

    PA 免费版只有 1 个 uWSGI worker，冷启动时让请求线程去等构建，
    会把整站排成一队。这里先在建线程里把缓存填好，首个访客直接命中。
    """
    if str(os.environ.get('SKIP_WARMUP', '0')).lower() in ('1', 'true', 'yes'):
        return
    try:
        import cache as _cache
        with app.app_context():
            _cache.warm_async()
    except Exception as e:
        logging.warning('[warmup] payload 预热失败: %s', e)


try:
    import threading as _threading
    _threading.Thread(target=_warm_enrich_events, daemon=True, name='warm-enrich').start()
    _threading.Thread(target=_warm_payload, daemon=True, name='warm-payload').start()
except Exception:
    pass


if __name__ == '__main__':
    # 生产环境务必通过环境变量设置 SECRET_KEY 与关闭 debug
    if app.config.get('SECRET_KEY') == 'jingcai-dev-secret-2024':
        logging.warning('[安全] 正在使用默认 SECRET_KEY，生产环境请设置环境变量 SECRET_KEY')
    debug_mode = os.environ.get('FLASK_DEBUG', '0') == '1'
    app.run(debug=debug_mode, host='0.0.0.0', port=int(os.environ.get('PORT', 8000)))
