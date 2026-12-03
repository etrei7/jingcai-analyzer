import io
p='cache.py'
s=io.open(p,encoding='utf-8').read()
old = """                with _lock:
                    cached = _cache.get('data')
                    if cached and cached.get('payload'):
                        for m in cached['payload'].get('matches', []):
                            eid = match_event_id(m)
                            if eid in res:
                                m['intl_odds'] = res[eid]
                                if res[eid].get('movement'):
                                    m['odds_movement'] = res[eid]['movement']
"""
new = """                with _lock:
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
"""
assert old in s, 'anchor not found'
s=s.replace(old,new,1)
io.open(p,'w',encoding='utf-8',newline='\n').write(s)
import ast; ast.parse(s); print('ok')
