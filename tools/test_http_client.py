"""http_client 单元测试：重试策略、错误归一化、替换 requests 的能力。

跑法（不需要 Flask）：
  python tools\\test_http_client.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import http_client as hc  # noqa: E402

CHECKS = []


def check(name, cond, detail=''):
    CHECKS.append((name, bool(cond), detail))


class FakeResp:
    def __init__(self, status, payload=None, text=''):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError('not json')
        return self._payload


class FakeMod:
    """按队列返回响应；None 表示抛网络异常。"""

    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = 0

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        item = self.queue.pop(0) if self.queue else None
        if item is None:
            raise RuntimeError('boom')
        return item


def main():
    # 1) 5xx 会重试，最终成功
    mod = FakeMod([FakeResp(502), FakeResp(503), FakeResp(200, {'ok': 1})])
    resp = hc.get('http://x', retries=2, backoff=0, module=mod)
    check('5xx 重试后成功', resp.status_code == 200 and mod.calls == 3, 'calls=%d' % mod.calls)

    # 2) 4xx 不重试（配置错误快速失败）
    mod = FakeMod([FakeResp(401)])
    try:
        hc.get('http://x', retries=3, backoff=0, module=mod)
        check('401 抛错', False, 'no raise')
    except hc.HttpError as e:
        check('401 抛错且不重试', e.status == 401 and mod.calls == 1,
              'calls=%d status=%s' % (mod.calls, e.status))

    # 3) allow_404 直接返回
    mod = FakeMod([FakeResp(404, text='nope')])
    r = hc.get('http://x', retries=0, backoff=0, module=mod, allow_404=True)
    check('allow_404 返回响应', r.status_code == 404)

    # 4) 网络异常用尽重试后抛 HttpError，且 attempts 正确
    mod = FakeMod([None, None, None])
    try:
        hc.get('http://x', retries=2, backoff=0, module=mod)
        check('网络异常抛错', False, 'no raise')
    except hc.HttpError as e:
        check('网络异常抛错', e.attempts == 3, 'attempts=%d' % e.attempts)

    # 5) get_json 解析失败返回 default，不抛
    mod = FakeMod([FakeResp(200, None)])
    out = hc.get_json('http://x', retries=0, backoff=0, module=mod, default={'d': 1})
    check('非 JSON 回退 default', out == {'d': 1}, repr(out))

    # 6) get_json 成功返回解析结果
    mod = FakeMod([FakeResp(200, {'a': [1, 2]})])
    check('get_json 正常解析', hc.get_json('http://x', retries=0, backoff=0, module=mod) == {'a': [1, 2]})

    # 7) 429 属于可重试
    mod = FakeMod([FakeResp(429), FakeResp(200, {'ok': 2})])
    resp = hc.get('http://x', retries=1, backoff=0, module=mod)
    check('429 重试', resp.status_code == 200 and mod.calls == 2, 'calls=%d' % mod.calls)

    # 8) 默认 retries 是 2（3 次尝试）
    check('默认重试次数', hc.DEFAULT_RETRIES == 2 and hc.DEFAULT_TIMEOUT > 0)

    failed = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(('  OK  ' if ok else '  FAIL') + ' ' + name + (('  [' + detail + ']') if detail and not ok else ''))
    print('RESULT: %s (%d checks)' % ('ALL OK' if not failed else 'FAILED %d' % len(failed), len(CHECKS)))
    return 0 if not failed else 1


if __name__ == '__main__':
    sys.exit(main())
