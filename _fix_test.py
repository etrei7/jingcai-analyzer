import io
p='tools/test_intl_odds.py'
s=io.open(p,encoding='utf-8').read()

# 1) 让假 requests 支持 /events/{id}/ 事件详情（返回 dict），其余仍返回 /odds/ 的 results 列表
s=s.replace("""    def get(self, url, headers=None, params=None, timeout=None):
        eid = str((params or {}).get('match', ''))
        self.calls.append(eid)
        return FakeResp(self.table.get(eid, []))""",
"""    def get(self, url, headers=None, params=None, timeout=None):
        if '/events/' in url:
            eid = url.rstrip('/').rsplit('/', 1)[-1]
            self.calls.append('detail:' + eid)
            return FakeRespRaw(self.events.get(eid, {}))
        eid = str((params or {}).get('match', ''))
        self.calls.append(eid)
        return FakeResp(self.table.get(eid, []))""")

# 2) 加 FakeRespRaw + FakeRequests.events
s=s.replace("""class FakeRequests:
    \"\"\"按事件ID返回预设记录的假 requests 模块。\"\"\"

    def __init__(self, table):
        self.table = table
        self.calls = []""",
"""class FakeRespRaw:
    \"\"\"原样返回给定 JSON（用于 /events/{id}/ 事件详情）。\"\"\"

    def __init__(self, obj):
        self._obj = obj

    def raise_for_status(self):
        return None

    def json(self):
        return self._obj


class FakeRequests:
    \"\"\"按事件ID返回预设记录的假 requests 模块。

    table  → /odds/ 的 results 列表（兼容旧路径）
    events → /events/{id}/ 的事件详情 dict（主路径）
    \"\"\"

    def __init__(self, table, events=None):
        self.table = table
        self.events = events or {}
        self.calls = []""")

s=s.replace("""def with_fake(table):
    fake = FakeRequests(table)""",
"""def with_fake(table, events=None):
    fake = FakeRequests(table, events)""")

# 3) 旧路径的段落显式开启 legacy，并在前几段清掉事件详情缓存
s=s.replace("""print('[4] 端到端：串场数据被丢弃')""",
"""os.environ['BZZOIRO_ODDS_LEGACY'] = '1'   # 以下 [4]~[8] 测的是 /odds/ 兼容路径
bz._EVENT_ODDS_CACHE.clear()

print('[4] 端到端：串场数据被丢弃')""")
io.open(p,'w',encoding='utf-8',newline='\n').write(s)
print('patched')
