# -*- coding: utf-8 -*-
"""响应式 / 前端静态检查（纯标准库，可复跑）。

为什么存在：这个项目没有浏览器可用，过去靠"人工看一眼 CSS"验收响应式，
改完断点就退化且没人发现。这里把几条最容易退化的约束变成断言，改完就能跑。

检查项：
  C1  用 m-table 的模板，必须在 @media(max-width:900px) 内有卡片化规则
      （thead 隐藏 + tr/td 变 block + td::before 取 attr(data-label)）
  C2  .rec-grid 只有在 @media(min-width:1367px) 内才是三列
  C3  1200–1366px 区间 .rec-grid 保持两列；且 1367 断点必须声明在 1200 之后
      （否则层叠顺序反过来，1200–1366 会被三列覆盖）
  C4  m-table 的每个 <td> 都带 data-label（表头列 / 操作列走白名单）
  C5  .match-card / .rec-card / .cmp-row 上没有 >375px 的固定 min-width
  C6  每个内联 <script> 都能通过 node --check（JSON-LD、外链脚本跳过）

用法：
  python tools/check_responsive.py
  python tools/check_responsive.py --node "D:\\node.exe"
  python tools/check_responsive.py --templates "C:\\tmp\\mutated_templates"   # 自测/回归用
退出码：0 = 没有 FAIL（SKIP 不算失败）；1 = 有 FAIL
"""
import glob
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL_DIR = os.path.join(ROOT, 'templates')
DEFAULT_NODE = r'C:\Users\HP\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe'

ROWS = []  # [(cid, status, subject, detail)]
TITLES = {
    'C1': 'm-table 在 ≤900px 断点内改卡片堆叠',
    'C2': '.rec-grid 只在 ≥1367px 为三列',
    'C3': '1200–1366px 保持两列且断点顺序正确',
    'C4': 'm-table 的 td 都带 data-label',
    'C5': '卡片类没有 >375px 的固定 min-width',
    'C6': '内联 <script> 通过 node --check',
}


def add(cid, status, subject, detail=''):
    ROWS.append((cid, status, subject, detail))


def norm(s):
    return re.sub(r'\s+', '', s.lower())


class Rule(object):
    __slots__ = ('selector', 'body', 'pos', 'media_spans')

    def __init__(self, selector, body, pos, media_spans):
        self.selector = selector
        self.body = body
        self.pos = pos
        self.media_spans = media_spans  # ((cond, span_start_pos), ...)

    def in_media(self, token):
        return any(token in norm(c) for c, _ in self.media_spans)


class Source(object):
    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.text = io.open(path, encoding='utf-8').read()
        self.rules = parse_css(self.text)

    def line(self, pos):
        return self.text.count('\n', 0, pos) + 1


def parse_css(css):
    """极简 CSS 扫描：产出顶层规则（含所在 @media 条件），保留字符偏移用于报行号。

    不追求完整 CSS 语法，只处理本项目的写法（无嵌套规则、注释成对）。
    """
    rules = []
    stack = []          # [(cond, block_start_pos)]
    i, n = 0, len(css)
    sel_start = 0
    while i < n:
        ch = css[i]
        if ch == '/' and css.startswith('/*', i):
            j = css.find('*/', i + 2)
            i = n if j < 0 else j + 2
            sel_start = i
            continue
        if ch == '{':
            sel = css[sel_start:i].strip()
            if sel.startswith('@media') or sel.startswith('@supports'):
                stack.append((sel, i))
                i += 1
                sel_start = i
                continue
            depth, j = 1, i + 1
            while j < n and depth:
                if css.startswith('/*', j):
                    k = css.find('*/', j + 2)
                    j = n if k < 0 else k + 2
                    continue
                if css[j] == '{':
                    depth += 1
                elif css[j] == '}':
                    depth -= 1
                j += 1
            rules.append(Rule(sel, css[i + 1:j - 1], sel_start, tuple(stack)))
            i = j
            sel_start = i
            continue
        if ch == '}':
            if stack:
                stack.pop()
            i += 1
            sel_start = i
            continue
        i += 1
    return rules


# ---------------------------------------------------------------- C1
def check_c1(srcs):
    card_keys = ('display:block', 'display:flex')
    for s in srcs:
        if 'm-table' not in s.text:
            add('C1', 'SKIP', s.name, '未使用 m-table')
            continue
        rules = [r for r in s.rules
                 if r.in_media('max-width:900px') and '.m-table' in r.selector]
        card = [r for r in rules if any(k in norm(r.body) for k in card_keys)]
        label = [r for r in rules if 'attr(data-label)' in norm(r.body)]
        if card and label:
            add('C1', 'PASS', '%s:%d' % (s.name, s.line(rules[0].pos)),
                '≤900px 内 %d 条 .m-table 规则，含卡片化与 attr(data-label)' % len(rules))
        else:
            miss = []
            if not card:
                miss.append('tr/td 没有 display:block')
            if not label:
                miss.append('td::before 没有 attr(data-label)')
            hit = ('；该断点内只找到 %d 条无关规则' % len(rules)) if rules else ''
            add('C1', 'FAIL', s.name,
                '使用 m-table 但 ≤900px 断点内缺少：%s%s' % ('、'.join(miss), hit))


# ---------------------------------------------------------------- C2 / C3
def rec_grid_rules(s):
    return [r for r in s.rules if r.selector.replace(' ', '') == '.rec-grid']


def base_cols(body):
    m = re.search(r'grid-template-columns\s*:\s*([^;}]+)', body)
    return m.group(1).strip() if m else '（未声明列）'


def check_c2(srcs):
    for s in srcs:
        base = [r for r in s.rules
                if not r.media_spans and r.selector.replace(' ', '') == '.rec-grid']
        if not base:
            add('C2', 'SKIP', s.name, '未定义 .rec-grid')
            continue
        tri = [r for r in s.rules
               if r.in_media('min-width:1367px') and '.rec-grid' in r.selector
               and 'repeat(3' in norm(r.body)]
        if not tri:
            add('C2', 'FAIL', s.name, '≥1367px 内没有 .rec-grid{repeat(3…} 规则')
            continue
        if 'repeat(3' in norm(base[0].body):
            add('C2', 'FAIL', '%s:%d' % (s.name, s.line(base[0].pos)),
                '基础 .rec-grid 已写死三列（窄屏会硬挤）')
            continue
        add('C2', 'PASS', '%s:%d' % (s.name, s.line(tri[0].pos)),
            '三列仅在 ≥1367px 生效；基础列 = %s' % base_cols(base[0].body))


def check_c3(srcs):
    for s in srcs:
        r1200 = [r for r in s.rules
                 if r.in_media('min-width:1200px') and '.rec-grid' in r.selector]
        r1367 = [r for r in s.rules
                 if r.in_media('min-width:1367px') and '.rec-grid' in r.selector]
        if not r1200 and not r1367:
            add('C3', 'SKIP', s.name, '未定义 .rec-grid 断点')
            continue
        if not r1200:
            add('C3', 'FAIL', s.name, '缺少 @media(min-width:1200px) 内的 .rec-grid 两列声明')
            continue
        two = [r for r in r1200 if 'repeat(2' in norm(r.body)]
        if not two:
            add('C3', 'FAIL', '%s:%d' % (s.name, s.line(r1200[0].pos)),
                '1200px 断点内 .rec-grid 不是两列：%s' % r1200[0].body.strip())
            continue
        if any('repeat(3' in norm(r.body) for r in r1200):
            add('C3', 'FAIL', '%s:%d' % (s.name, s.line(r1200[0].pos)),
                '1200px 断点内出现 repeat(3)，1200–1366 会被挤成三列')
            continue
        if r1367:
            p1200 = r1200[0].media_spans[-1][1]
            p1367 = r1367[0].media_spans[-1][1]
            if p1367 < p1200:
                add('C3', 'FAIL', '%s:%d' % (s.name, s.line(p1367)),
                    '≥1367px 断点声明在 1200px 之前，层叠顺序反了（1200–1366 会被三列覆盖）')
                continue
            pos = '%d / %d' % (s.line(p1200), s.line(p1367))
        else:
            pos = '%d / —' % s.line(r1200[0].media_spans[-1][1])
        add('C3', 'PASS', s.name, '1200 断点两列；区间 %s（1200 行 / 1367 行）' % pos)


# ---------------------------------------------------------------- C4
TD_RE = re.compile(r'<td\b([^>]*)>')
TD_WHITELIST = re.compile(
    r'class="[^"]*(?:\bop\b|\bops\b|\baction\b|\bactions\b|no-?label|nolabel)|data-nolabel',
    re.I)


def check_c4(srcs):
    for s in srcs:
        if 'm-table' not in s.text:
            add('C4', 'SKIP', s.name, '未使用 m-table')
            continue
        tds = list(TD_RE.finditer(s.text))
        bad = [(m.start(), m.group(0)) for m in tds
               if 'data-label' not in m.group(1) and not TD_WHITELIST.search(m.group(1))]
        if not bad:
            add('C4', 'PASS', s.name, '%d 个 <td> 均带 data-label（白名单外）' % len(tds))
            continue
        for pos, snippet in bad[:8]:
            add('C4', 'FAIL', '%s:%d' % (s.name, s.line(pos)),
                'm-table 的 td 缺 data-label：%s' % snippet[:60])
        if len(bad) > 8:
            add('C4', 'FAIL', s.name, '另有 %d 处缺 data-label 未列出' % (len(bad) - 8))


# ---------------------------------------------------------------- C5
CARD_SEL = re.compile(r'\.(match-card|rec-card|cmp-row)\b')
MINW_RE = re.compile(r'min-width\s*:\s*(\d+(?:\.\d+)?)px')
INLINE_CARD_RE = re.compile(
    r'<[^>]*class="[^"]*(?:match-card|rec-card|cmp-row)[^"]*"[^>]*style="[^"]*'
    r'min-width\s*:\s*(\d+(?:\.\d+)?)px')


def check_c5(srcs):
    for s in srcs:
        bad = []
        for r in s.rules:
            if not CARD_SEL.search(r.selector):
                continue
            for m in MINW_RE.finditer(r.body):
                if float(m.group(1)) > 375:
                    bad.append((r.pos, '%s{min-width:%spx}' % (r.selector.strip(), m.group(1))))
        for m in INLINE_CARD_RE.finditer(s.text):
            if float(m.group(1)) > 375:
                bad.append((m.start(), '行内 style min-width:%spx' % m.group(1)))
        if bad:
            for pos, what in bad[:8]:
                add('C5', 'FAIL', '%s:%d' % (s.name, s.line(pos)), what + ' 会在 375px 屏横向溢出')
        else:
            card_rules = [r for r in s.rules if CARD_SEL.search(r.selector)]
            add('C5', 'PASS', s.name,
                '卡片类规则 %d 条，无 >375px 固定宽度' % len(card_rules))


# ---------------------------------------------------------------- C6
SCRIPT_RE = re.compile(r'<script\b([^>]*)>([\s\S]*?)</script>', re.I)


def get_opt(argv, name):
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + '='):
            return a.split('=', 1)[1]
    return None


def resolve_node(argv):
    node = get_opt(argv, '--node')
    if node:
        return node
    if os.environ.get('DSH_NODE'):
        return os.environ['DSH_NODE']
    if os.path.exists(DEFAULT_NODE):
        return DEFAULT_NODE
    return shutil.which('node')


def check_c6(srcs, node):
    if not node or not os.path.exists(node):
        add('C6', 'SKIP', 'node', '未找到 node 可执行文件，跳过语法检查（可用 --node 指定）')
        return
    tmpdir = tempfile.mkdtemp(prefix='uicheck_')
    try:
        for s in srcs:
            blocks = list(SCRIPT_RE.finditer(s.text))
            checked = skipped = failed = 0
            for idx, m in enumerate(blocks):
                attrs, body = m.group(1) or '', m.group(2) or ''
                if 'ld+json' in attrs.lower() or re.search(r'\bsrc\s*=', attrs, re.I):
                    skipped += 1
                    continue
                if not body.strip():
                    skipped += 1
                    continue
                path = os.path.join(tmpdir, 's_%d.js' % checked)
                io.open(path, 'w', encoding='utf-8').write(body)
                checked += 1
                try:
                    p = subprocess.run([node, '--check', path], capture_output=True,
                                       timeout=90)
                except Exception as e:  # node 挂了/超时
                    failed += 1
                    add('C6', 'FAIL', '%s:%d' % (s.name, s.line(m.start())),
                        'node --check 无法执行：%s' % e)
                    continue
                if p.returncode == 0:
                    continue
                failed += 1
                err = (p.stderr or b'').decode('utf-8', 'replace').strip().splitlines()
                head = err[1].strip() if len(err) > 1 else (err[0] if err else '')
                add('C6', 'FAIL', '%s:%d' % (s.name, s.line(m.start())),
                    'node --check 失败：%s' % head[:160])
            if checked == 0 and skipped == 0:
                add('C6', 'FAIL', s.name, '没有任何内联 <script>（模板被截断？）')
            elif failed:
                add('C6', 'FAIL', s.name,
                    '内联脚本 %d 个，其中 %d 个语法失败（见上）' % (checked, failed))
            else:
                add('C6', 'PASS', s.name,
                    '%d 个内联脚本通过，跳过 %d 个（JSON-LD/外链/空）' % (checked, skipped))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------- 输出
def print_report(srcs, tpl_dir):
    print('=== 响应式 / 前端静态检查 ===')
    print('扫描目录：%s' % tpl_dir)
    print('扫描 %d 个模板：' % len(srcs))
    for s in srcs:
        print('  - %s  %d 行 · %d 条 CSS 规则 · %d 个 <script>'
              % (s.name, s.text.count('\n') + 1, len(s.rules),
                 len(SCRIPT_RE.findall(s.text))))
    print('')
    order = ['C1', 'C2', 'C3', 'C4', 'C5', 'C6']
    for cid in order:
        rows = [r for r in ROWS if r[0] == cid]
        if not rows:
            continue
        print('[%s] %s' % (cid, TITLES[cid]))
        for _, status, subject, detail in rows:
            print('  %-4s %-28s %s' % (status, subject, detail))
        print('')


def main(argv):
    node = resolve_node(argv)
    tpl_dir = get_opt(argv, '--templates') or TPL_DIR
    paths = sorted(glob.glob(os.path.join(tpl_dir, '*.html')))
    srcs = [Source(p) for p in paths]
    if not srcs:
        print('未找到模板：%s/*.html' % tpl_dir)
        return 1
    check_c1(srcs)
    check_c2(srcs)
    check_c3(srcs)
    check_c4(srcs)
    check_c5(srcs)
    check_c6(srcs, node)
    print_report(srcs, tpl_dir)
    n_pass = sum(1 for r in ROWS if r[1] == 'PASS')
    n_fail = sum(1 for r in ROWS if r[1] == 'FAIL')
    n_skip = sum(1 for r in ROWS if r[1] == 'SKIP')
    print('汇总：PASS %d · FAIL %d · SKIP %d' % (n_pass, n_fail, n_skip))
    print('RESULT:', 'FAIL' if n_fail else 'ALL PASS')
    return 1 if n_fail else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
