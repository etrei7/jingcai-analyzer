# -*- coding: utf-8 -*-
"""预测历史去重回归测试：竞彩编号（周一001 等）每周复用，不能当唯一 raw_event_id 去重。

背景：2026-08-29 一批老记录把竞彩编号存成了 raw_event_id。之后每个周一的新场次
与老记录撞 id 被跳过，2026-12-04 之后 predictions_history.json 一直停在 769 条。

跑法：
  python -X utf8 tools/test_history_dedupe.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import history  # noqa: E402

CHECKS = []


def check(name, cond, detail=''):
    CHECKS.append((name, bool(cond), detail))


def _m(**kw):
    d = {'predicted_option': '胜', 'match_id': '周一001', 'raw_event_id': '周一001',
         'home_team': '切尔西', 'away_team': '阿斯顿维拉', 'league': '英超',
         'match_time': '04:00', 'win_odds': 1.70, 'draw_odds': 3.8, 'lose_odds': 4.5,
         'confidence_level': '中'}
    d.update(kw)
    return d


def main():
    fd, tmp = tempfile.mkstemp(suffix='_history_test.json', prefix='jingcai_')
    os.close(fd)
    orig_file = history.HISTORY_FILE
    history.HISTORY_FILE = tmp
    try:
        seed = {'predictions': [
            {'match_id': '周一001', 'raw_event_id': '周一001', 'home_team': '国际图尔库',
             'away_team': '库奥皮奥', 'league': '芬超', 'predicted': '胜', 'date': '2026-08-29',
             'verified': False, 'actual': None, 'score': None, 'hit': None},
            {'match_id': '周四008', 'raw_event_id': '周四008', 'home_team': '巴塞罗那',
             'away_team': '毕尔巴鄂竞技', 'league': '西甲', 'predicted': '胜', 'date': '2026-08-26',
             'verified': False, 'actual': None, 'score': None, 'hit': None},
            {'match_id': '周五005', 'raw_event_id': '580588', 'home_team': '克莱蒙',
             'away_team': '梅斯', 'league': '法乙', 'predicted': '负', 'date': '2026-12-04',
             '_dedup_key': '克莱蒙|梅斯|法乙|03:00', 'verified': False, 'actual': None,
             'score': None, 'hit': None},
        ], 'stats': {}}
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(seed, f, ensure_ascii=False)

        # 1) 老记录 raw_event_id='周一001'（竞彩编号）不应挡住新的周一001
        history.save_predictions([_m()])
        data = json.load(open(tmp, encoding='utf-8'))
        check('竞彩编号撞车不再误判为已保存', len(data['predictions']) == 4,
              'len=%d' % len(data['predictions']))
        rec = data['predictions'][-1]
        check('新记录字段正确：主客队/推荐/赔率',
              rec.get('home_team') == '切尔西' and rec.get('predicted') == '胜'
              and rec.get('odds') == 1.70 and rec.get('raw_event_id') == '周一001', repr(rec)[:200])
        check('新记录带统一去重键', '切尔西|阿斯顿维拉|英超|04:00' == rec.get('_dedup_key'),
              repr(rec.get('_dedup_key')))

        # 2) 同一场再存一次：靠统一去重键挡住，不重复
        history.save_predictions([_m()])
        data = json.load(open(tmp, encoding='utf-8'))
        check('同场次重复保存被统一键去重', len(data['predictions']) == 4,
              'len=%d' % len(data['predictions']))

        # 3) 真·唯一数字 id 仍然去重（580588 已存在）
        history.save_predictions([_m(raw_event_id='580588', match_id='周五005',
                                    home_team='另一队', away_team='另一队2',
                                    league='法乙', match_time='03:00')])
        data = json.load(open(tmp, encoding='utf-8'))
        check('数字 raw_event_id 仍按 id 去重', len(data['predictions']) == 4,
              'len=%d' % len(data['predictions']))

        # 4) 没 predicted_option 的不入档
        history.save_predictions([_m(home_team='无推荐队', predicted_option=None)])
        data = json.load(open(tmp, encoding='utf-8'))
        check('无 predicted_option 不入档', len(data['predictions']) == 4,
              'len=%d' % len(data['predictions']))

        # 5) 旧记录没有 _dedup_key 的周中编号（周四008）同样不再挡新场次
        history.save_predictions([_m(match_id='周四008', raw_event_id='周四008',
                                    home_team='新队A', away_team='新队B',
                                    league='欧联', match_time='01:45')])
        data = json.load(open(tmp, encoding='utf-8'))
        check('无 _dedup_key 的旧周中编号记录也不挡新场次', len(data['predictions']) == 5,
              'len=%d' % len(data['predictions']))

        # 6) _is_unique_event_id 判断
        check('竞彩编号不是唯一 id', history._is_unique_event_id('周一001') is False)
        check('数字 id 是唯一 id', history._is_unique_event_id('580588') is True)
        check('空 id 不是唯一 id', history._is_unique_event_id('') is False)
    finally:
        history.HISTORY_FILE = orig_file
        try:
            os.remove(tmp)
        except OSError:
            pass

    failed = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(('  OK  ' if ok else '  FAIL') + ' ' + name +
              (('  [' + detail + ']') if detail and not ok else ''))
    print('RESULT: %s (%d checks)' % ('ALL OK' if not failed else 'FAILED %d' % len(failed), len(CHECKS)))
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()
