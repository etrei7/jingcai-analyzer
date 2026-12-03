"""请求驱动的轻量维护（给没有 Scheduled Tasks 的免费版 PythonAnywhere 用）。

背景：免费版 PA 的 web worker 会被卸载，进程内 APScheduler 会随之停摆；
而免费账户又没有 Scheduled Tasks 功能（API 直接返回
`{"detail": "Scheduled tasks are not available on free accounts"}`）。
折中方案：只要有人访问首页或 /api/data，且距上次维护超过 MAINT_INTERVAL_HOURS
小时，就在后台线程里补跑一次「结算已完赛 + 刷新资讯」。这样既不需要付费任务，
也不依赖 worker 常驻；没人访问时也没有人需要新数据。
"""
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_INTERVAL_HOURS = float(os.environ.get('MAINT_INTERVAL_HOURS', '6') or 0)
_ENABLED = str(os.environ.get('MAINT_ENABLED', '1')).lower() not in ('0', 'false', 'no', 'off')

_LOCK = threading.Lock()
_STATE = {'ts': 0.0, 'running': False}


def status():
    return {
        'enabled': _ENABLED,
        'interval_hours': _INTERVAL_HOURS,
        'running': _STATE['running'],
        'last_run': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_STATE['ts'])) if _STATE['ts'] else None,
    }


_FLAG_NAME = 'RESETTLE'


def _log(msg):
    """维护日志：写 instance/maint.log，方便在 PA 上排查（不依赖 webapp 日志）。"""
    try:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, 'maint.log'), 'a', encoding='utf-8') as fh:
            fh.write(time.strftime('%Y-%m-%d %H:%M:%S ') + str(msg) + '\n')
    except Exception:
        pass


def _flag_path(app):
    return os.path.join(app.instance_path, _FLAG_NAME)


def _consume_resettle(app):
    """如果 instance/RESETTLE 存在，按其内容的天数重算历史结算，然后删掉标记。

    为什么用文件标记：重算必须跑在有 BZZOIRO_API_KEY 的 webapp 进程里，而控制台
    （PA console）的 env 是另一套、没有这个 key。用共享文件系统传信号最省事，
    也避免为一次性维护开一个公网可写的接口。
    """
    path = _flag_path(app)
    _log('maint: instance_path=%s flag=%s exists=%s' % (app.instance_path, path, os.path.exists(path)))
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            days = int((fh.read() or '14').strip() or 14)
    except Exception:
        days = 14
    try:
        os.remove(path)
    except Exception:
        pass
    try:
        from data_pipeline import resettle_recent
        stats = resettle_recent(days=days)
        logger.info('[维护] 重算历史结算: %s', stats)
        try:
            import json
            with open(os.path.join(app.instance_path, 'resettle_report.json'), 'w', encoding='utf-8') as fh:
                json.dump({'days': days, 'stats': stats}, fh, ensure_ascii=False)
        except Exception:
            pass
        return stats
    except Exception as exc:
        logger.exception('[维护] 重算历史结算失败')
        _log('resettle error: %r' % (exc,))
        try:
            import json
            with open(os.path.join(app.instance_path, 'resettle_report.json'), 'w', encoding='utf-8') as fh:
                json.dump({'days': days, 'stats': {'error': repr(exc)}}, fh, ensure_ascii=False)
        except Exception:
            pass
        return None
    except Exception as e:
        logger.warning('[维护] 重算失败: %s', e)
        return {'error': str(e)[:200]}


_MODEL_FLAG = 'MODEL_REFRESH'
_MODEL_EVAL_FLAG = 'MODEL_EVAL'
_MODEL_WF_FLAG = 'MODEL_WF'
_MODEL_CALIB_FLAG = 'MODEL_CALIB'


def _consume_model_wf(app):
    """instance/MODEL_WF 存在时做滚动起点（walk-forward）验证，写 instance/model_wf.json。

    单次切分只能说明"那一段赢了"，滚动验证才能说明"每段都赢"。
    """
    path = os.path.join(app.instance_path, _MODEL_WF_FLAG)
    if not os.path.exists(path):
        return None
    try:
        os.remove(path)
    except Exception:
        pass
    try:
        import json as _json
        import model_core
        cur = model_core.load_params(app.instance_path) or {}
        records = model_core.build_dataset(days=150)
        stats = model_core.walk_forward_eval(
            records, folds=4,
            reg=cur.get('reg'), league_effects=cur.get('league_effects'))
        logger.info('[维护] 滚动验证: %s', stats)
        _log('model wf: %s' % (stats,))
        with open(os.path.join(app.instance_path, 'model_wf.json'), 'w', encoding='utf-8') as fh:
            _json.dump(stats, fh, ensure_ascii=False)
        return stats
    except Exception as exc:
        logger.exception('[维护] 滚动验证失败')
        _log('model wf error: %r' % (exc,))
        return None


def _consume_model_eval(app):
    """instance/MODEL_EVAL 存在时做一次时间切分验证，写 instance/model_eval.json。"""
    path = os.path.join(app.instance_path, _MODEL_EVAL_FLAG)
    if not os.path.exists(path):
        return None
    try:
        os.remove(path)
    except Exception:
        pass
    try:
        import json as _json
        import model_core
        records = model_core.build_dataset(days=150)
        stats = model_core.holdout_eval(records)
        if stats.get('ok'):
            # 用 holdout 选出的超参重建线上参数，避免"验证一套、上线另一套"
            model_core.refresh(days=150, instance_path=app.instance_path,
                               reg=stats.get('best_reg'),
                               league_effects=stats.get('best_league_effects'))
        logger.info('[维护] 模型验证: %s', stats)
        _log('model eval: %s' % (stats,))
        with open(os.path.join(app.instance_path, 'model_eval.json'), 'w', encoding='utf-8') as fh:
            _json.dump(stats, fh, ensure_ascii=False)
        return stats
    except Exception as exc:
        logger.exception('[维护] 模型验证失败')
        _log('model eval error: %r' % (exc,))
        return None


def _consume_model_calib(app):
    """instance/MODEL_CALIB 存在时，用**线上这套参数**做一次样本外概率分档。

    与 MODEL_EVAL 的区别：EVAL 会重新拟合并扫超参（回答"这套思路行不行"），
    CALIB 只评估当前线上参数（回答"线上这套概率准不准、要不要校准"）。
    两者都要联网拉比分，所以同样只能跑在 webapp 进程里。
    """
    path = os.path.join(app.instance_path, _MODEL_CALIB_FLAG)
    if not os.path.exists(path):
        return None
    try:
        os.remove(path)
    except Exception:
        pass
    try:
        import json as _json
        import model_core
        params = model_core.load_params(app.instance_path)
        if not params:
            stats = {'ok': False, 'reason': '没有线上参数，先跑 MODEL_REFRESH'}
        else:
            records = model_core.build_dataset(days=180)
            stats = model_core.calibration_report(records, params=params)
            stats['params_trained_at'] = params.get('trained_at')
            stats['params_n_matches'] = params.get('n_matches')
        logger.info('[维护] 概率校准: %s', stats)
        _log('model calib: %s' % (stats,))
        with open(os.path.join(app.instance_path, 'model_calib.json'), 'w', encoding='utf-8') as fh:
            _json.dump(stats, fh, ensure_ascii=False)
        return stats
    except Exception as exc:
        logger.exception('[维护] 概率校准失败')
        _log('model calib error: %r' % (exc,))
        try:
            import json as _json
            with open(os.path.join(app.instance_path, 'model_calib.json'), 'w', encoding='utf-8') as fh:
                _json.dump({'ok': False, 'error': repr(exc)}, fh, ensure_ascii=False)
        except Exception:
            pass
        return None


def _consume_model_refresh(app):
    """instance/MODEL_REFRESH 存在时重建球队实力模型参数（需要 bzzoiro key）。

    和 RESETTLE 同一种做法：模型拟合要联网拉历史比分，而 console 的 env 没有 key，
    只能让 webapp 进程自己跑。
    """
    path = os.path.join(app.instance_path, _MODEL_FLAG)
    if not os.path.exists(path):
        return None
    try:
        os.remove(path)
    except Exception:
        pass
    try:
        import model_core
        stats = model_core.refresh(days=150, instance_path=app.instance_path)
        logger.info('[维护] 模型刷新: %s', stats)
        _log('model refresh: %s' % (stats,))
        try:
            import json as _json
            with open(os.path.join(app.instance_path, 'model_report.json'), 'w', encoding='utf-8') as fh:
                _json.dump(stats, fh, ensure_ascii=False)
        except Exception:
            pass
        return stats
    except Exception as exc:
        logger.exception('[维护] 模型刷新失败')
        _log('model refresh error: %r' % (exc,))
        try:
            import json as _json
            with open(os.path.join(app.instance_path, 'model_report.json'), 'w', encoding='utf-8') as fh:
                _json.dump({'ok': False, 'error': repr(exc)}, fh, ensure_ascii=False)
        except Exception:
            pass
        return None


def _work(app):
    try:
        with app.app_context():
            _consume_model_wf(app)
            _consume_model_eval(app)
            _consume_model_calib(app)
            _consume_model_refresh(app)
            _consume_resettle(app)
            from data_pipeline import settle_finished
            res = settle_finished()
            logger.info('[维护] 结算完成: %s', res)
    except Exception as e:
        logger.warning('[维护] 结算失败: %s', e)
    try:
        from news_ingest import refresh
        logger.info('[维护] 资讯刷新: %s', refresh())
    except Exception as e:
        logger.warning('[维护] 资讯刷新失败: %s', e)
    finally:
        _STATE['running'] = False
        _LOCK.release()


def maybe_run(app):
    """满足条件时启动一次后台维护；返回是否真的启动。"""
    forced = (os.path.exists(_flag_path(app))
              or os.path.exists(os.path.join(app.instance_path, _MODEL_FLAG))
              or os.path.exists(os.path.join(app.instance_path, _MODEL_EVAL_FLAG))
              or os.path.exists(os.path.join(app.instance_path, _MODEL_WF_FLAG))
              or os.path.exists(os.path.join(app.instance_path, _MODEL_CALIB_FLAG)))
    if not _ENABLED:
        return False
    if _INTERVAL_HOURS <= 0 and not forced:
        return False
    now = time.time()
    if not forced and now - _STATE['ts'] < _INTERVAL_HOURS * 3600:
        return False
    if not _LOCK.acquire(blocking=False):
        return False
    _STATE['ts'] = now
    _STATE['running'] = True
    try:
        threading.Thread(target=_work, args=(app,), daemon=True, name='lazy-maint').start()
        logger.info('[维护] 触发后台维护（间隔 %.1f 小时）', _INTERVAL_HOURS)
        return True
    except Exception as e:
        logger.warning('[维护] 线程启动失败: %s', e)
        _STATE['running'] = False
        _LOCK.release()
        return False
