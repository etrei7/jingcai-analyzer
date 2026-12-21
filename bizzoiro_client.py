import os, json, logging, requests, math, time, threading
from datetime import datetime, timedelta, timezone
from collections import OrderedDict
from team_names import TEAM_NAME_CN

logger = logging.getLogger(__name__)

BASE_URL = os.environ.get('BZZOIRO_BASE_URL', 'https://sports.bzzoiro.com/api/v2')
API_KEY = os.environ.get('BZZOIRO_API_KEY', '')

LEAGUE_NAME_MAP = {
    # 竞彩常开联赛（含中文名）
    'Premier League': '英超', 'La Liga': '西甲', 'Bundesliga': '德甲', 'Serie A': '意甲',
    'Ligue 1': '法甲', 'Chinese Super League': '中超', 'J1 League': '日职',
    'K League 1': '韩K联', 'A-League': '澳超',
    'Eredivisie': '荷甲', 'Primeira Liga': '葡超', 'Liga Portugal Betclic': '葡超',
    'Brasileirão Série A': '巴甲', 'Brasileirão Serie A': '巴甲', 'Brasileirão': '巴甲',
    'Major League Soccer': 'MLS', 'MLS': 'MLS',
    'Liga Profesional de Fútbol': '阿甲',
    'Allsvenskan': '瑞典超', 'Danish Superliga': '丹超', 'Eliteserien': '挪超',
    'Liga MX Apertura': '墨西超', 'Liga MX': '墨西超',
    'Scottish Premiership': '苏超', 'Pro League': '比甲',
    'Super Lig': '土超',
    'Championship': '英冠', 'Serie B': '意乙', 'La Liga 2': '西乙',
    '2. Bundesliga': '德乙', 'Ligue 2': '法乙', 'J2 League': '日乙', 'K League 2': '韩K2',
    'Carabao Cup': '英联杯', 'FA Cup': '足总杯', 'Copa del Rey': '国王杯',
    'Coppa Italia': '意杯', 'DFB Pokal': '德国杯', 'Copa do Brasil': '巴西杯',
    'Champions League': '欧冠', 'Europa League': '欧联', 'Conference League': '欧协联',
    'Europa Conference League': '欧协联',
    # 竞彩常开杯赛
    'AFC Champions League': '亚冠', 'AFC Champions League Elite': '亚冠',
    'Copa Libertadores': '解放者杯', 'UEFA Super Cup': '欧超杯',
    # 以下联赛竞彩不开，全部排除
    'Club Friendlies': None,
    'NWSL': None,
    'NPL Queensland': None,
    'USL Championship': None,
    'Parva Liga': None,
    'Superliga': None,
    'Copa Colombia': None,
    'Puchar Polski': None,
    'Liga 3': None,
    'Categoría Primera A': None,
    'Ekstraklasa': None,
    'Veikkausliiga': None,
    'Austrian Bundesliga': None,
    'Swiss Super League': None,
    'Super League': None,
    'Greek Super League': None,
    'Czech Liga': None,
    'Croatian HNL': None,
    'Ukrainian Premier League': None,
    'Saudi Pro League': None,
    'Qatar Stars League': None,
    'UAE Pro League': None,
}

WEATHER_MAP = {
    0: '晴', 1: '晴', 2: '多云', 3: '阴', 45: '雾', 48: '霜雾',
    51: '小雨', 53: '中雨', 55: '大雨', 61: '阵雨', 63: '中阵雨', 65: '大阵雨',
    71: '小雪', 73: '中雪', 75: '大雪', 80: '雷阵雨', 95: '雷暴', 96: '冰雹雷暴',
}

INJURY_TYPE_CN = {
    'Hamstring Injury': '腘绳肌损伤', 'Foot Injury': '脚伤', 'Muscle Injury': '肌肉伤',
    'Knee Injury': '膝伤', 'Ankle Injury': '踝伤', 'Groin Injury': '腹股沟伤',
    'Calf Injury': '小腿伤', 'Thigh Injury': '大腿伤', 'Shoulder Injury': '肩伤',
    'Back Injury': '背伤', 'Hip Injury': '髋伤', 'Concussion': '脑震荡',
    'Illness': '疾病', 'Suspended': '停赛', 'Unknown': '原因不明',
    'ACL Injury': '十字韧带', 'MCL Injury': '内侧副韧带',
    'Broken Leg': '腿骨折', 'Fractured Rib': '肋骨骨折',
    'Metatarsal Fracture': '跖骨骨折', 'Achilles Tendon': '跟腱伤',
    'Cruciate Ligament': '十字韧带', 'Virus': '病毒感染',
    'Quarantine': '隔离', 'Personal Reasons': '个人原因',
    'Yellow card suspension': '累计黄牌停赛', 'Red card suspension': '红牌停赛',
    'Called up to national team': '国家队征召',
}


def _headers():
    return {'Authorization': f'Token {API_KEY}'} if API_KEY else {}


_PROBE = {'ts': 0.0, 'ok': None, 'code': None, 'error': None, 'key': bool(API_KEY)}


def probe_cached():
    """只回读上一次 api_probe 的结果，绝不发网络。/health 默认走这里。"""
    import time as _t
    p = dict(_PROBE)
    p['cached'] = True
    ts = p.get('ts') or 0.0
    p['age_sec'] = round(_t.time() - ts, 1) if ts else None
    return p


def api_probe(max_age=600):
    """数据源健康探测：最多每 10 分钟打一次 /events/（limit=1），供 /health 使用。

    为什么需要：Bzzoiro 的 key 失效或欠费时，接口只返回 401，
    站点表现是"富化 0 场、信心全低、结算 0 场"，从页面完全看不出是数据源挂了。
    """
    import time as _t
    now = _t.time()
    _PROBE['base_url'] = BASE_URL
    _PROBE['key_len'] = len(API_KEY or '')
    if _PROBE['ts'] and now - _PROBE['ts'] < max_age:
        return dict(_PROBE)
    _PROBE['key'] = bool(API_KEY)
    if not API_KEY:
        _PROBE.update({'ts': now, 'ok': False, 'code': None, 'error': 'BZZOIRO_API_KEY 未配置'})
        return dict(_PROBE)
    try:
        resp = requests.get(f'{BASE_URL}/events/', headers=_headers(),
                            params={'status': 'finished', 'limit': 1}, timeout=6)
        ok = resp.status_code < 300
        _PROBE.update({'ts': now, 'ok': ok, 'code': resp.status_code,
                       'error': None if ok else resp.text[:160]})
        # 样本字段：结算需要判断"这场到底踢完没有"，而按 ID 单查会返回未开赛事件
        # （比分字段是 0-0 默认值），所以这里把字段名和状态值摊出来，便于线上核对。
        try:
            js = resp.json()
            items = js.get('results') if isinstance(js, dict) else js
            ev = (items or [None])[0]
            if isinstance(ev, dict):
                _PROBE['sample'] = {
                    'keys': sorted(ev.keys())[:24],
                    'status': ev.get('status'),
                    'home_score': ev.get('home_score'),
                    'away_score': ev.get('away_score'),
                    'commence': ev.get('commence_utc') or ev.get('commence_cst') or ev.get('kickoff'),
                }
        except Exception:
            pass
    except Exception as e:
        _PROBE.update({'ts': now, 'ok': False, 'code': None, 'error': str(e)[:160]})
    return dict(_PROBE)


def _map_league(name_en):
    return LEAGUE_NAME_MAP.get(name_en, name_en)


def _parse_injuries(event):
    """解析伤停/缺席球员"""
    unavailable = event.get('unavailable_players') or {}
    home_list = unavailable.get('home', [])
    away_list = unavailable.get('away', [])

    def translate(p):
        p['reason_cn'] = INJURY_TYPE_CN.get(p.get('reason', ''), p.get('reason', '未知'))
        p['status_cn'] = '伤停' if p.get('status') == 'injured' else '停赛' if p.get('status') == 'suspended' else p.get('status', '缺席')
        return p

    return {
        'home': [translate(p) for p in home_list],
        'away': [translate(p) for p in away_list],
        'home_count': len(home_list),
        'away_count': len(away_list)
    }


def _parse_referee(event):
    """解析裁判数据"""
    ref = event.get('referee') or {}
    if not ref:
        return {'name': '待定', 'strictness': '未知', 'avg_yellows': 0, 'avg_reds': 0, 'games': 0}
    games = ref.get('career_games', 0) or 1
    yellows = ref.get('career_yellow_cards', 0) or 0
    reds = ref.get('career_red_cards', 0) or 0
    avg_y = round(yellows / games, 1)
    avg_r = round(reds / games, 2)
    if avg_y >= 5.0:
        strictness = '严格 (出牌多)'
    elif avg_y >= 3.5:
        strictness = '适中'
    else:
        strictness = '宽松 (少出牌)'
    return {
        'name': ref.get('name', '待定'),
        'country': ref.get('country', ''),
        'avg_yellows': avg_y,
        'avg_reds': avg_r,
        'games': games,
        'strictness': strictness
    }


def _parse_weather(event):
    """解析天气数据"""
    code = event.get('weather_code')
    temp = event.get('temperature_c')
    wind = event.get('wind_speed')
    weather_cn = WEATHER_MAP.get(code, '未知') if code is not None else '未知'

    return {
        'code': code,
        'desc': weather_cn,
        'temp': temp,
        'wind': wind,
        'impact': _weather_impact(code, wind, temp)
    }


def _weather_impact(code, wind, temp):
    parts = []
    if code is not None:
        if code in (51, 53, 55, 61, 63, 65):
            parts.append('雨天影响地面传球')
        elif code in (80, 95, 96):
            parts.append('雷雨可能中断比赛')
        elif code in (71, 73, 75):
            parts.append('雪战影响速度')
        elif code in (45, 48):
            parts.append('能见度低')
    if wind and wind > 15:
        parts.append('大风影响长传')
    if temp is not None:
        if temp > 30:
            parts.append('高温消耗体力')
        elif temp < 5:
            parts.append('低温需适应')
    return '; '.join(parts) if parts else '无明显影响'


CST = timezone(timedelta(hours=8))
DAY_NAMES = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']


def _cst_dt(event_date_str):
    """Bzzoiro 的 event_date（UTC ISO）→ 北京时间 datetime；解析失败返回 None。"""
    try:
        dt = datetime.fromisoformat(str(event_date_str).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    except Exception:
        return None


def _sales_day(cst_dt):
    """竞彩销售日：凌晨 12 点前开赛的场次算前一天。"""
    if cst_dt is None:
        return ''
    day = cst_dt.date() if cst_dt.hour >= 12 else (cst_dt - timedelta(days=1)).date()
    return day.strftime('%Y-%m-%d')


def _already_started(m, grace_hours=2):
    """commence 早于 now-grace 则视为已开赛（上游 notstarted 状态会滞后）。"""
    cst_dt = _cst_dt(m.get('commence') or '')
    if cst_dt is None:
        return False
    return datetime.now(timezone.utc) - cst_dt > timedelta(hours=grace_hours)


def _format_time_cst(event_date_str):
    cst_dt = _cst_dt(event_date_str)
    return cst_dt.strftime('%H:%M') if cst_dt is not None else event_date_str


def _assign_match_ids(matches):
    """按竞彩销售日分组编号（周四001 起），组内按开赛时间排序，保证编号稳定可读。"""
    grouped = OrderedDict()
    for m in matches:
        try:
            day_key = datetime.strptime(m.get('date') or '', '%Y-%m-%d').weekday()
        except Exception:
            day_key = -1
        grouped.setdefault(day_key, []).append(m)

    for day_key, group in grouped.items():
        group.sort(key=lambda x: (x.get('commence') or '', x.get('match_time') or ''))
        for i, m in enumerate(group):
            weekday_name = DAY_NAMES[(day_key + 1) % 7] if 0 <= day_key <= 6 else '周?'
            m['match_id'] = f'{weekday_name}{i+1:03d}'


def _parse_event_to_match(event):
    league = event.get('league', {})
    league_name = league.get('name', '') if isinstance(league, dict) else str(league)
    league_id = league.get('id') if isinstance(league, dict) else None

    # Coach info
    home_coach = event.get('home_coach') or {}
    away_coach = event.get('away_coach') or {}

    # Venue
    venue = event.get('venue') or {}

    home_en = event.get('home_team', '')
    away_en = event.get('away_team', '')
    home_cn = TEAM_NAME_CN.get(home_en, home_en)
    away_cn = TEAM_NAME_CN.get(away_en, away_en)
    
    event_date = event.get('event_date', '')
    cst_dt = _cst_dt(event_date)

    return {
        'match_id': '',                             # filled by _assign_match_ids after grouping
        'raw_event_id': str(event.get('id', '')),   # original Bzzoiro ID for prediction lookup
        '_raw_date': event_date,
        'event_date_raw': event_date,
        'date': _sales_day(cst_dt),                 # 竞彩销售日（凌晨场次归前一天）
        'commence': cst_dt.isoformat() if cst_dt is not None else '',
        'league': _map_league(league_name),
        'league_id': league_id,
        'match_time': _format_time_cst(event_date),
        'home_team': home_cn,
        'away_team': away_cn,
        'home_team_en': home_en,
        'away_team_en': away_en,
        'home_team_id': event.get('home_team_obj', {}).get('id') if isinstance(event.get('home_team_obj'), dict) else None,
        'away_team_id': event.get('away_team_obj', {}).get('id') if isinstance(event.get('away_team_obj'), dict) else None,
        'win_odds': float(event.get('odds_home', 0) or 0),
        'draw_odds': float(event.get('odds_draw', 0) or 0),
        'lose_odds': float(event.get('odds_away', 0) or 0),
        'handicap': '0',
        # 新增字段
        'injuries': _parse_injuries(event),
        'referee': _parse_referee(event),
        'weather': _parse_weather(event),
        'travel_distance_km': event.get('travel_distance_km'),
        'is_derby': event.get('is_local_derby', False),
        'venue_name': venue.get('name', ''),
        'venue_city': venue.get('city', ''),
        'venue_capacity': venue.get('capacity'),
        'home_coach': home_coach.get('name', ''),
        'away_coach': away_coach.get('name', ''),
        'home_coach_style': ','.join(home_coach.get('top_styles', [])) if home_coach.get('top_styles') else '',
        'away_coach_style': ','.join(away_coach.get('top_styles', [])) if away_coach.get('top_styles') else '',
        'funfacts': event.get('funfacts', []),
        'ai_preview': (event.get('ai_preview') or {}).get('text', '')[:500] if event.get('ai_preview') else '',
    }


_enrich_events_cache = {'ts': 0.0, 'list': []}
# 注意：这里不能用 threading.Lock —— PA 以 fork 方式起 worker，
# 锁若在构建进程里被持有，会被子进程继承成"永久上锁"，富化线程随即死等。
_ENRICH_TTL = 600  # 富化用赛事列表缓存 10 分钟（前端每 30s 轮询，避免重复拉取）


_enrich_refreshing = False
_enrich_disk_loaded = False
_ENRICH_DISK_TTL = 3 * 3600  # 磁盘缓存最多用 3 小时（跨 worker 冷启动用）


def _enrich_events_path():
    """富化赛事列表的落盘路径（instance/bz_events.json）。

    PA 免费版会频繁回收 worker，进程内缓存一冷，"富化 0 场"就会周期性出现。
    把列表落盘后，冷启动可以直接读到上一次的结果，再后台刷新。
    """
    try:
        from flask import current_app
        return os.path.join(current_app.instance_path, 'bz_events.json')
    except Exception:
        root = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(root, 'instance', 'bz_events.json')


def _load_enrich_events_disk():
    """从磁盘恢复富化赛事列表（只做一次），过期则不用。

    这里刻意**不用 threading.Lock**：PA 用 fork 起 worker，若构建进程在导入期
    正好有线程持锁，子进程会继承"已上锁"的互斥量，之后所有加锁操作永久阻塞
    （线上表现就是 /api/analyze 卡满 20s 预算、富化恒为 0 场）。
    只用布尔占位，竞争最坏是重复读一次文件。
    """
    global _enrich_disk_loaded
    if _enrich_disk_loaded:
        return
    try:
        path = _enrich_events_path()
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            lst = data.get('list') or []
            ts = float(data.get('ts') or 0)
            if lst and (time.time() - ts) < _ENRICH_DISK_TTL:
                if not _enrich_events_cache['list']:
                    _enrich_events_cache['list'] = lst
                    _enrich_events_cache['ts'] = ts
                logger.info('[Bzzoiro] 富化赛事列表从磁盘恢复 %d 条', len(lst))
    except Exception as e:
        logger.warning('[Bzzoiro] 富化列表磁盘恢复失败: %s', e)
    finally:
        # 读完之后才置位：先置位会让并发的请求看到"已加载但列表为空"，
        # 于是第一批请求照样退回"富化 0 场"。
        _enrich_disk_loaded = True


def _save_enrich_events_disk(lst):
    try:
        import atomic_json
        atomic_json.dump(_enrich_events_path(), {'ts': time.time(), 'list': lst},
                         ensure_ascii=False)
    except Exception as e:
        logger.warning('[Bzzoiro] 富化列表落盘失败: %s', e)


def enrich_state():
    """富化缓存状态（排查"富化 0 场"用）：内存条数、磁盘文件与条数、是否已尝试恢复。"""
    st = {'mem_len': len(_enrich_events_cache['list']),
          'mem_age_sec': (round(time.time() - _enrich_events_cache['ts'], 1)
                          if _enrich_events_cache['ts'] else None),
          'disk_loaded': _enrich_disk_loaded,
          'refreshing': _enrich_refreshing}
    try:
        path = _enrich_events_path()
        st['disk_path'] = path
        st['disk_exists'] = os.path.exists(path)
        if st['disk_exists']:
            with open(path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            st['disk_len'] = len(data.get('list') or [])
            st['disk_age_sec'] = round(time.time() - float(data.get('ts') or 0), 1)
    except Exception as e:
        st['disk_error'] = str(e)[:120]
    return st


def _refresh_enrich_events_async(limit=40):
    """后台刷新富化用赛事列表（不阻塞请求）。"""
    global _enrich_refreshing
    if _enrich_refreshing:
        return
    _enrich_refreshing = True

    def work():
        global _enrich_refreshing
        try:
            lst = fetch_events(date_from=None, date_to=None, limit=limit)
            if lst:
                _enrich_events_cache['list'] = lst
                _enrich_events_cache['ts'] = time.time()
                _save_enrich_events_disk(lst)
        except Exception as e:
            logger.warning('[Bzzoiro] enrich events refresh failed: %s', e)
        finally:
            _enrich_refreshing = False

    threading.Thread(target=work, daemon=True).start()


def _cached_bz_events(limit=40):
    """Bzzoiro 赛事列表缓存（供竞彩富化使用）。
    stale-while-revalidate：未过期直接返回；过期/为空时**立即返回旧值**并后台刷新，
    不阻塞请求（首次可能为空，下一轮刷新即可用）。"""
    cached = _enrich_events_cache['list']
    if cached and (time.time() - _enrich_events_cache['ts']) < _ENRICH_TTL:
        return cached
    _load_enrich_events_disk()
    cached = _enrich_events_cache['list']
    if cached:
        # 磁盘恢复的旧值：先返回它，再由后台刷新更新
        # 刷新在后台线程里做，不阻塞本次请求。
        _refresh_enrich_events_async(limit)
        return cached
    _refresh_enrich_events_async(limit)
    return cached or []


def enrich_jingcai_matches(matches):
    """用 Bzzoiro 数据富化竞彩场次：伤病/裁判/天气/球队状态（不改动竞彩编号与赔率）。
    优化：先按主队名建立哈希索引，将匹配从 O(N×M) 降为近 O(N)。"""
    if not API_KEY or not matches:
        return matches, 0
    try:
        # 注：曾试过 120 提升覆盖，但服务端拉取会超时/失败导致富化全空，回退 40
        bz_list = _cached_bz_events(40)
        if not bz_list:
            return matches, 0

        # 建立 (主队名->事件) 与 (客队名->事件) 的索引，供快速前缀匹配
        def _norm(s):
            return (s or '').replace(' ', '').lower()

        bz_by_home = {}
        bz_by_away = {}
        for b in bz_list:
            h = _norm(b.get('home_team'))
            a = _norm(b.get('away_team'))
            if h:
                bz_by_home.setdefault(h, []).append(b)
            if a:
                bz_by_away.setdefault(a, []).append(b)

        # 竞彩队名可能是 Bzzoiro 名的子串或超集，做一次小规模候选筛选
        def _candidates(mh, ma):
            cands = []
            seen = set()
            for store in (bz_by_home, bz_by_away):
                for nm in (mh, ma):
                    if not nm:
                        continue
                    for cand in store.get(nm, []):
                        if id(cand) not in seen:
                            seen.add(id(cand))
                            cands.append(cand)
                    for key, lst in store.items():
                        if nm != key and (nm in key or key in nm):
                            for cand in lst:
                                if id(cand) not in seen:
                                    seen.add(id(cand))
                                    cands.append(cand)
            return cands

        matched = 0
        for m in matches:
            mh = _norm(m.get('home_team'))
            ma = _norm(m.get('away_team'))
            cands = _candidates(mh, ma)
            best = None
            best_score = 0
            for b in cands:
                bh = _norm(b.get('home_team'))
                ba = _norm(b.get('away_team'))
                score = 0
                if mh and (mh in bh or bh in mh):
                    score += 2
                if ma and (ma in ba or ba in ma):
                    score += 2
                if not score:
                    continue
                # 时间接近加成
                mt = (m.get('time') or m.get('match_time') or '')[:2]
                bt = (b.get('match_time') or '')[:2]
                if mt and bt and mt == bt:
                    score += 1
                if score > best_score:
                    best_score = score
                    best = b
            # 准确性优先：要求「主客队双队名」均匹配（满分4）才认定，
            # 避免仅凭单队名子串+同小时(3分)错配到无关比赛，污染伤停/排名/国际盘。
            if best and best_score >= 4:
                m['bz_event_id'] = str(best.get('raw_event_id', '') or '')
                if best.get('ai_preview'):
                    m['ai_preview'] = best.get('ai_preview')
                m['injuries'] = best.get('injuries', {'home': [], 'away': [], 'home_count': 0, 'away_count': 0})
                m['referee'] = best.get('referee', {}) or {'name': '待定', 'strictness': '未知', 'avg_yellows': 0, 'avg_reds': 0, 'games': 0}
                m['weather'] = best.get('weather', {}) or {'code': None, 'desc': '未知', 'temp': None, 'wind': None, 'impact': '无明显影响'}
                m['home_form'] = best.get('home_form', '') or m.get('home_form', '')
                m['away_form'] = best.get('away_form', '') or m.get('away_form', '')
                m['home_rank'] = best.get('home_rank') or m.get('home_rank')
                m['away_rank'] = best.get('away_rank') or m.get('away_rank')
                m['home_xgd'] = best.get('home_xgd') or m.get('home_xgd')
                m['away_xgd'] = best.get('away_xgd') or m.get('away_xgd')
                m['home_coach'] = best.get('home_coach', '') or m.get('home_coach', '')
                m['away_coach'] = best.get('away_coach', '') or m.get('away_coach', '')
                m['venue_name'] = best.get('venue_name', '') or m.get('venue_name', '')
                matched += 1
        logger.info(f'[Bzzoiro] 富化竞彩 {matched}/{len(matches)} 场')
        return matches, matched
    except Exception as e:
        logger.warning(f'[Bzzoiro] enrich_jingcai_matches: {e}')
        return matches, 0


def fetch_events(date_from=None, date_to=None, limit=15):
    if not API_KEY:
        return []
    if date_from is None:
        date_from = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    if date_to is None:
        date_to = (datetime.now(timezone.utc) + timedelta(days=2)).strftime('%Y-%m-%d')

    url = f'{BASE_URL}/events/'
    params = {'date_from': date_from, 'date_to': date_to, 'status': 'upcoming'}

    try:
        resp = requests.get(url, headers=_headers(), params=params, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        results = data.get('results', [])
        if not isinstance(results, list):
            results = []

        matches = []
        for e in results:
            league_obj = e.get('league', {})
            if isinstance(league_obj, dict) and league_obj.get('is_women'):
                continue
            league_name_en = league_obj.get('name', '') if isinstance(league_obj, dict) else str(league_obj)
            if LEAGUE_NAME_MAP.get(league_name_en) is None:
                continue
            m = _parse_event_to_match(e)
            if m['win_odds'] <= 0 and m['draw_odds'] <= 0:
                continue
            if _already_started(m):
                continue
            matches.append(m)

        _assign_match_ids(matches)
        logger.info(f'[Bzzoiro] {len(matches)} 场')
        return matches[:limit]
    except Exception as e:
        logger.warning(f'[Bzzoiro] fetch_events: {e}')
        return []
def fetch_finished_events(date_from=None, date_to=None, limit=400, timeout=25):
    """拉取已完赛事件（含比分），供历史预测/回测按队名匹配结算。默认近 7 天。

    Bzzoiro v2 的 /events/ 列表是分页的（每页上限 200 条，next 里给 offset），
    单次请求拿不到整个日期窗口。这里按 offset 翻页直到拿够 limit 条或没有下一页；
    中途某一页失败时返回已经拿到的部分（不丢已拉到的赛果）。
    """
    if not API_KEY:
        return []
    if date_from is None:
        date_from = (datetime.now(timezone.utc) - timedelta(days=7)).strftime('%Y-%m-%d')
    if date_to is None:
        date_to = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    url = f'{BASE_URL}/events/'
    out, seen, offset = [], set(), 0
    try:
        while len(out) < limit:
            page = min(200, limit - len(out))
            params = {'date_from': date_from, 'date_to': date_to, 'status': 'finished',
                      'limit': page, 'offset': offset}
            # v2 偶发单页慢/超时：同一页重试一次，仍失败就用已经拿到的部分
            data = None
            last_err = None
            for _attempt in range(2):
                try:
                    resp = requests.get(url, headers=_headers(), params=params, timeout=timeout)
                    resp.raise_for_status()
                    data = resp.json()
                    break
                except Exception as _e:
                    last_err = _e
                    data = None
                    if _attempt == 0:
                        time.sleep(1.0)
            if data is None:
                raise last_err
            results = data.get('results', []) if isinstance(data, dict) else data
            if not isinstance(results, list) or not results:
                break
            added = 0
            for ev in results:
                if not isinstance(ev, dict):
                    continue
                eid = str(ev.get('id') or '')
                if eid and eid in seen:
                    continue
                if eid:
                    seen.add(eid)
                out.append(ev)
                added += 1
            if len(results) < page or added == 0:
                break
            offset += len(results)
        logger.info(f'[Bzzoiro] {len(out)} 场已完赛')
        return out[:limit]
    except Exception as e:
        logger.warning(f'[Bzzoiro] fetch_finished_events: {e}')
        return out[:limit]


# ===== 真实历史交锋 + 近况（从已完赛事件计算，带缓存） =====
import threading as _threading

_CN_ALIASES = {}
for _en, _cn in TEAM_NAME_CN.items():
    _CN_ALIASES.setdefault(_cn, set()).add(_en)

_finished_cache = {'ts': 0.0, 'events': None, 'form': None, 'pairs': None}
_finished_lock = _threading.Lock()
_FINISHED_TTL = 6 * 3600  # 6 小时


def _fnorm(s):
    return (s or '').replace(' ', '').replace('-', '').replace('.', '').lower()


def _load_finished_events():
    """拉取历史已完赛事件（带 6h 缓存）。返回原始 events 列表。

    v2 列表按页返回（上限 200/页），240 天窗口改为近 45 天 + 分页 600 条；
    timeout 放宽到 8s 以免多页翻页被误杀。
    """
    import time as _time
    with _finished_lock:
        if _finished_cache['events'] is not None and (_time.time() - _finished_cache['ts']) < _FINISHED_TTL:
            return _finished_cache['events']
    if not API_KEY:
        return []
    try:
        today = datetime.now(timezone.utc)
        results = fetch_finished_events(
            date_from=(today - timedelta(days=45)).strftime('%Y-%m-%d'),
            date_to=today.strftime('%Y-%m-%d'),
            limit=600, timeout=15) or []
        with _finished_lock:
            _finished_cache['events'] = results
            _finished_cache['ts'] = _time.time()
            _finished_cache['form'] = None
            _finished_cache['pairs'] = None
        logger.info(f'[Bzzoiro] 完赛事件缓存 {len(results)} 条')
        return results
    except Exception as e:
        logger.warning(f'[Bzzoiro] 完赛事件拉取失败: {e}')
        return []


def _build_finished_index():
    """构建 队名->近况 与 对阵->交锋 索引（缓存）。"""
    if _finished_cache['form'] is not None:
        return _finished_cache['form'], _finished_cache['pairs']
    events = _load_finished_events()
    team_form = {}
    pairs = {}
    for e in events:
        h = e.get('home_team')
        a = e.get('away_team')
        hs = e.get('home_score')
        as_ = e.get('away_score')
        if hs is None or as_ is None:
            continue
        hn, an = _fnorm(h), _fnorm(a)
        if not hn or not an:
            continue
        d = e.get('event_date') or ''
        rh = 'W' if hs > as_ else 'D' if hs == as_ else 'L'
        ra = 'W' if as_ > hs else 'D' if as_ == hs else 'L'
        team_form.setdefault(hn, []).append((d, rh))
        team_form.setdefault(an, []).append((d, ra))
        key = frozenset((hn, an))
        pairs.setdefault(key, []).append((d, hn, hs, as_))
    for k in team_form:
        team_form[k].sort(key=lambda x: x[0])
    for k in pairs:
        pairs[k].sort(key=lambda x: x[0])
    with _finished_lock:
        _finished_cache['form'] = team_form
        _finished_cache['pairs'] = pairs
    return team_form, pairs


def _alias_set(cn_name, en_name):
    s = set()
    if en_name:
        s.add(_fnorm(en_name))
    if cn_name:
        s.add(_fnorm(cn_name))
        for en in _CN_ALIASES.get(cn_name, ()):
            s.add(_fnorm(en))
    s.discard('')
    return s


def _find_key(alias_set, index):
    for k in alias_set:
        if k in index:
            return k
    return None


def fetch_h2h_and_form(matches):
    """为比赛列表注入真实 h2h 与近5场近况（home_form/away_form）。
    数据来自已完赛事件，缺失则保持为空（上层显示"暂无"）。返回注入成功的场次数。"""
    if not API_KEY or not matches:
        return 0
    try:
        team_form, pairs = _build_finished_index()
        if not team_form and not pairs:
            return 0
        injected = 0
        for m in matches:
            h_alias = _alias_set(m.get('home_team'), m.get('home_team_en'))
            a_alias = _alias_set(m.get('away_team'), m.get('away_team_en'))
            # 近况：取近5场，转成 从旧到新 的 W/D/L 字符串（不覆盖已有的真实状态）
            hk = _find_key(h_alias, team_form)
            ak = _find_key(a_alias, team_form)
            if hk and not m.get('home_form'):
                seq = [r for _d, r in team_form[hk][-5:]]
                m['home_form'] = ''.join(seq)
            if ak and not m.get('away_form'):
                seq = [r for _d, r in team_form[ak][-5:]]
                m['away_form'] = ''.join(seq)
            # 交锋：找两队共同的对阵记录
            pair_list = None
            for hh in h_alias:
                for aa in a_alias:
                    k = frozenset((hh, aa))
                    if k in pairs:
                        pair_list = pairs[k]
                        break
                if pair_list:
                    break
            if pair_list:
                recent = pair_list[-5:]
                results = []
                hw = dr = al = 0
                for _d, ev_home, hs, as_ in recent:
                    # 以当前主队视角归一化比分
                    if ev_home in h_alias:
                        sh, sa = hs, as_
                    else:
                        sh, sa = as_, hs
                    results.append(f'{sh}-{sa}')
                    if sh > sa:
                        hw += 1
                    elif sh == sa:
                        dr += 1
                    else:
                        al += 1
                if results:
                    m['h2h'] = {
                        'results': results,
                        'summary': f'近{len(results)}场: {hw}胜{dr}平{al}负',
                        'available': True,
                        'source': 'Bzzoiro完赛数据',
                    }
            if m.get('home_form') or m.get('away_form') or m.get('h2h'):
                injected += 1
        logger.info(f'[Bzzoiro] 真实交锋/近况注入 {injected}/{len(matches)} 场')
        return injected
    except Exception as e:
        logger.warning(f'[Bzzoiro] fetch_h2h_and_form: {e}')
        return 0


def fetch_standings(league_id):
    if not API_KEY or not league_id:
        return {}
    url = f'{BASE_URL}/leagues/{league_id}/standings/'
    try:
        resp = requests.get(url, headers=_headers(), timeout=15)
        resp.raise_for_status()
        data = resp.json()
        groups = data.get('groups', {})
        if not groups:
            return {}
        all_teams = {}
        for group_name, teams in groups.items():
            for t in teams:
                entry = {
                    'position': t.get('position'), 'team': t.get('team'),
                    'played': t.get('played'), 'won': t.get('won'),
                    'drawn': t.get('drawn'), 'lost': t.get('lost'),
                    'gf': t.get('gf'), 'ga': t.get('ga'), 'gd': t.get('gd'),
                    'pts': t.get('pts'), 'form': t.get('form', ''),
                    'xgf': t.get('xgf'), 'xga': t.get('xga'),
                    'group': group_name,
                }
                all_teams[str(t.get('team_id'))] = entry
                all_teams[t.get('team', '')] = entry
        return all_teams
    except Exception as e:
        logger.warning(f'[Bzzoiro] standings {league_id}: {e}')
        return {}


_pred_cache = {'ts': 0, 'data': {}}
_pred_lock = threading.Lock()
_pred_refreshing = False
_PRED_TTL = 300


def _pred_fetch():
    """实际拉取预测并写缓存（网络调用，供后台线程使用）。"""
    url = f'{BASE_URL}/predictions/'
    try:
        resp = requests.get(url, headers=_headers(), params={'upcoming': 'true'}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        results = data.get('results', [])
        if not isinstance(results, list):
            results = []
        pred_map = {}
        for p in results:
            event = p.get('event')
            eid = event.get('id') if isinstance(event, dict) else (int(event) if isinstance(event, (int, str)) else None)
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
        logger.info(f'[Bzzoiro] {len(pred_map)} 条预测')
        if pred_map:
            with _pred_lock:
                _pred_cache['ts'] = time.time()
                _pred_cache['data'] = pred_map
        return pred_map
    except Exception as e:
        logger.warning(f'[Bzzoiro] predictions: {e}')
        return {}


def _refresh_predictions_async():
    global _pred_refreshing
    with _pred_lock:
        if _pred_refreshing:
            return
        _pred_refreshing = True

    def work():
        global _pred_refreshing
        try:
            _pred_fetch()
        finally:
            with _pred_lock:
                _pred_refreshing = False

    threading.Thread(target=work, daemon=True).start()


def fetch_predictions():
    """预测映射（stale-while-revalidate）：未过期直接返回；过期先返回旧值并后台刷新，
    不阻塞请求（首次可能为空，下一轮刷新即可用）。"""
    if not API_KEY:
        return {}
    with _pred_lock:
        data = _pred_cache['data']
        fresh = bool(data) and (time.time() - _pred_cache['ts']) < _PRED_TTL
    if fresh:
        return data
    _refresh_predictions_async()
    return data or {}


def fetch_standings_for_matches(matches):
    league_ids = set(m.get('league_id') for m in matches if m.get('league_id'))
    all_standings = {}
    for lid in league_ids:
        s = fetch_standings(lid)
        if s:
            all_standings[str(lid)] = s
    logger.info(f'[Bzzoiro] {len(all_standings)} 联赛积分榜')
    return all_standings


def fetch_intl_odds_for_matches(matches, max_matches=6):
    """拉取国际博彩公司 1x2 赔率，用于与竞彩官方赔率对比（找价值）。
    Source: Bzzoiro Odds API。仅对 Bzzoiro 来源场次（raw_event_id 为事件ID）有效；
    返回 {event_id: {'bookmakers': [...], 'best': {...}, 'count': N}}。
    注意：API 单次硬上限 50 条，故每场只取一次并聚合「每公司每结果的最新报价」。

    2026-11-30 修复：上游 `/odds/?match=<id>` 的过滤并不总是生效——实测多场拿到
    同一批报价（连 previous_decimal_odds 都相同）。因此这里加两层护栏：
      ① 若记录自带场次标识（match / match_id / event / fixture 等），按事件ID严格过滤；
      ② 同一批调用里若两个不同事件拿到完全相同的报价指纹，判为串场，丢弃并记录。
    宁可没有国际盘（走 fallback），也不要把别场的赔率当成这场的。
    """
    global _PROBE_EID
    if not API_KEY:
        return {}
    _SIDE = {'HOME': 'home', 'DRAW': 'draw', 'AWAY': 'away'}
    intl = {}
    done = 0
    seen_sig = {}
    dup_dropped = 0
    for m in matches:
        if done >= max_matches:
            break
        eid = str(m.get('bz_event_id') or m.get('raw_event_id', '') or '')
        if not eid.isdigit():
            continue
        # 主路径：事件详情自带 1x2 赔率（唯一「按场次」的真实来源）
        detail = _event_detail_best(eid)
        if detail:
            best, extra = detail
            bms = [{'code': 'bz_consensus', 'name': 'Bzzoiro 共识',
                    'home': {'odds': best['home'], 'prev': 0, 'move': ''},
                    'draw': {'odds': best['draw'], 'prev': 0, 'move': ''},
                    'away': {'odds': best['away'], 'prev': 0, 'move': ''}}]
            intl[eid] = {
                'bookmakers': bms,
                'best': best,
                'movement': {'trend': {'home': 0, 'draw': 0, 'away': 0, 'total': 0},
                             'pressure_side': '资金均衡'},
                'count': 1,
                'totals': extra,
                'meta': {'raw': 1, 'filter': 'event_detail', 'verified': True,
                         'param': 'event_detail',
                         'implied_sum': round(_implied_sum(best), 3)},
            }
            done += 1
            try:
                if not _PROBE_EID:
                    _PROBE_EID = eid
                _INTL_DEBUG[eid] = {'tried': ['event_detail:1'], 'param': 'event_detail',
                                    'raw': 1, 'kept': True}
                while len(_INTL_DEBUG) > _INTL_DEBUG_MAX:
                    _INTL_DEBUG.pop(next(iter(_INTL_DEBUG)))
            except Exception:
                pass
            continue

        # 兼容路径：旧 /odds/ 接口（实测忽略场次过滤，默认关闭）
        if str(os.environ.get('BZZOIRO_ODDS_LEGACY', '0')).lower() not in ('1', 'true', 'yes'):
            done += 1
            try:
                _INTL_DEBUG[eid] = {'tried': ['event_detail:0'], 'param': '',
                                    'raw': 0, 'kept': False}
                while len(_INTL_DEBUG) > _INTL_DEBUG_MAX:
                    _INTL_DEBUG.pop(next(iter(_INTL_DEBUG)))
            except Exception:
                pass
            continue

        records, tried, param_used = _fetch_event_odds(eid, _SIDE)
        done += 1
        try:
            if not _PROBE_EID:
                _PROBE_EID = eid
            _INTL_DEBUG[eid] = {'tried': tried, 'param': param_used,
                                'raw': len(records or []), 'kept': bool(records)}
            while len(_INTL_DEBUG) > _INTL_DEBUG_MAX:
                _INTL_DEBUG.pop(next(iter(_INTL_DEBUG)))
        except Exception:
            pass
        if not records:
            logger.info('[Bzzoiro] 事件 %s 无可用国际赔率（尝试 %s）', eid, tried)
            continue

        # ① 记录自带事件标识时严格过滤（字段名各版本不同，逐个试）
        records, filter_field = _filter_records_by_event(records, eid)
        if not records:
            logger.info('[Bzzoiro] 事件 %s 的国际赔率记录全部属于其他场次，已丢弃', eid)
            continue

        per = {}
        for rec in records:
            side = _SIDE.get(str(rec.get('outcome', '')).upper())
            if not side:
                continue
            code = rec.get('bookmaker_code', '')
            if not code:
                continue
            ts = rec.get('updated_at', '') or ''
            d = per.setdefault(code, {'name': rec.get('bookmaker', ''),
                                      'sides': {}, 'ts': {}})
            if side not in d['ts'] or ts >= d['ts'][side]:
                d['sides'][side] = {
                    'odds': float(rec.get('decimal_odds', 0) or 0),
                    'prev': float(rec.get('previous_decimal_odds', 0) or 0),
                    'move': rec.get('movement', '') or ''
                }
                d['ts'][side] = ts

        bookmakers = []
        for code, d in per.items():
            if len(d['sides']) < 2:
                continue
            bookmakers.append({
                'code': code, 'name': d['name'],
                'home': d['sides'].get('home', {}),
                'draw': d['sides'].get('draw', {}),
                'away': d['sides'].get('away', {})
            })
        if not bookmakers:
            continue

        # ③ 合理性：三家最优赔率拼出来的隐含概率和必须接近 1（真实市场 0.90~1.12）。
        # 若拿的是别场报价（例如 5.07/4.13/3.0 → 0.77），直接判为不可用。
        _best_tmp = {k: max([b[k]['odds'] for b in bookmakers if b.get(k, {}).get('odds')] or [0])
                     for k in ('home', 'draw', 'away')}
        if not _plausible_best(_best_tmp):
            logger.warning('[Bzzoiro] 事件 %s 的国际赔率隐含概率和异常（%.3f），疑似别场数据，已丢弃',
                           eid, _implied_sum(_best_tmp))
            continue

        # ② 串场指纹：不同事件拿到完全相同的报价，只可能是上游没按场次过滤
        sig = _odds_signature(bookmakers)
        if sig in seen_sig and seen_sig[sig] != eid:
            dup_dropped += 1
            logger.warning('[Bzzoiro] 事件 %s 与 %s 的国际赔率完全相同，判定为串场数据，已丢弃',
                           eid, seen_sig[sig])
            continue
        seen_sig[sig] = eid

        def _best(k):
            vals = [b[k]['odds'] for b in bookmakers if b.get(k, {}).get('odds')]
            return max(vals) if vals else 0

        # 汇总多公司赔率变动趋势（正=下降/资金流入，负=上升）
        trend = {'home': 0, 'draw': 0, 'away': 0, 'total': 0}
        for bm in bookmakers:
            for side in ('home', 'draw', 'away'):
                mv = (bm.get(side) or {}).get('move') or ''
                if mv == 'SHORTENING':
                    trend[side] += 1
                    trend['total'] += 1
                elif mv == 'DRIFTING':
                    trend[side] -= 1
                    trend['total'] += 1
        if trend['total'] > 0 and any(trend[s] for s in ('home', 'draw', 'away')):
            _mx = max(('home', 'draw', 'away'), key=lambda s: trend[s])
            pressure_side = {'home': '主队资金热', 'draw': '平局资金热', 'away': '客队资金热'}[_mx]
        else:
            pressure_side = '资金均衡'

        intl[eid] = {
            'bookmakers': bookmakers,
            'best': {'home': _best('home'), 'draw': _best('draw'), 'away': _best('away')},
            'movement': {'trend': trend, 'pressure_side': pressure_side},
            'count': len(bookmakers),
            'meta': {'raw': len(records), 'filter': filter_field,
                     'verified': bool(filter_field), 'param': param_used,
                     'implied_sum': round(_implied_sum(_best_tmp), 3)}
        }

    logger.info(f'[Bzzoiro] {len(intl)} 场国际赔率对比（丢弃串场 {dup_dropped} 场）')
    return intl


# 记录里可能带的事件标识字段（不同上游版本命名不一）
_EVENT_ID_KEYS = ('match', 'match_id', 'matchId', 'event', 'event_id', 'eventId',
                  'fixture', 'fixture_id', 'fixtureId')

# /odds/ 的场次过滤参数名：文档写 match，但实测该名会被忽略（返回全量最近 50 条）。
# 逐个试，命中即用；把实际生效的参数名写进 meta，便于以后排查。
_ODDS_PARAM_NAMES = ('match', 'event', 'match_id', 'fixture')

# 最近几次取数的诊断信息（eid → 尝试记录）。挂到 /health，便于线上判断
# 「到底哪个参数名才真的按场次过滤」，不打印任何密钥。
_INTL_DEBUG = {}
_INTL_DEBUG_MAX = 8
_LAST_RAW_KEYS = []


def intl_debug():
    """返回最近几次国际赔率取数的尝试记录（供 /health 诊断用）。"""
    try:
        out = {k: dict(v) for k, v in list(_INTL_DEBUG.items())[-_INTL_DEBUG_MAX:]}
        out['_raw_keys'] = list(_LAST_RAW_KEYS)
        out['_endpoints'] = probe_odds_endpoints(_PROBE_EID)
        return out
    except Exception:
        return {}


# 探测「有没有按场次取赔率的端点」用的缓存，避免每次 /health 都打外网
_PROBE_EID = ''
_PROBE_CACHE = {'ts': 0.0, 'eid': '', 'data': {}}
_PROBE_PATHS = ('/events/%s/', '/events/?limit=2')


def probe_odds_endpoints(eid, max_age=900):
    """探测几个可能的「按场次取赔率」端点，返回状态码与返回字段名。

    只给 /health 用：确认上游到底有没有可用于单场的赔率来源。不输出密钥。
    """
    eid = str(eid or '')
    if not eid:
        return {}
    now = time.time()
    if _PROBE_CACHE['eid'] == eid and now - _PROBE_CACHE['ts'] < max_age:
        return dict(_PROBE_CACHE['data'])
    out = {}
    for tpl in _PROBE_PATHS:
        path = tpl % eid
        try:
            r = requests.get(BASE_URL + path, headers=_headers(), timeout=12)
            keys = []
            is_list = False
            n = 0
            try:
                j = r.json()
                if isinstance(j, dict):
                    keys = sorted(str(k) for k in j.keys())
                    n = 1
                    if 'odds' in j:
                        keys = keys + ['[odds type=%s len=%s]' % (type(j['odds']).__name__,
                                                                  len(j['odds']) if hasattr(j['odds'], '__len__') else '?')]
                    okeys = [k for k in j.keys() if str(k).startswith('odds')]
                    if okeys:
                        fmt = out.setdefault('_odds_fields', {}).setdefault(path, {})
                        for ok in okeys:
                            try:
                                fmt[ok] = j.get(ok)
                            except Exception:
                                pass
                elif isinstance(j, list):
                    is_list = True
                    n = len(j)
                    if j and isinstance(j[0], dict):
                        keys = sorted(str(k) for k in j[0].keys())
                        okeys = [k for k in j[0].keys() if str(k).startswith('odds')]
                        if okeys:
                            fmt = out.setdefault('_odds_fields', {}).setdefault(path, {})
                            for ok in okeys:
                                fmt[ok] = j[0].get(ok)
            except Exception:
                pass
            out[path] = {'code': r.status_code, 'list': is_list, 'n': n,
                         'keys': keys, 'body': (r.text or '')[:140]}
        except Exception as e:
            out[path] = {'code': 0, 'error': str(e)[:80]}
    try:
        _PROBE_CACHE.update({'ts': now, 'eid': eid, 'data': dict(out)})
    except Exception:
        pass
    return out


def _implied_sum(best):
    """三家「各公司最优」拼出来的隐含概率和。真实市场通常在 0.90~1.12。"""
    vals = [best.get(k) for k in ('home', 'draw', 'away')]
    if not all(vals):
        return 0.0
    try:
        return sum(1.0 / float(v) for v in vals)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _plausible_best(best, lo=0.90, hi=1.12):
    s = _implied_sum(best)
    return lo <= s <= hi


# 事件详情里的 1x2 赔率（单家公司/共识价），带 5 分钟缓存，避免同一场反复打。
_EVENT_ODDS_CACHE = {}
_EVENT_ODDS_TTL = 300
_EVENT_ODDS_MAX = 400


def _event_detail_best(eid):
    """从 /events/{id}/ 取 1x2 赔率（这是唯一按场次返回的真实来源）。

    返回 (best, extra) 或 None。best 三路缺一/隐含概率离谱都返回 None。
    /odds/?match=... 实测忽略过滤条件，只能作为历史兼容保留。
    """
    eid = str(eid or '')
    if not eid:
        return None
    now = time.time()
    hit = _EVENT_ODDS_CACHE.get(eid)
    if hit and now - hit[0] < _EVENT_ODDS_TTL:
        return hit[1]
    try:
        r = requests.get(f'{BASE_URL}/events/{eid}/', headers=_headers(), timeout=12)
        r.raise_for_status()
        ev = r.json() or {}
    except Exception:
        ev = {}
    res = None
    if isinstance(ev, dict):
        def _f(k):
            try:
                return float(ev.get(k) or 0)
            except (TypeError, ValueError):
                return 0.0
        best = {'home': _f('odds_home'), 'draw': _f('odds_draw'), 'away': _f('odds_away')}
        if all(best.values()) and _plausible_best(best):
            extra = {k: ev.get(k) for k in
                     ('odds_over_25', 'odds_under_25', 'odds_btts_yes', 'odds_btts_no')
                     if ev.get(k)}
            res = (best, extra)
    try:
        if len(_EVENT_ODDS_CACHE) > _EVENT_ODDS_MAX:
            _EVENT_ODDS_CACHE.clear()
        _EVENT_ODDS_CACHE[eid] = (now, res)
    except Exception:
        pass
    return res


def _fetch_event_odds(eid, side_map):
    """按候选参数名逐个请求，返回 (records, tried, param_used)。

    只有「拿到的报价合理」才接受，避免把上游的全量列表当成这场的数据。
    """
    tried = []
    for name in _ODDS_PARAM_NAMES:
        try:
            r = requests.get(f'{BASE_URL}/odds/', headers=_headers(),
                             params={name: eid, 'market': '1x2', 'limit': 50}, timeout=12)
            r.raise_for_status()
            records = r.json().get('results', []) or []
        except Exception:
            tried.append(name + ':err')
            continue
        tried.append('%s:%d' % (name, len(records)))
        if records:
            global _LAST_RAW_KEYS
            try:
                _LAST_RAW_KEYS = sorted(str(k) for k in records[0].keys())
            except Exception:
                _LAST_RAW_KEYS = []
        if not records:
            continue
        records, _ = _filter_records_by_event(records, eid)
        if not records:
            continue
        per = {}
        for rec in records:
            side = side_map.get(str(rec.get('outcome', '')).upper())
            code = rec.get('bookmaker_code', '')
            if not side or not code:
                continue
            ts = rec.get('updated_at', '') or ''
            d = per.setdefault(code, {'sides': {}, 'ts': {}})
            if side not in d['ts'] or ts >= d['ts'][side]:
                d['sides'][side] = float(rec.get('decimal_odds', 0) or 0)
                d['ts'][side] = ts
        best = {}
        for k in ('home', 'draw', 'away'):
            vals = [d['sides'][k] for d in per.values() if d['sides'].get(k)]
            best[k] = max(vals) if vals else 0
        if _plausible_best(best):
            return records, tried, name
    return [], tried, ''


def _record_event_id(rec):
    for k in _EVENT_ID_KEYS:
        if k not in rec:
            continue
        v = rec.get(k)
        if isinstance(v, dict):
            v = v.get('id')
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ''


def _filter_records_by_event(records, eid):
    """按记录自带的事件标识过滤；记录完全不带标识时原样返回并标 filter=''。"""
    ids = [_record_event_id(r) for r in records]
    if not any(ids):
        return records, ''
    kept = [r for r, rid in zip(records, ids) if rid == eid]
    return kept, 'match'


def _odds_signature(bookmakers):
    parts = []
    for b in sorted(bookmakers, key=lambda x: str(x.get('code', ''))):
        for side in ('home', 'draw', 'away'):
            o = (b.get(side) or {}).get('odds')
            if o:
                parts.append(f'{b.get("code")}|{side}|{round(float(o), 3)}')
    return ';'.join(parts)


# ===== 赔率变动懒加载（/api/odds-movement 使用） =====
# 前端首屏后按 raw_event_id 懒加载「初赔→即赔」变动；每场单独缓存 120s，
# 避免页面 60s 自动刷新时反复打上游（Bzzoiro /odds/ 单场一次，成本不低）。
_odds_move_cache = {}
_odds_move_lock = threading.Lock()
_ODDS_MOVE_TTL = 120
_ODDS_MOVE_MAX = 500


def fetch_odds_movement_for_matches(matches, max_matches=12):
    """返回 {event_id: {'trend': {...}, 'total': 公司数, 'pressure_side': '...'}}。

    数据复用 fetch_intl_odds_for_matches 的解析结果，只保留前端渲染所需字段。
    拉不到/无数据的场次同样写入缓存（空值），避免重复请求。
    """
    if not API_KEY or not matches:
        return {}
    now = time.time()
    out, missing = {}, []
    with _odds_move_lock:
        for m in matches:
            eid = str(m.get('bz_event_id') or m.get('raw_event_id') or '')
            if not eid:
                continue
            hit = _odds_move_cache.get(eid)
            if hit and (now - hit[0] < _ODDS_MOVE_TTL):
                if hit[1]:
                    out[eid] = hit[1]
            else:
                missing.append(m)
    if missing:
        intl = fetch_intl_odds_for_matches(missing, max_matches=max_matches)
        for eid, v in intl.items():
            mv = v.get('movement') or {}
            payload = {
                'trend': mv.get('trend') or {'home': 0, 'draw': 0, 'away': 0, 'total': 0},
                'total': v.get('count') or 0,
                'pressure_side': mv.get('pressure_side') or '',
            }
            out[str(eid)] = payload
            with _odds_move_lock:
                _odds_move_cache[str(eid)] = (now, payload)
        # 负缓存：本场没拉到数据时同样缓存，避免刷新时反复请求
        with _odds_move_lock:
            for m in missing:
                eid = str(m.get('bz_event_id') or m.get('raw_event_id') or '')
                if eid and eid not in out and eid not in _odds_move_cache:
                    _odds_move_cache[eid] = (now, {})
            if len(_odds_move_cache) > _ODDS_MOVE_MAX:
                for k in list(_odds_move_cache)[:-_ODDS_MOVE_MAX]:
                    _odds_move_cache.pop(k, None)
    return {k: v for k, v in out.items() if v}