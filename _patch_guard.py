import io
p='analysis.py'
s=io.open(p,encoding='utf-8').read()
old = """    try:
        from value_engine import sharp_value
        tg = result.get('total_goals') or {}"""
new = """    # 同源保护：/api/data 在主数据源失败时会回退到 Bzzoiro 场次，此时页面上的
    # 「竞彩赔率」其实就是 Bzzoiro 的 1x2 赔率，与国际盘完全一致。拿它当基准比较
    # 只会得出「三路都没价值」的假结论，必须显式说明而不是装作算过。
    _b = (match.get('intl_odds') or {}).get('best') or {}
    _jc = (match.get('win_odds'), match.get('draw_odds'), match.get('lose_odds'))
    if _b and all(_b.get(k) for k in ('home', 'draw', 'away')):
        try:
            if all(abs(float(_b[k]) - float(v)) < 1e-6
                   for k, v in zip(('home', 'draw', 'away'), _jc)):
                result['sharp_value'] = {
                    'value_available': False, 'same_source': True,
                    'reason': '国际盘与当前赔率同源（数据源回退到第三方），无法作独立基准'}
                result['value_edge'] = None
                result['overpriced'] = False
                return result
        except (TypeError, ValueError):
            pass
    try:
        from value_engine import sharp_value
        tg = result.get('total_goals') or {}"""
assert old in s
s=s.replace(old,new,1)
io.open(p,'w',encoding='utf-8',newline='\n').write(s)
import ast; ast.parse(s); print('ok')
