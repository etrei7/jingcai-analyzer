"""本地自检脚本：推送前跑一遍，避免语法错误/损坏字符/前端括号失衡上线。

检查项：
  1. 所有 *.py 语法（py_compile）
  2. 所有 *.py 是否含损坏字符（U+FFFD 或私用区），常见于错误的编码转换
  3. 所有 *.py 顶层是否有重名函数/类（后定义会静默覆盖先定义，极难发现）
  4. templates/index.html 最后一个 <script> 的圆括号/花括号/反引号是否平衡
  5. 关键接口是否还在：3 个路由 + 3 个 analysis 函数 + 3 个前端锚点

用法：
  python tools/selfcheck.py
退出码：0=通过，1=有问题
"""
import ast
import io
import os
import re
import sys
import glob
import py_compile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAIL = 0


def check_py_syntax(files):
    global FAIL
    for p in files:
        try:
            py_compile.compile(p, doraise=True)
        except Exception as e:
            FAIL += 1
            print('[SYNTAX] %s: %s' % (os.path.basename(p), e))
    print('[1/5] Python 语法: %d 个文件' % len(files))


def check_bad_chars(files):
    global FAIL
    for p in files:
        s = io.open(p, encoding='utf-8', errors='replace').read()
        bad = [i + 1 for i, l in enumerate(s.split('\n'))
               if ('\ufffd' in l) or any(0xE000 <= ord(ch) <= 0xF8FF for ch in l)]
        if bad:
            FAIL += 1
            print('[BADCHAR] %s 行 %s' % (os.path.basename(p), bad))
    print('[2/5] 损坏字符检查: %d 个文件' % len(files))


def check_duplicate_defs(files):
    """同文件顶层重名函数/类：Python 不报错，后者直接覆盖前者。

    真实事故：analysis.py 曾有两个 _kelly，新增的「凯利指数」覆盖了
    「凯利仓位」，仓位返回值由 0~0.25 变成可为负/None，测试与前端口径一起坏掉。
    """
    global FAIL
    for p in files:
        try:
            tree = ast.parse(io.open(p, encoding='utf-8').read(), filename=p)
        except SyntaxError:
            continue  # 语法错误已在第 1 项报告，这里跳过
        seen = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                seen.setdefault(node.name, []).append(node.lineno)
        dup = {k: v for k, v in seen.items() if len(v) > 1}
        if dup:
            FAIL += 1
            detail = ', '.join('%s@%s' % (k, '/'.join(str(x) for x in v)) for k, v in dup.items())
            print('[DUP] %s 顶层重名（后者覆盖前者）: %s' % (os.path.basename(p), detail))
    print('[3/5] 顶层重名检查: %d 个文件' % len(files))


def check_frontend():
    global FAIL
    h = os.path.join(ROOT, 'templates', 'index.html')
    if not os.path.exists(h):
        print('[4/5] templates/index.html 未找到，跳过')
        return
    c = io.open(h, encoding='utf-8').read()
    blocks = re.findall(r'<script>([\s\S]*?)</script>', c)
    js = blocks[-1] if blocks else ''
    op, cl = js.count('('), js.count(')')
    ob, cb = js.count('{'), js.count('}')
    bt = js.count('`')
    ok = (op == cl) and (ob == cb) and (bt % 2 == 0)
    if not ok:
        FAIL += 1
        print('[JS] index.html 不平衡: 圆括号 %d/%d 花括号 %d/%d 反引号 %d' % (op, cl, ob, cb, bt))
    else:
        print('[4/5] index.html JS 平衡: 圆括号 %d/%d 花括号 %d/%d 反引号 %d' % (op, cl, ob, cb, bt))


def check_key_api():
    """关键接口存在性：代码能编译不代表功能还在。

    真实事故：一次「精简」把 /api/odds-compare 路由整段删掉，
    py_compile 全绿，线上点「对比」直接 404，自检却报 ALL OK。
    这里同时钉住后端路由、分析函数与前端锚点，缺一个就 FAIL。
    """
    global FAIL
    # (文件, 正则, 人类可读的缺失名)
    checks = [
        ('app.py', r"@app\.route\(\s*['\"]/api/odds-compare['\"]", "@app.route('/api/odds-compare')"),
        ('app.py', r"@app\.route\(\s*['\"]/api/play-review['\"]", "@app.route('/api/play-review')"),
        ('app.py', r"@app\.route\(\s*['\"]/api/equity['\"]", "@app.route('/api/equity')"),
        ('app.py', r"@app\.route\(\s*['\"]/api/clv['\"]", "@app.route('/api/clv')"),
        ('app.py', r"@app\.route\(\s*['\"]/api/model-calib['\"]", "@app.route('/api/model-calib')"),
        ('app.py', r"@app\.route\(\s*['\"]/api/backtest/run/status['\"]",
         "@app.route('/api/backtest/run/status')"),
        ('http_client.py', r'^def get\b', 'http_client.get'),
        ('cache.py', r'^def _claim\b', 'cache._claim'),
        ('maintenance.py', r'^def _consume_model_calib\b', 'maintenance._consume_model_calib'),
        ('app.py', r"@app\.route\(\s*['\"]/health['\"]", "@app.route('/health')"),
        ('equity.py', r'^def curve\b', 'equity.curve'),
        ('clv.py', r'^def clv_stats\b', 'clv.clv_stats'),
        ('analysis.py', r'^def hit_board\b', 'def hit_board'),
        ('analysis.py', r'^def build_hit_picks\b', 'def build_hit_picks'),
        ('analysis.py', r'^def _build_bet_hint\b', 'def _build_bet_hint'),
        ('templates/index.html', r'id=["\']cmpBox["\']', 'id="cmpBox"'),
        ('templates/index.html', r'id=["\']hitBoard["\']', 'id="hitBoard"'),
        ('templates/index.html', r'renderCompare', 'renderCompare'),
    ]
    missing = []
    for rel, pat, name in checks:
        p = os.path.join(ROOT, rel.replace('/', os.sep))
        if not os.path.exists(p):
            missing.append('%s（文件不存在）' % name)
            continue
        text = io.open(p, encoding='utf-8', errors='replace').read()
        if not re.search(pat, text, re.M):
            missing.append(name)
    if missing:
        FAIL += 1
        for name in missing:
            print('[KEYAPI] 关键接口缺失: %s' % name)
        print('[5/5] 关键接口: %d/%d 存在，缺失 %d' % (len(checks) - len(missing), len(checks), len(missing)))
    else:
        print('[5/5] 关键接口: %d/%d 存在' % (len(checks), len(checks)))


def main():
    files = sorted(glob.glob(os.path.join(ROOT, '*.py')))
    check_py_syntax(files)
    check_bad_chars(files)
    check_duplicate_defs(files)
    check_frontend()
    check_key_api()
    print('RESULT:', 'FAIL' if FAIL else 'ALL OK')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
