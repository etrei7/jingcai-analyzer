"""国际赔率取数护栏的回归测试（2026-11-30）。

背景：上游 `/odds/?match=<id>` 的过滤不总是生效，实测多场拿到同一批报价（连
previous_decimal_odds 都相同），会把别场的赔率当成这场的，污染锐盘对比与
「诱盘」判断。本测试锁住三层护栏：

1. 记录自带事件标识时，按事件ID严格过滤；
2. 记录不带标识时原样采用（信任服务端过滤），并标记 verified=False；
3. 一次调用里两个不同事件拿到完全相同报价指纹 → 判为串场，丢弃后者。

跑法（与 test_logic 相同，用 venv 解释器）：
    $env:PYTHONDONTWRITEBYTECODE='1'
    venv-jingcai/Scripts/python.exe tools/test_intl_odds.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('BZZOIRO_API_KEY', 'test-key')
os.environ.setdefault('SCHEDULER_ENABLED', '0')

import bizzoiro_client as bz

FAIL = []


def check(name, cond, extra=''):
    if cond:
        print('  OK   %s' % name)
    else:
        print('  FAIL %s %s' % (name, extra))
        FAIL.append(name)


def rec(match=None, code='bet365', side='HOME', odds=2.0, prev=0.0, move='', ts='2026-11-30T01:00:00'):
    r = {
        'bookmaker_code': code,
        'bookmaker': code.upper(),
        'outcome': side,
        'decimal_odds': odds,
        'previous_decimal_odds': prev,
        'movement': move,
        'updated_at': ts,
    }
    if match is not None:
        r['match'] = match
    return r


def book(match, home=2.0, draw=3.3, away=4.0):
    return [
        rec(match, code='bet365', side='HOME', odds=home),
        rec(match, code='bet365', side='DRAW', odds=draw),
        rec(match, code='bet365', side='AWAY', odds=away),
    ]


class FakeResp:
    def __init__(self, records):
        self._records = records

    def raise_for_status(self):
        return None

    def json(self):
        return {'results': self._records}


class FakeRespRaw:
    """原样返回给定 JSON（用于 /events/{id}/ 事件详情）。"""

    def __init__(self, obj):
        self._obj = obj

    def raise_for_status(self):
        return None

    def json(self):
        return self._obj


class FakeRequests:
    """按事件ID返回预设记录的假 requests 模块。

    table  → /odds/ 的 results 列表（兼容旧路径）
    events → /events/{id}/ 的事件详情 dict（主路径）
    """

    def __init__(self, table, events=None):
        self.table = table
        self.events = events or {}
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        if '/events/' in url:
            eid = url.rstrip('/').rsplit('/', 1)[-1]
            self.calls.append('detail:' + eid)
            return FakeRespRaw(self.events.get(eid, {}))
        eid = str((params or {}).get('match', ''))
        self.calls.append(eid)
        return FakeResp(self.table.get(eid, []))


def with_fake(table, events=None):
    fake = FakeRequests(table, events)
    orig = bz.requests
    bz.requests = fake
    return fake, orig


print('[1] 记录级事件标识')
check('读 match 字段', bz._record_event_id({'match': 210182}) == '210182')
check('读 match_id 字段', bz._record_event_id({'match_id': '207127'}) == '207127')
check('读嵌套 dict 的 id', bz._record_event_id({'event': {'id': 213653}}) == '213653')
check('没有标识返回空串', bz._record_event_id({'odds': 2.0}) == '')

print('[2] 按事件过滤')
mixed = book(210182) + book(207127)
kept, field = bz._filter_records_by_event(mixed, '210182')
check('只保留本场记录', len(kept) == 3 and all(r['match'] == 210182 for r in kept), str(len(kept)))
check('标记过滤字段', field == 'match')
no_id = [{'bookmaker_code': 'b', 'outcome': 'HOME', 'decimal_odds': 2.0}]
kept2, field2 = bz._filter_records_by_event(no_id, '999')
check('无标识时原样采用', len(kept2) == 1 and field2 == '')

print('[3] 串场指纹')
sig_a = bz._odds_signature([{'code': 'bet365', 'home': {'odds': 2.0}, 'draw': {'odds': 3.3}, 'away': {'odds': 4.0}}])
sig_b = bz._odds_signature([{'code': 'bet365', 'home': {'odds': 2.0}, 'draw': {'odds': 3.3}, 'away': {'odds': 4.0}}])
sig_c = bz._odds_signature([{'code': 'bet365', 'home': {'odds': 2.1}, 'draw': {'odds': 3.3}, 'away': {'odds': 4.0}}])
check('相同报价指纹一致', sig_a == sig_b)
check('不同报价指纹不同', sig_a != sig_c)

os.environ['BZZOIRO_ODDS_LEGACY'] = '1'   # 以下 [4]~[8] 测的是 /odds/ 兼容路径
bz._EVENT_ODDS_CACHE.clear()

print('[4] 端到端：串场数据被丢弃')
same = book(210182)
fake, orig = with_fake({'210182': same, '207127': book(207127)})
try:
    out = bz.fetch_intl_odds_for_matches(
        [{'bz_event_id': '210182'}, {'bz_event_id': '207127'}], max_matches=5)
finally:
    bz.requests = orig
check('只有一场保留', len(out) == 1, str(list(out.keys())))
check('保留的是先到的场次', '210182' in out)
check('保留场次标记为已验证', out.get('210182', {}).get('meta', {}).get('verified') is True)

print('[5] 端到端：不同场次各自保留')
fake2, orig2 = with_fake({'210182': book(210182, 2.0, 3.3, 4.0),
                          '207127': book(207127, 1.5, 4.2, 6.0)})
try:
    out2 = bz.fetch_intl_odds_for_matches(
        [{'bz_event_id': '210182'}, {'bz_event_id': '207127'}], max_matches=5)
finally:
    bz.requests = orig2
check('两场都保留', len(out2) == 2, str(list(out2.keys())))
check('各自赔率不串', out2['210182']['best']['home'] == 2.0 and out2['207127']['best']['home'] == 1.5)
check('best 取最大值逻辑正常', out2['207127']['best']['away'] == 6.0)

print('[6] 端到端：服务端返回的全是别场记录 → 宁可不要')
fake3, orig3 = with_fake({'210182': book(207127)})
try:
    out3 = bz.fetch_intl_odds_for_matches([{'bz_event_id': '210182'}], max_matches=5)
finally:
    bz.requests = orig3
check('不采用别场数据', out3 == {}, str(out3))

print('[7] 合理性护栏（真实故障样本）')
# 线上实测：拿到的「别场」报价是 主 5.07 / 平 4.13 / 客 3.00，隐含概率和 0.772，
# 正常市场不可能低于 0.90。这类数据必须丢掉，否则 sharp_value 全错。
bogus = [rec(None, code='bet365', side='HOME', odds=5.07),
         rec(None, code='bet365', side='DRAW', odds=4.13),
         rec(None, code='bet365', side='AWAY', odds=3.0)]
fake4, orig4 = with_fake({'210182': bogus})
try:
    out4 = bz.fetch_intl_odds_for_matches([{'bz_event_id': '210182'}], max_matches=5)
finally:
    bz.requests = orig4
check('隐含和异常的数据被丢弃', out4 == {}, str(out4))

# 无事件标识、但价格合理 → 保留，并标记 verified=False（不能宣称已核对）
noid = [rec(None, code='bet365', side='HOME', odds=2.05),
        rec(None, code='bet365', side='DRAW', odds=3.3),
        rec(None, code='bet365', side='AWAY', odds=4.5)]
fake5, orig5 = with_fake({'210182': noid})
try:
    out5 = bz.fetch_intl_odds_for_matches([{'bz_event_id': '210182'}], max_matches=5)
finally:
    bz.requests = orig5
check('无标识但合理的数据保留', '210182' in out5, str(list(out5)))
check('无标识时 verified=False', out5.get('210182', {}).get('meta', {}).get('verified') is False)
check('记录隐含和', abs(out5.get('210182', {}).get('meta', {}).get('implied_sum', 0) - 1.013) < 0.01,
      str(out5.get('210182', {}).get('meta')))

print('[8] 参数名回退')
class ParamAware:
    """只有 event 这个参数名才返回记录，模拟「参数名不对就拿不到」的上游。"""

    def __init__(self, table):
        self.table = table
        self.seen = []

    def get(self, url, headers=None, params=None, timeout=None):
        name = [k for k in (params or {}) if k not in ('market', 'limit')]
        key = name[0] if name else ''
        self.seen.append(key)
        return FakeResp(self.table.get(key, []))


table = {'event': book(210182, 2.0, 3.3, 4.0)}
fake6 = ParamAware(table)
orig6 = bz.requests
bz.requests = fake6
try:
    out6 = bz.fetch_intl_odds_for_matches([{'bz_event_id': '210182'}], max_matches=5)
finally:
    bz.requests = orig6
check('换了参数名仍能取到', '210182' in out6, str(list(out6)))
check('记录生效的参数名', out6.get('210182', {}).get('meta', {}).get('param') == 'event',
      str(out6.get('210182', {}).get('meta')))
check('尝试顺序可见', fake6.seen[:2] == ['match', 'event'], str(fake6.seen[:3]))

print('[9] 主路径：/events/{id}/ 自带 1x2 赔率')
del os.environ['BZZOIRO_ODDS_LEGACY']
bz._EVENT_ODDS_CACHE.clear()
EV = {'210182': {'odds_home': 3.85, 'odds_draw': 3.8, 'odds_away': 1.85,
                 'odds_over_25': 1.61, 'odds_under_25': 2.34},
      '207127': {'odds_home': 1.9, 'odds_draw': 3.5, 'odds_away': 4.2},
      '213653': {'odds_home': 1.01, 'odds_draw': 1.01, 'odds_away': 1.01}}
fake7, orig7 = with_fake({}, EV)
try:
    out7 = bz.fetch_intl_odds_for_matches(
        [{'bz_event_id': '210182'}, {'bz_event_id': '207127'}, {'bz_event_id': '213653'}],
        max_matches=5)
finally:
    bz.requests = orig7
check('事件详情路径取到两场', len(out7) == 2, str(list(out7)))
check('主路径赔率正确', out7.get('210182', {}).get('best', {}).get('home') == 3.85,
      str(out7.get('210182', {}).get('best')))
check('主路径标记来源', out7.get('210182', {}).get('meta', {}).get('filter') == 'event_detail',
      str(out7.get('210182', {}).get('meta')))
check('主路径 verified=True', out7.get('210182', {}).get('meta', {}).get('verified') is True)
check('隐含概率离谱的事件被丢弃', '213653' not in out7)
check('同场两次调用命中缓存', bz._event_detail_best('210182') is not None)

print()
if FAIL:
    print('RESULT: FAIL (%d) -> %s' % (len(FAIL), ', '.join(FAIL)))
    sys.exit(1)
print('RESULT: ALL OK')
