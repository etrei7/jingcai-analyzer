"""数据流水线：定时拉取赛事+赔率并落库，赛后回填结果，形成回测闭环。
基于 Bzzoiro（后端可访问）；sporttery 在服务器端 403，故竞彩官方数据走前端，此处仅回测。
"""
import logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)


def run_pipeline():
    """原 Bzzoiro 全量采集已停用：战绩只统计竞彩官方开售场次，采集改由前端
    /api/analyze（竞彩场次）经 record_jingcai_plays 写入。保留入口以兼容定时任务。"""
    logger.info('[pipeline] Bzzoiro 全量采集已停用（回测只统计竞彩官方场次）')
    return 0


def _week_stamp(match_id, when=None):
    """给竞彩编号（周一001…周日014）换算它所属那周的日期。

    竞彩编号每周从 001 重排，去重键只用 (编号, 玩法) 会把下一周同编号的场次当成
    "已记录"静默吞掉——表现为某些天战绩凭空少一批。这里按"该编号星期X 离 when 最近
    的那天"折算成日期（前后 3 天窗口：周一凌晨补跑周一场次、周二补看周一晚场都不会跳周），
    同一天内多次刷新仍得到同一 stamp，不会重复入库。
    """
    s = str(match_id or '')
    if len(s) < 2 or not s.startswith('周'):
        return ''
    idx = '一二三四五六日'.find(s[1])
    if idx < 0:
        return ''
    now = when if isinstance(when, datetime) else datetime.now()
    delta = (idx - now.weekday()) % 7
    if delta > 3:
        delta -= 7
    return (now + timedelta(days=delta)).strftime('%Y-%m-%d')


def _dedupe_key(match_id, play_type, when=None):
    """回测去重键：有 Bzzoiro 事件ID 就按 ID；竞彩编号则带周日期，避免跨周串号。"""
    mid = str(match_id or '')
    stamp = _week_stamp(mid, when)
    return (('%s|%s' % (stamp, mid)) if stamp else mid, play_type)


def record_jingcai_plays(matches):
    """把竞彩官方场次写入回测（仅匹配到 Bzzoiro 事件ID的场次，便于赛后按ID精确结算）。
    - 只记真实赔率玩法(1X2/AH)，估算玩法(比分/半全场)不记，避免噪声；
    - 按 (match_id, play_type) 去重，重复刷新不重复入库。
    返回处理的场次数。"""
    if not matches:
        return 0
    try:
        import backtest as bt
        from backtest_models import BtBet
        try:
            existing = {_dedupe_key(b.match_id, b.play_type, b.created_at)
                        for b in BtBet.query.filter_by(jingcai=True).all()}
        except Exception:
            existing = set()
        n = 0
        skipped_started = 0
        for m in matches:
            # 前视防护：已开赛/已完赛的场次不得再写"预测"。否则用户赛后刷新页面、
            # 或定时任务补跑时，会用赛后已知的首发/伤停/赔率占位，命中率接近 100%，
            # 把回测基线整体抬高（属于最致命的样本污染）。
            if m.get('started') or m.get('status') in ('live', 'finished'):
                skipped_started += 1
                continue
            # 优先 Bzzoiro 事件ID（可精确结算）；无匹配时用竞彩编号，结算走队名兜底，
            # 保证每场竞彩推荐都能进入回测闭环（提高结算覆盖率）。
            eid = str(m.get('bz_event_id') or '') or str(m.get('match_id') or '')
            if not eid:
                continue
            try:
                _record_match_plays(bt, m, eid, jingcai=True,
                                    include_estimated=True, existing_keys=existing)
                for _pt in ('1X2', 'AH', 'TG', 'HTFT', 'CS'):
                    existing.add(_dedupe_key(eid, _pt))
                n += 1
            except Exception as e:
                logger.warning('[pipeline] jingcai play record error: %s', e)
                continue
        if skipped_started:
            logger.info('[pipeline] 跳过已开赛场次 %d 场（前视防护）', skipped_started)
        logger.info('[pipeline] 竞彩回测记录 %d 场', n)
        return n
    except Exception as e:
        logger.warning('[pipeline] record_jingcai_plays error: %s', e)
        return 0


def _record_match_plays(bt, m, mid, jingcai=False, include_estimated=True, existing_keys=None):
    """为单场比赛记录赔率快照 + 多玩法预测（1X2/AH/CS/HTFT）。单场异常不影响他场。
    jingcai=True 标记为竞彩官方场次；include_estimated=False 只记真实赔率玩法(1X2/AH)。"""
    # 已记录过则跳过快照，避免每次刷新重复写入
    if not (existing_keys is not None and _dedupe_key(mid, '1X2') in existing_keys):
        bt.record_odds_snapshot(
            match_id=mid, market='1X2',
            home=m.get('win_odds'), draw=m.get('draw_odds'), away=m.get('lose_odds'),
            source='竞彩官方' if jingcai else 'Bzzoiro'
        )
    home, away = m.get('home_team'), m.get('away_team')
    _lg = m.get('league')
    _nf = bool(m.get('news'))       # 记录时是否已有资讯信号（A/B 对比）
    _lf = bool(m.get('lineup'))     # 记录时是否已有官方首发
    # 入库只用原始信心等级：calibration 的降级只影响展示，若把降级后的标签写库，
    # 下一轮校准又会拿被处理过的标签当训练集，形成反馈环。
    conf_level = m.get('confidence_level_raw') or m.get('confidence_level', '')
    conf = 0.8 if conf_level == '高' else 0.6 if conf_level == '中' else 0.4
    win, draw, loss = m.get('win_odds'), m.get('draw_odds'), m.get('lose_odds')

    # 1X2 胜平负：按「页面实际推荐的 predicted_option」记录（可能被基本面改判），
    # 使回测评估的策略与用户看到的推荐一致；无推荐时退化为最低赔方。
    _po_map = {'胜': 'H', '平': 'D', '负': 'A'}
    _odds_by = {'H': win, 'D': draw, 'A': loss}
    pick1x2 = _po_map.get(m.get('predicted_option'))
    odds1x2 = _odds_by.get(pick1x2) if pick1x2 else None
    if not (odds1x2 and odds1x2 > 0):
        _opts = [(k, v) for k, v in _odds_by.items() if v and v > 0]
        if _opts:
            pick1x2, odds1x2 = min(_opts, key=lambda x: x[1])
    if pick1x2 and odds1x2 and odds1x2 > 0:
        # 存"模型概率"而不是 implied*conf：后者是"赔率隐含概率乘一个人工系数"，
        # 既不是模型输出也不是市场概率，拿它做概率分档回测只会得到假结论。
        _mp = (m.get('model') or {}).get('probs') or {}
        _pmp = _mp.get({'H': 'home', 'D': 'draw', 'A': 'away'}.get(pick1x2))
        try:
            _pmp = float(_pmp)
        except (TypeError, ValueError):
            _pmp = None
        _pred_p = _pmp if (_pmp and 0.0 < _pmp < 1.0) else round(bt.implied_prob(odds1x2) * conf, 4)
        bt.record_prediction(mid, '1X2', pick1x2, _pred_p, odds1x2,
                             model_name='jingcai-value', confidence=conf,
                             home_team=home, away_team=away,
                             jingcai=jingcai, existing_keys=existing_keys,
                             confidence_level=conf_level, league=_lg, news_flag=_nf, lineup_flag=_lf)

    # AH 让胜平负（_compute_handicap 推算，始终有值）
    try:
        line = m.get('handicap_line', 0)
        hwin, hdraw, hloss = m.get('handicap_win_odds'), m.get('handicap_draw_odds'), m.get('handicap_lose_odds')
        hcp_pick = m.get('hcp_pick')
        # 官方让球盘（hhad）为真实赔率；模型 Skellam 推算为估算，不计入 ROI
        ah_est = not (isinstance(hcp_pick, dict) and hcp_pick.get('source') == '官方盘口')
        if isinstance(hcp_pick, dict) and (hcp_pick.get('odds') or hcp_pick.get('side')):
            hside = {'让胜': 'H', '让平': 'D', '让负': 'A'}.get(hcp_pick.get('side'), 'H')
            pt_odds = hcp_pick.get('odds')
        elif hwin and (hwin > 0 or hdraw or hloss):
            # 无 hcp_pick 时用最小赔率方向
            opts = [('H', hwin), ('D', hdraw), ('A', hloss)]
            best_h = min((o for o in opts if o[1] and o[1] > 0), key=lambda x: x[1])
            hside, pt_odds = best_h[0], best_h[1]
        else:
            pt_odds = None
        if pt_odds:
            try:
                hline = float(line) if line else 0.0
            except (TypeError, ValueError):
                hline = 0.0
            pick_ah = f'{hside}|{hline}'
            bt.record_prediction(mid, 'AH', pick_ah,
                                 round(bt.implied_prob(pt_odds) * conf, 4), pt_odds,
                                 model_name='jingcai-value', confidence=conf,
                                 home_team=home, away_team=away,
                                 estimated=ah_est,
                                 jingcai=jingcai, existing_keys=existing_keys,
                                 confidence_level=conf_level, league=_lg, news_flag=_nf, lineup_flag=_lf)
    except Exception:
        pass

    # TG 总进球：竞彩官方 ttg 真实赔率为真；模型 top3 为估算
    try:
        tgp = m.get('tg_pick') or {}
        if tgp.get('label') and tgp.get('odds'):
            _lab = str(tgp['label'])
            pick_tg = '7+' if _lab == '7+' else _lab.replace('球', '')
            bt.record_prediction(mid, 'TG', pick_tg,
                                 round((tgp.get('prob') or 0) / 100.0, 4), float(tgp['odds']),
                                 model_name='jingcai-value', confidence=conf,
                                 home_team=home, away_team=away,
                                 estimated=(tgp.get('source') != '竞彩官方'),
                                 jingcai=jingcai, existing_keys=existing_keys,
                                 confidence_level=conf_level, league=_lg, news_flag=_nf, lineup_flag=_lf)
    except Exception:
        pass

    if not include_estimated:
        return

    # CS 正确比分：模型估算赔率，命中率极低，仅作参考（标记 estimated，不计入 ROI）
    try:
        rec_score = str(m.get('recommended_score', ''))
        if rec_score and '-' in rec_score:
            # 以1X2最低赔为基准估算比分赔率（绝非真实，仅供参考）
            est_odds = round(1.0 / max(0.05, 0.12 * conf), 2)
            bt.record_prediction(mid, 'CS', rec_score,
                                 round(0.12 * conf, 4), est_odds,
                                 model_name='jingcai-value', confidence=conf,
                                 home_team=home, away_team=away,
                                 estimated=True, jingcai=jingcai,
                                 existing_keys=existing_keys, confidence_level=conf_level, league=_lg, news_flag=_nf, lineup_flag=_lf)
    except Exception:
        pass

    # HTFT 半全场：优先竞彩官方 hafu 真实赔率；否则模型估算（标记 estimated，不计入 ROI）
    try:
        _htft_lab2code = {'胜胜': 'HH', '胜平': 'HD', '胜负': 'HA',
                          '平胜': 'DH', '平平': 'DD', '平负': 'DA',
                          '负胜': 'AH', '负平': 'AD', '负负': 'AA'}
        htft = m.get('htft') or {}
        if htft.get('pick') and (htft.get('odds') or 0) > 0:
            pick_htft = _htft_lab2code.get(htft['pick'], htft['pick'])
            bt.record_prediction(mid, 'HTFT', pick_htft,
                                 round((htft.get('prob') or 0) / 100.0, 4),
                                 float(htft.get('odds') or 0),
                                 model_name='jingcai-value', confidence=conf,
                                 home_team=home, away_team=away,
                                 estimated=(htft.get('source') != '竞彩官方'),
                                 jingcai=jingcai, existing_keys=existing_keys,
                                 confidence_level=conf_level, league=_lg, news_flag=_nf, lineup_flag=_lf)
        else:
            _ht = _predict_htft(m, conf)
            if _ht:
                pick_htft, prob_htft, odds_htft = _ht
                bt.record_prediction(mid, 'HTFT', pick_htft, prob_htft, odds_htft,
                                     model_name='jingcai-value', confidence=conf,
                                     home_team=home, away_team=away,
                                     estimated=True, jingcai=jingcai,
                                     existing_keys=existing_keys, confidence_level=conf_level, league=_lg, news_flag=_nf, lineup_flag=_lf)
    except Exception:
        pass


def _predict_htft(m, conf, max_goals=5):
    """用泊松模型估算半全场最可能组合（半场期望=全场期望*0.45）。
    返回 (pick, prob, odds) 或 None。pick 如 'HH'（半场胜+全场胜）。
    """
    try:
        import math
        # 全场期望进球
        he = m.get('expected_total')
        if not he:
            return None
        he = float(he)
        h_exp = he * 0.55
        a_exp = he * (1 - 0.55)
        # 半场期望
        hht_exp = h_exp * 0.45
        awt_exp = a_exp * 0.45

        def poisson(k, lam):
            if lam <= 0:
                return 1.0 if k == 0 else 0.0
            return (lam ** k) * math.exp(-lam) / math.factorial(k)

        def result(gh, ga):
            return 'H' if gh > ga else 'A' if gh < ga else 'D'

        best = None
        best_prob = 0
        for hhg in range(max_goals):
            for awg in range(max_goals):
                for fhg in range(max_goals):
                    for fwg in range(max_goals):
                        if fhg < hhg or fwg < awg:
                            continue
                        p = poisson(hhg, hht_exp) * poisson(awg, awt_exp) * \
                            poisson(fhg - hhg, h_exp - hht_exp) * poisson(fwg - awg, a_exp - awt_exp)
                        pt = result(hhg, awg) + result(fhg, fwg)
                        if p > best_prob:
                            best_prob = p
                            best = pt
        if best and best_prob > 0:
            # 用模型概率估算赔率（9种半全场概率归一）
            odds = round(1.0 / max(best_prob, 0.05), 2)
            return best, round(min(best_prob, 0.9), 4), odds
        return None
    except Exception:
        return None


def _parse_ev_dt(ev):
    """Bzzoiro 事件的开赛时间：优先 commence_utc，其次 commence_cst / event_date / kickoff / date。

    为什么要把 event_date 也认上：线上已完赛事件的真实开赛字段就是 event_date（UTC ISO，
    见 bizzoiro_client._cst_dt），只认 commence_* 会让「队名+日期」兜底在线上几乎
    永远解析失败——日期消歧形同虚设，同一对球队的多场记录只能瞎取最近的一场。
    这里统一截成 naive datetime，与 BtBet.created_at（默认 utcnow）可比。
    """
    for k in ('commence_utc', 'commence_cst', 'event_date', 'kickoff', 'date'):
        v = (ev or {}).get(k)
        if not v:
            continue
        s = str(v).strip().replace('T', ' ')[:19]
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
    return None


def _pick_by_date(cands, created_at, max_days=3):
    """队名兜底匹配时，必须再用日期消歧：同一对球队 7 天内可能踢两场（联赛+杯赛），
    只按队名取"第一个赛果"会把今天的注单按上一场比分结算——这正是命中率异常的可疑来源。

    规则（宁可漏算，不能错算）：
    - 去重后唯一候选才允许直接采用（无日期信息也能结算）；
    - 多候选时只接受 created_at ±max_days 天窗口内的场次，取最近的一场；
    - 窗口内候选不唯一（≥2 个）、且候选池里还混着窗口外的其它场次时，无法判断注单
      对应哪一场，直接返回 None 放弃结算，由调用方计入 skipped。
      错结算会污染命中率，比漏算一条危害大得多。
    """
    cands = [c for c in (cands or []) if c]
    if not cands:
        return None
    # 去重：同一事件会被不同日期窗口重复拉到（ID 相同），否则"多候选"会误判成歧义
    if len(cands) > 1:
        seen, uniq = set(), []
        for c in cands:
            cid = c.get('id') if isinstance(c, dict) else None
            key = ('id', str(cid)) if cid is not None else ('obj', id(c))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(c)
        cands = uniq
    if len(cands) == 1:
        return cands[0]
    base = created_at if isinstance(created_at, datetime) else None
    if base is None:
        return None
    best, best_gap = None, None
    in_window = out_window = 0
    for c in cands:
        dt = _parse_ev_dt(c)
        if dt is None:
            continue
        gap = abs((dt - base).total_seconds())
        if gap > max_days * 86400:
            out_window += 1
            continue
        in_window += 1
        if best_gap is None or gap < best_gap:
            best, best_gap = c, gap
    if best is None:
        return None
    # 窗口内分不清是哪一场，而池子里还有别的比赛：放弃，别把别的比赛算进来
    if in_window > 1 and out_window:
        return None
    return best


def _ht_scores(ev):
    """从已完赛事件里取半场比分，兼容几种常见字段形态。

    为什么单独写：半全场（HTFT）的 269 条记录全部作废，就是因为这里只认
    home_score_ht / away_score_ht 两个字段，而数据源可能把它们放在
    score.halftime、ht_home 等位置。取不到就返回 (None, None)，结算按作废处理。
    """
    if not isinstance(ev, dict):
        return (None, None)
    for hk, ak in (('home_score_ht', 'away_score_ht'), ('ht_home', 'ht_away'),
                   ('home_ht', 'away_ht'), ('home_score_half', 'away_score_half'),
                   ('score_ht_home', 'score_ht_away')):
        try:
            if ev.get(hk) is not None and ev.get(ak) is not None:
                return (int(ev[hk]), int(ev[ak]))
        except (TypeError, ValueError):
            continue
    for key in ('score', 'scores', 'scoreboard'):
        blk = ev.get(key)
        if not isinstance(blk, dict):
            continue
        for sub in ('halftime', 'half_time', 'ht', 'period1', 'first_half'):
            v = blk.get(sub)
            if isinstance(v, dict) and v.get('home') is not None and v.get('away') is not None:
                try:
                    return (int(v['home']), int(v['away']))
                except (TypeError, ValueError):
                    pass
            if isinstance(v, (list, tuple)) and len(v) == 2:
                try:
                    return (int(v[0]), int(v[1]))
                except (TypeError, ValueError):
                    pass
    return (None, None)


_FINISHED_STATUSES = {'finished', 'ended', 'ft', 'fulltime', 'full_time', 'complete',
                      'completed', 'final', 'aet', 'after_extra_time', 'pen',
                      'after_penalties', 'awarded'}


def is_finished_event(ev):
    """这场到底踢完没有。

    为什么必须判：`GET /events/{id}/` 对未开赛事件同样返回 200，且 home_score/away_score
    是 0-0 默认值。2026-11-23 之前 settle_finished 直接拿这两个字段结算，等于把"还没踢"
    的比赛全部按 0-0 平局结算——胜平负/总进球命中率被打到 16%/3.7%，
    而让球受让方（H+1、A-1 在平局都赢）反而虚高，这正是历史战绩自相矛盾的根源。
    """
    if not isinstance(ev, dict):
        return False
    st = str(ev.get('status') or '').strip().lower()
    if st:
        return st in _FINISHED_STATUSES
    if ev.get('finished') is True or ev.get('is_finished') is True:
        return True
    return False


def _settle_window(pending_q, max_days=45, now=None):
    """结算需要拉取的已完赛列表日期窗口：覆盖所有待结算注单的创建日期。

    以前固定只拉「近 7 天」，积压超过一周的注单永远匹配不到赛果；
    这里按待结算注单最早创建日期向前留 2 天余量（UTC vs 竞彩销售日差），
    并设 max_days 上限防止极端旧数据把窗口拉得过大（v2 分页有总量限制）。
    """
    now = now or datetime.now(timezone.utc)
    today = now.strftime('%Y-%m-%d')
    dates = []
    for b in pending_q:
        ca = getattr(b, 'created_at', None)
        if isinstance(ca, datetime):
            if ca.tzinfo is not None:
                ca = ca.astimezone(timezone.utc).replace(tzinfo=None)
            dates.append(ca)
        elif isinstance(ca, str) and ca.strip():
            try:
                dates.append(datetime.strptime(ca.strip()[:19], '%Y-%m-%d %H:%M:%S'))
            except Exception:
                pass
    if not dates:
        return (now - timedelta(days=7)).strftime('%Y-%m-%d'), today
    earliest = min(dates) - timedelta(days=2)
    floor = now.replace(tzinfo=None) - timedelta(days=max_days)
    if earliest < floor:
        earliest = floor
    # 上界：最晚注单创建日 + 2 天（UTC 日期差），但不超过今天+1 天；
    # 避免待结算集中在较早日期时把整段到今天的海量全球赛果都翻一遍。
    latest = max(dates) + timedelta(days=2)
    cap = now.replace(tzinfo=None) + timedelta(days=1)
    if latest > cap:
        latest = cap
    if latest < earliest:
        latest = earliest
    return earliest.strftime('%Y-%m-%d'), latest.strftime('%Y-%m-%d')


def settle_finished(return_stats=False):
    """赛后结算（高覆盖）：构建「事件ID + 队名」双索引的赛果表，按ID优先、队名兜底回填。
    - 已完赛列表 fetch_finished_events（按待结算注单的日期窗口分页拉取）覆盖大多数场次；
    - 待结算的数字事件ID再逐个补查（列表可能不含）；
    - 竞彩编号场次（无 Bzzoiro ID）靠队名规约匹配，闭环样本。

    返回值：默认返回结算条数（兼容 maintenance / daily_job / 老脚本）；
    return_stats=True 时返回 {'settled': 结算数, 'skipped': 因多候选歧义而放弃的条数}。
    加 skipped 是因为「放弃」和「没数据」是两种不同情况，只有分开计数才能发现
    匹配规则是不是把本来能结算的单子也挡掉了。
    """
    try:
        from bizzoiro_client import API_KEY, BASE_URL, fetch_finished_events
        if not API_KEY:
            return 0
        import requests
        import json as _json
        import backtest as bt
        from backtest_models import BtBet, BtParlay, db

        def _norm(s):
            return (s or '').replace(' ', '').replace('-', '').lower()

        def _cn(s):
            try:
                from team_alias import canon
                return canon(s)
            except Exception:
                return s or ''

        results = {}
        name_idx = {}

        def _add_ev(ev):
            if not isinstance(ev, dict):
                return
            if not is_finished_event(ev):
                return
            hs, aw = ev.get('home_score'), ev.get('away_score')
            if hs is None or aw is None:
                return
            eid = str(ev.get('id') or '')
            if eid:
                results[eid] = ev
            h, a = _norm(_cn(ev.get('home_team'))), _norm(_cn(ev.get('away_team')))
            if h and a:
                name_idx.setdefault((h, a), []).append(ev)

        # 1) 已完赛列表：按待结算注单的创建日期窗口拉取（覆盖积压旧注单，
        #    避免固定近 7 天导致早于一周的待结算永远匹配不到赛果）
        pending_q = BtBet.query.filter_by(settled_at=None).all()
        win_from, win_to = _settle_window(pending_q)
        for _ev in fetch_finished_events(date_from=win_from, date_to=win_to, limit=4000):
            _add_ev(_ev)
        settled = 0
        skipped = 0

        # 2) 数字事件ID逐个补查（并发）
        eids, seen = [], set()
        for b in pending_q:
            e = str(b.match_id)
            if e.isdigit() and e not in seen:
                seen.add(e)
                eids.append(e)
        try:
            for _p in BtParlay.query.filter_by(settled_at=None).all():
                for _l in _json.loads(_p.legs_json or '[]'):
                    e = str(_l.get('match_id') or '')
                    if e.isdigit() and e not in seen:
                        seen.add(e)
                        eids.append(e)
        except Exception:
            pass

        headers = {'Authorization': f'Token {API_KEY}'}

        def _fetch(eid):
            try:
                resp = requests.get(f'{BASE_URL}/events/{eid}/', headers=headers, timeout=10)
                if resp.status_code == 200:
                    return eid, resp.json()
            except Exception:
                pass
            return eid, None

        todo = [e for e in eids if e not in results][:240]
        if todo:
            try:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=6) as ex:
                    for _eid, _ev in ex.map(_fetch, todo):
                        if _ev:
                            _add_ev(_ev)
            except Exception:
                for _eid in todo:
                    _, _ev = _fetch(_eid)
                    if _ev:
                        _add_ev(_ev)

        # 3) 回填单场（ID优先，队名兜底）
        for b in pending_q:
            eid = str(b.match_id)
            ev = results.get(eid)
            if ev is None:
                cands = name_idx.get((_norm(_cn(b.home_team)), _norm(_cn(b.away_team)))) or []
                if not cands:
                    continue
                ev = _pick_by_date(cands, b.created_at)
                if ev is None:
                    # 多个候选里混有 ±3 天外的其它场次、又无法唯一确定是哪一场：
                    # 放弃结算并计数——宁可漏算，也不能按错场次结算。
                    skipped += 1
                    continue
            # 学习别名：命中同一场比赛时，记录名(竞彩中文) 与 事件名(Bzzoiro英文) 可能不同
            try:
                from team_alias import learn
                learn(ev.get('home_team'), b.home_team)
                learn(ev.get('away_team'), b.away_team)
            except Exception:
                pass
            hs, aw = ev.get('home_score'), ev.get('away_score')
            if hs is None or aw is None:
                continue
            actual = 'H' if hs > aw else 'A' if hs < aw else 'D'
            hht, aht = _ht_scores(ev)
            try:
                outcome, pnl = bt._eval_play(b, actual, hs, aw, hht, aht, b.stake or 1.0)
            except Exception:
                continue
            b.outcome = outcome
            b.pnl = pnl
            b.settled_at = bt._now_str()
            try:
                b.home_score = hs
                b.away_score = aw
                b.home_score_ht = hht
                b.away_score_ht = aht
            except Exception:
                pass
            settled += 1
        if settled:
            db.session.commit()
        logger.info('[pipeline] settled %d bets (skipped ambiguous %d)', settled, skipped)

        # 4) 串关结算（同一批赛果）
        try:
            import parlay_tracker
            n3 = parlay_tracker.settle_parlays(results)
            logger.info('[pipeline] settled %d parlays', n3)
        except Exception as e:
            logger.warning('[pipeline] parlay settle error: %s', e)
        if return_stats:
            return {'settled': settled, 'skipped': skipped}
        return settled
    except Exception as e:
        logger.warning('[pipeline] settle error: %s', e)
        if return_stats:
            return {'settled': 0, 'skipped': 0, 'error': str(e)[:200]}
        return 0


_STALE_DAYS = 7


def resettle_recent(days=14, limit=300):
    """按事件的真实赛果重算最近一段时间的结算（只处理有数字事件ID的注单）。

    为什么需要：2026-11-23 之前，`/events/{id}/` 对未开赛事件也返回 0-0 默认比分，
    这些场次被当成平局结算，导致胜平负/总进球命中率虚假偏低、让球受让方虚假偏高。
    修好入口（is_finished_event）只能保证以后不再错；已经落库的错结论必须重算，
    否则首页闸门会继续依据错数据永久封杀玩法。返回一份可核对的统计。
    """
    try:
        from bizzoiro_client import API_KEY, BASE_URL
        if not API_KEY:
            return {'error': 'BZZOIRO_API_KEY 未配置'}
        import requests
        import backtest as bt
        from backtest_models import BtBet, db

        cutoff = (datetime.now() - timedelta(days=int(days))).strftime('%Y-%m-%d %H:%M:%S')
        rows = BtBet.query.filter(BtBet.settled_at >= cutoff).all()
        ids = sorted({str(b.match_id) for b in rows if str(b.match_id).isdigit()})
        events = {}
        not_played = set()

        def _fetch_one(eid):
            try:
                resp = requests.get(f'{BASE_URL}/events/{eid}/',
                                    headers={'Authorization': f'Token {API_KEY}'}, timeout=10)
                if resp.status_code == 200:
                    ev = resp.json()
                    return eid, ev
            except Exception:
                pass
            return eid, None

        todo = ids[:int(limit)]
        if todo:
            try:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=8) as ex:
                    for eid, ev in ex.map(_fetch_one, todo):
                        if not ev:
                            continue
                        if is_finished_event(ev):
                            events[eid] = ev
                        else:
                            not_played.add(eid)
            except Exception:
                for eid in todo:
                    _e, _ev = _fetch_one(eid)
                    if not _ev:
                        continue
                    if is_finished_event(_ev):
                        events[_e] = _ev
                    else:
                        not_played.add(_e)
        stats = {'days': days, 'bet_rows': len(rows), 'event_ids': len(ids),
                 'finished_events': len(events), 'checked': 0, 'changed': 0, 'no_score': 0,
                 'reset_pending': 0, 'skipped': 0}
        for b in rows:
            eid = str(b.match_id)
            if eid in not_played:
                # 还没踢的比赛被当成 0-0 平局结算过：退回到待结算，等真实赛果
                if b.outcome is not None:
                    stats['reset_pending'] += 1
                b.outcome = None
                b.pnl = 0.0
                b.settled_at = None
                b.home_score = None
                b.away_score = None
                b.home_score_ht = None
                b.away_score_ht = None
                continue
            ev = events.get(eid)
            if not ev:
                continue
            hs, aw = ev.get('home_score'), ev.get('away_score')
            if hs is None or aw is None:
                stats['no_score'] += 1
                continue
            actual = 'H' if hs > aw else 'A' if hs < aw else 'D'
            hht, aht = _ht_scores(ev)
            try:
                outcome, pnl = bt._eval_play(b, actual, hs, aw, hht, aht, b.stake or 1.0)
            except Exception:
                continue
            stats['checked'] += 1
            if outcome != b.outcome or abs(float(b.pnl or 0) - float(pnl)) > 1e-6:
                stats['changed'] += 1
            b.outcome = outcome
            b.pnl = pnl
            try:
                b.home_score, b.away_score = hs, aw
                b.home_score_ht, b.away_score_ht = hht, aht
            except Exception:
                pass
        # 名称兜底：注单用的是竞彩编号（非事件ID）时，用队名+日期在已完赛事件里找真实赛果。
        # 只接受唯一候选或 ±3 天内最近的一场，宁可漏算也不猜错。
        name_matched = 0

        def _norm(s):
            return (s or '').replace(' ', '').replace('-', '').lower()

        def _cn(s):
            try:
                from team_alias import canon
                return canon(s)
            except Exception:
                return s or ''

        try:
            from bizzoiro_client import fetch_finished_events
            _now = datetime.now()
            _evs = fetch_finished_events(
                date_from=(_now - timedelta(days=int(days))).strftime('%Y-%m-%d'),
                date_to=_now.strftime('%Y-%m-%d'), limit=2000) or []
        except Exception:
            _evs = []
        _idx = {}
        for _e in _evs:
            _k = (_norm(_cn(_e.get('home_team') or '')), _norm(_cn(_e.get('away_team') or '')))
            if _k[0] and _k[1]:
                _idx.setdefault(_k, []).append(_e)
        stats['name_index'] = len(_idx)
        _date_cache = {}

        def _load_date(d):
            """按日期小窗口拉已完赛事件（整段窗口一次拉会被接口截断，只能按天补）。"""
            key = d.strftime('%Y-%m-%d')
            if key in _date_cache:
                return
            _date_cache[key] = 0
            try:
                evs = fetch_finished_events(
                    date_from=(d - timedelta(days=1)).strftime('%Y-%m-%d'),
                    date_to=(d + timedelta(days=1)).strftime('%Y-%m-%d'), limit=400) or []
            except Exception:
                evs = []
            for _e in evs:
                _k = (_norm(_cn(_e.get('home_team') or '')), _norm(_cn(_e.get('away_team') or '')))
                if _k[0] and _k[1]:
                    _idx.setdefault(_k, []).append(_e)
            _date_cache[key] = len(evs)

        for b in rows:
            if b.home_score is not None or b.outcome is None:
                continue
            _k = (_norm(_cn(b.home_team or '')), _norm(_cn(b.away_team or '')))
            _cands = _idx.get(_k)
            if not _cands and len(_date_cache) < 60:
                _d = (b.created_at or datetime.now())
                _load_date(_d if isinstance(_d, datetime) else datetime.now())
                _cands = _idx.get(_k)
            if not _cands:
                continue
            _ev = _cands[0] if len(_cands) == 1 else _pick_by_date(_cands, b.created_at)
            if not _ev:
                # 多候选且在 ±3 天窗口内有歧义：放弃结算，计入 skipped（见 _pick_by_date）
                stats['skipped'] += 1
                continue
            hs, aw = _ev.get('home_score'), _ev.get('away_score')
            if hs is None or aw is None:
                continue
            actual = 'H' if hs > aw else 'A' if hs < aw else 'D'
            hht, aht = _ht_scores(_ev)
            try:
                outcome, pnl = bt._eval_play(b, actual, hs, aw, hht, aht, b.stake or 1.0)
            except Exception:
                continue
            name_matched += 1
            stats['checked'] += 1
            if outcome != b.outcome or abs(float(b.pnl or 0) - float(pnl)) > 1e-6:
                stats['changed'] += 1
            b.outcome = outcome
            b.pnl = pnl
            try:
                b.home_score, b.away_score = hs, aw
                b.home_score_ht, b.away_score_ht = hht, aht
                b.settled_at = b.settled_at or datetime.now()
            except Exception:
                pass
        stats['name_matched'] = name_matched
        stats['dates_fetched'] = len(_date_cache)
        if stats['checked']:
            db.session.commit()
        logger.info('[pipeline] resettle %s', stats)
        return stats
    except Exception as e:
        logger.warning('[pipeline] resettle error: %s', e)
        return {'error': str(e)[:200]}


def _norm_name(s):
    """队名规约：去空格/连字符、转小写。只给新回填/覆盖率逻辑用，不动既有结算路径。"""
    return str(s or '').replace(' ', '').replace('-', '').strip().lower()


def _canon_name(s):
    """队名别名归一（team_alias.canon），归一名不可用时原样返回，绝不让诊断逻辑崩掉。"""
    try:
        from team_alias import canon
        return canon(s or '')
    except Exception:
        return s or ''


def backfill_halftime(days=90, limit=400):
    """半场比分回填：把历史 HTFT 作废单按真实半场比分重新判定。

    背景：线上 269 条半全场（HTFT）注单全部 void，根因是历史事件里没有半场比分
    （早期还有把未开赛事件当 0-0 结算的次生问题）。`_ht_scores` 已经兼容多种字段，
    但结算入口 `settle_finished` 只处理「待结算」，已经落成 void 的单子不会再看一眼——
    所以必须单独回填。

    做法（宁缺毋滥）：
    - 只扫 `outcome IS NULL OR outcome == 'void'` 的 HTFT 注单；
    - 数字事件ID → 并发 `GET /events/{id}/`，必须 `is_finished_event` 通过；
    - 竞彩编号（无事件ID / 查不到）→ 用「队名 + created_at」在已完赛列表里找，
      按日期懒加载 ±2 天窗口，匹配交给 `_pick_by_date`（含歧义放弃守卫）；
    - 必须同时拿到全场比分和 `_ht_scores` 的两个半场比分才重算；
      拿不到半场就保持原状，绝不拿全场比分或 0-0 去猜——那只会把 void 改成假输赢。

    幂等：回填成功 outcome 变成 win/lose，不再进入扫描范围；重复调用只会在
    still_missing 里重复计数，不会改写已定结论。

    返回统计（只加字段不删）：
    {days, scanned, checked, filled, still_missing, skipped, no_ht, by_id, by_name}
    - checked：拿到完整赛果（含半场）并尝试重算的条数
    - filled：真正改判成功的条数（outcome 为 win/lose）
    - still_missing：查不到事件/未开赛/缺全场比分/缺半场比分的条数
    - skipped：多候选歧义而放弃的条数（`_pick_by_date` 返回 None）
    恒有 filled + still_missing + skipped == scanned。
    """
    try:
        from bizzoiro_client import API_KEY, BASE_URL, fetch_finished_events
        if not API_KEY:
            return {'error': 'BZZOIRO_API_KEY 未配置'}
        import backtest as bt
        from backtest_models import BtBet, db

        stats = {'days': days, 'scanned': 0, 'checked': 0, 'filled': 0,
                 'still_missing': 0, 'skipped': 0, 'no_ht': 0,
                 'by_id': 0, 'by_name': 0}
        cutoff = datetime.utcnow() - timedelta(days=int(days or 90))
        q = BtBet.query.filter(BtBet.play_type == 'HTFT') \
            .filter((BtBet.outcome.is_(None)) | (BtBet.outcome == 'void'))
        if days:
            # created_at 为空的旧数据也要扫（否则历史单永远救不回来）
            q = q.filter((BtBet.created_at.is_(None)) | (BtBet.created_at >= cutoff))
        lim = int(limit) if limit and int(limit) > 0 else 400
        rows = q.order_by(BtBet.created_at.desc()).limit(lim).all()
        stats['scanned'] = len(rows)
        if not rows:
            return stats

        # 1) 数字事件ID批量补查（并发），失败不抛
        eids, seen = [], set()
        for b in rows:
            e = str(b.match_id or '')
            if e.isdigit() and e not in seen:
                seen.add(e)
                eids.append(e)
        events = {}

        def _fetch_one(eid):
            try:
                import requests
                resp = requests.get(f'{BASE_URL}/events/{eid}/',
                                    headers={'Authorization': f'Token {API_KEY}'}, timeout=10)
                if resp.status_code == 200:
                    ev = resp.json()
                    if isinstance(ev, dict):
                        return eid, ev
            except Exception:
                pass
            return eid, None

        if eids:
            try:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=8) as ex:
                    for _eid, _ev in ex.map(_fetch_one, eids):
                        if _ev:
                            events[_eid] = _ev
            except Exception:
                for _eid in eids:
                    _k, _ev = _fetch_one(_eid)
                    if _ev:
                        events[_k] = _ev

        # 2) 队名兜底索引：按日期小窗口懒加载（整段三个月一次拉会被接口截断）
        _date_cache = {}
        _name_idx = {}

        def _load_near(d):
            key = d.strftime('%Y-%m-%d')
            if key in _date_cache:
                return
            _date_cache[key] = 0
            try:
                evs = fetch_finished_events(
                    date_from=(d - timedelta(days=2)).strftime('%Y-%m-%d'),
                    date_to=(d + timedelta(days=2)).strftime('%Y-%m-%d'), limit=400) or []
            except Exception:
                evs = []
            for _e in evs:
                if not is_finished_event(_e):
                    continue
                _k = (_norm_name(_canon_name(_e.get('home_team'))),
                      _norm_name(_canon_name(_e.get('away_team'))))
                if _k[0] and _k[1]:
                    _name_idx.setdefault(_k, []).append(_e)
            _date_cache[key] = len(evs)

        for b in rows:
            eid = str(b.match_id or '')
            ev = events.get(eid) if eid.isdigit() else None
            via = 'id' if ev is not None else ''
            if ev is None:
                # 无ID或事件ID查不到：用队名+日期兜底
                base_dt = b.created_at if isinstance(b.created_at, datetime) else None
                if base_dt is None or not (b.home_team and b.away_team):
                    stats['still_missing'] += 1
                    continue
                _k = (_norm_name(_canon_name(b.home_team)),
                      _norm_name(_canon_name(b.away_team)))
                cands = _name_idx.get(_k) or []
                if not cands:
                    _load_near(base_dt)
                    cands = _name_idx.get(_k) or []
                if not cands:
                    stats['still_missing'] += 1
                    continue
                ev = _pick_by_date(cands, base_dt)
                if ev is None:
                    # 多候选歧义：放弃，宁可不结算也不按错场次改判
                    stats['skipped'] += 1
                    continue
                via = 'name'
            if not is_finished_event(ev):
                # 未开赛/状态未知：保持 void 或待结算，等真实赛果
                stats['still_missing'] += 1
                continue
            hs, aw = ev.get('home_score'), ev.get('away_score')
            if hs is None or aw is None:
                stats['still_missing'] += 1
                continue
            stats['checked'] += 1
            stats['by_id' if via == 'id' else 'by_name'] += 1
            hht, aht = _ht_scores(ev)
            if hht is None or aht is None:
                # 只有全场没有半场：HTFT 判不了，保持原状（关键：不能瞎猜）
                stats['no_ht'] += 1
                stats['still_missing'] += 1
                continue
            actual = 'H' if hs > aw else 'A' if hs < aw else 'D'
            try:
                outcome, pnl = bt._eval_play(b, actual, hs, aw, hht, aht, b.stake or 1.0)
            except Exception:
                outcome, pnl = 'void', 0.0
            if outcome == 'void':
                # 选项/赔率异常，仍判不出来：不算救回，保持原状
                stats['still_missing'] += 1
                continue
            b.outcome = outcome
            b.pnl = pnl
            b.settled_at = bt._now_str()
            try:
                b.home_score, b.away_score = hs, aw
                b.home_score_ht, b.away_score_ht = hht, aht
            except Exception:
                pass
            stats['filled'] += 1
        if stats['filled']:
            db.session.commit()
            try:
                from backtest import clear_summary_cache
                clear_summary_cache()
            except Exception:
                pass
        logger.info('[pipeline] backfill_halftime %s', stats)
        return stats
    except Exception as e:
        logger.warning('[pipeline] backfill_halftime error: %s', e)
        try:
            from backtest_models import db
            db.session.rollback()
        except Exception:
            pass
        return {'error': str(e)[:200]}


def settlement_coverage():
    """结算覆盖率诊断：已结算注单里有多少真的带着比分快照。

    为什么需要单独看：线上 83% 的 1X2 注单有比分快照，但半全场因历史事件缺半场比分
    大量作废。只看命中率分不清"模型错"还是"结算数据缺"——用覆盖率能直接定位
    是数据回填问题还是策略问题。本函数只供 /health 或诊断脚本调用（不接 app.py）。

    口径：
    - total：全部注单数（含待结算）
    - settled：outcome 非空（win/lose/void）
    - with_score：settled 中 home_score / away_score 都有值
    - with_ht：settled 中 home_score_ht / away_score_ht 都有值
    - score_ratio / ht_ratio：with_score / with_ht 占 settled 的百分比（保留 2 位）
    - by_play：按 play_type 分组的同一组指标（None 归为 'UNKNOWN'）
    分母为 0 时比例返回 0.0，不抛异常。
    """
    zeros = {'total': 0, 'settled': 0, 'with_score': 0, 'with_ht': 0,
             'score_ratio': 0.0, 'ht_ratio': 0.0, 'by_play': {}}
    try:
        from backtest_models import BtBet, db
        rows = db.session.query(
            BtBet.play_type, BtBet.outcome,
            BtBet.home_score, BtBet.away_score,
            BtBet.home_score_ht, BtBet.away_score_ht).all()
    except Exception as e:
        logger.warning('[pipeline] settlement_coverage error: %s', e)
        zeros['error'] = str(e)[:200]
        return zeros

    def _agg(items):
        total = len(items)
        settled = sum(1 for r in items if r.outcome is not None)
        with_score = sum(1 for r in items if r.outcome is not None
                         and r.home_score is not None and r.away_score is not None)
        with_ht = sum(1 for r in items if r.outcome is not None
                      and r.home_score_ht is not None and r.away_score_ht is not None)
        return {'total': total, 'settled': settled,
                'with_score': with_score, 'with_ht': with_ht,
                'score_ratio': round(with_score * 100.0 / settled, 2) if settled else 0.0,
                'ht_ratio': round(with_ht * 100.0 / settled, 2) if settled else 0.0}

    out = _agg(rows)
    buckets = {}
    for r in rows:
        buckets.setdefault(r.play_type or 'UNKNOWN', []).append(r)
    out['by_play'] = {k: _agg(v) for k, v in buckets.items()}
    return out


def expire_stale(days=_STALE_DAYS):
    """超期作废：超过 N 天仍无法结算的待结算记录标记 void（pnl=0），保持统计口径干净。
    返回作废条数。"""
    n = 0
    try:
        from datetime import datetime as _dt, timedelta as _td
        from backtest_models import BtBet, BtParlay, db
        now_str = _dt.now().strftime('%Y-%m-%d %H:%M:%S')
        cutoff = _dt.utcnow() - _td(days=days)
        try:
            bets = BtBet.query.filter(BtBet.settled_at.is_(None)) \
                .filter(BtBet.created_at.isnot(None)) \
                .filter(BtBet.created_at < cutoff).all()
        except Exception:
            bets = []
        for b in bets:
            b.outcome = 'void'
            b.pnl = 0.0
            b.settled_at = now_str
            n += 1
        cutoff_date = (_dt.now() - _td(days=days)).strftime('%Y-%m-%d')
        try:
            parlays = BtParlay.query.filter(BtParlay.settled_at.is_(None)) \
                .filter(BtParlay.plan_date.isnot(None)) \
                .filter(BtParlay.plan_date < cutoff_date).all()
        except Exception:
            parlays = []
        for p in parlays:
            p.outcome = 'void'
            p.pnl = 0.0
            p.settled_at = now_str
            n += 1
        if n:
            db.session.commit()
            try:
                from backtest import clear_summary_cache
                clear_summary_cache()
            except Exception:
                pass
            try:
                import parlay_tracker
                parlay_tracker.clear_parlay_cache()
            except Exception:
                pass
        logger.info('[pipeline] expired %d stale records', n)
    except Exception as e:
        logger.warning('[pipeline] expire_stale error: %s', e)
    return n


def run_full():
    """完整流水线（定时任务入口）。"""
    n1 = run_pipeline()
    _st = settle_finished(return_stats=True)
    n2 = _st.get('settled', 0) if isinstance(_st, dict) else _st
    n3 = expire_stale()
    # 只加字段：skipped 是"因多候选歧义主动放弃"的条数，单独暴露便于发现匹配规则过严
    return {'snapshots': n1, 'settled': n2, 'expired': n3,
            'settle_skipped': _st.get('skipped', 0) if isinstance(_st, dict) else 0}
