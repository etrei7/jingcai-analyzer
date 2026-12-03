import io
p='analysis.py'
s=io.open(p,encoding='utf-8').read()

old = """    # 价值盘（锐盘基准 + Dixon-Coles 校准）：不预测胜负，只找正期望错价
    try:
        from value_engine import sharp_value
        result['sharp_value'] = sharp_value(
            match['win_odds'], match['draw_odds'], match['lose_odds'],
            match.get('intl_odds'), _he, _ae)
    except Exception:
        result['sharp_value'] = {'value_available': False}
    # 价值覆盖：推荐方向若竞彩赔率相对锐盘明显偏贵 → 标记，供串关过滤与提示
    _sv = result.get('sharp_value') or {}
    _side = {'胜': 'home', '平': 'draw', '负': 'away'}.get(predicted_option)
    result['value_edge'] = None
    result['overpriced'] = False
    if _sv.get('value_available') and _side:
        _edge = (_sv.get('edges') or {}).get(_side)
        if _edge is not None:
            result['value_edge'] = _edge
            result['overpriced'] = (_edge <= -3.0)
"""
new = """    # 价值盘（锐盘基准 + Dixon-Coles 校准）：不预测胜负，只找正期望错价
    # 抽成 _apply_sharp，供后台线程拿到国际盘后重算（见 cache._refresh_intl_async）
    _apply_sharp(result, match, _he, _ae)
"""
assert old in s, 'block not found'
s = s.replace(old, new, 1)

helper = '''def _apply_sharp(result, match, lam_h=None, lam_a=None):
    """重算「锐盘价值 + 推荐方向是否偏贵」。

    单独抽出来的原因：/api/data 的国际盘是后台线程补的，构建时拿不到，
    若不重算就会出现「页面显示有国际盘、价值面板却说没有基准」的矛盾。
    """
    try:
        from value_engine import sharp_value
        tg = result.get('total_goals') or {}
        he = lam_h if lam_h is not None else float(tg.get('expected_home_goals') or 0)
        ae = lam_a if lam_a is not None else float(tg.get('expected_away_goals') or 0)
        result['sharp_value'] = sharp_value(
            match.get('win_odds'), match.get('draw_odds'), match.get('lose_odds'),
            match.get('intl_odds'), he, ae)
    except Exception:
        result['sharp_value'] = {'value_available': False}
    _sv = result.get('sharp_value') or {}
    _side = {'胜': 'home', '平': 'draw', '负': 'away'}.get(result.get('predicted_option'))
    result['value_edge'] = None
    result['overpriced'] = False
    if _sv.get('value_available') and _side:
        _edge = (_sv.get('edges') or {}).get(_side)
        if _edge is not None:
            result['value_edge'] = _edge
            result['overpriced'] = (_edge <= -3.0)
    return result


def recompute_sharp_after_intl(rec, intl_odds):
    """后台线程拿到国际盘后调用：写回 intl_odds 并重算价值相关字段。"""
    if not isinstance(rec, dict) or not intl_odds:
        return rec
    rec['intl_odds'] = intl_odds
    try:
        _apply_sharp(rec, rec)
    except Exception:
        pass
    return rec


'''
idx = s.index("def analyze_single_match(")
s = s[:idx] + helper + s[idx:]
io.open(p,'w',encoding='utf-8',newline='\n').write(s)
import ast; ast.parse(s); print('ok')
