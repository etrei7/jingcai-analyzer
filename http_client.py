"""统一 HTTP 封装：超时、重试、指数退避、错误归一化。

为什么需要这一层：
  * 全仓 9 处 `requests.get` 各有各的超时，没有一处重试。第三方接口偶发
    502/超时就会让整条链路（富化/结算/赔率）静默失败，而且失败原因散落在
    各处的 `except: pass` 里，线上只能看到"富化 0 场"这种结果，看不到原因。
  * 重试必须只重试"值得重试"的：网络异常、408/425/429/5xx。4xx（401/403/404）
    重试只会放大问题，直接失败更快暴露配置错误。

设计取舍：
  * `module` 参数允许调用方传入自己的 requests 替身（测试里 monkeypatch 的是
    模块级 `requests`），这样统一封装和现有离线测试可以共存。
  * 不建全局 Session：PA 是 fork 起 worker，模块级共享状态（连接池/锁）
    在 fork 后容易变成"父进程的锁被继承"，这个坑本仓库已经踩过一次
    （bizzoiro_client 的 threading.Lock 死锁）。HTTP 封装保持无状态。
"""
import logging
import random
import time

import requests

DEFAULT_TIMEOUT = 8.0
DEFAULT_RETRIES = 2          # 首次 + 2 次重试 = 最多 3 次
DEFAULT_BACKOFF = 0.6

# 只重试"对面可能自己会好"的状态
RETRY_STATUS = frozenset((408, 425, 429, 500, 502, 503, 504))


class HttpError(Exception):
    """统一错误：携带状态码与尝试次数，便于上层日志区分"配置错"和"对面抖"。"""

    def __init__(self, message, status=None, url='', attempts=0):
        super().__init__(message)
        self.status = status
        self.url = url
        self.attempts = attempts

    @property
    def is_client_error(self):
        return self.status is not None and 400 <= int(self.status) < 500


def _sleep_for(attempt, backoff):
    # 加抖动，避免多线程同时重试把对面打死
    time.sleep(backoff * (2 ** attempt) + random.uniform(0, 0.15))


def get(url, params=None, headers=None, timeout=DEFAULT_TIMEOUT,
        retries=DEFAULT_RETRIES, backoff=DEFAULT_BACKOFF, module=None,
        allow_404=False):
    """带重试的 GET，返回 requests.Response。

    module: 传调用方模块里的 `requests`，便于测试替换；默认用本模块的。
    allow_404: 允许 404 直接返回（批量接口里"这个 ID 不存在"很常见，
               上层自己判断；不允许时 404 会抛 HttpError）。
    """
    mod = module or requests
    last_err = None
    attempts = 0
    for attempt in range(retries + 1):
        attempts = attempt + 1
        try:
            resp = mod.get(url, params=params, headers=headers, timeout=timeout)
        except Exception as e:                      # 网络层异常：可重试
            last_err = e
            if attempt < retries:
                logging.warning('[http] %s 第 %d 次失败：%s，重试',
                                url[:90], attempts, str(e)[:120])
                _sleep_for(attempt, backoff)
                continue
            raise HttpError('网络异常：%s' % str(e)[:160], url=url,
                            attempts=attempts) from e

        status = getattr(resp, 'status_code', 0) or 0
        if status < 300 or (allow_404 and status == 404):
            return resp
        if status in RETRY_STATUS and attempt < retries:
            logging.warning('[http] %s 返回 %s，重试', url[:90], status)
            _sleep_for(attempt, backoff)
            continue
        raise HttpError('HTTP %s' % status, status=status, url=url, attempts=attempts)
    # 理论不可达
    raise HttpError('请求失败：%s' % str(last_err)[:160], url=url, attempts=attempts)


def get_json(url, params=None, headers=None, timeout=DEFAULT_TIMEOUT,
             retries=DEFAULT_RETRIES, backoff=DEFAULT_BACKOFF, module=None,
             allow_404=False, default=None):
    """GET 并解析 JSON。解析失败时返回 default（默认 None），不抛异常——
    调用方基本都是"拿不到就降级"，让它们不必各自写 try/except。"""
    try:
        resp = get(url, params=params, headers=headers, timeout=timeout,
                   retries=retries, backoff=backoff, module=module,
                   allow_404=allow_404)
    except HttpError as e:
        logging.warning('[http] get_json 放弃 %s：%s', url[:90], e)
        return default
    try:
        return resp.json()
    except Exception:
        logging.warning('[http] %s 返回非 JSON', url[:90])
        return default
