import io
p='tools/test_intl_odds.py'
s=io.open(p,encoding='utf-8').read()
add = """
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
"""
# 把结尾统一替换成新段落（原结尾是 print() + 结果打印）
i = s.rindex("print()\nif FAIL:")
s = s[:i] + add.lstrip('\n')
io.open(p,'w',encoding='utf-8',newline='\n').write(s)
print('appended')
