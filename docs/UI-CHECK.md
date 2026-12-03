# UI 静态检查（`tools/check_responsive.py`）

改完模板后跑一遍，替代"人工看 CSS"：

```powershell
cd C:\Users\HP\Documents\Default Project\jingcai-analyzer
$env:PYTHONIOENCODING='utf-8'
& 'C:\Users\HP\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe' tools\check_responsive.py
echo "EXITCODE=$LASTEXITCODE"
```

退出码：`0` = 没有 FAIL（SKIP 不算失败）；`1` = 有 FAIL。可用参数：

| 参数 | 用途 |
|---|---|
| `--node <path>` | 指定 node（默认用 DSH 运行时里的 node，找不到再退回 `node`） |
| `--templates <dir>` | 扫描别的模板目录；用于变异自测，见文末 |

纯标准库 + 正则，不装依赖，不 import 项目代码，不启 Flask，不联网。

---

## 一、它覆盖什么

扫描 `templates/*.html`（当前 4 个），逐文件出 PASS / FAIL / SKIP：

| 编号 | 断言 | 判定方式 | 为什么钉这条 |
|---|---|---|---|
| C1 | 用了 `m-table` 的模板，必须在 `@media(max-width:900px)` 内有卡片化规则 | 该断点内存在 `.m-table` 选择器且 `tr/td` 有 `display:block`、且 `td::before` 用 `attr(data-label)` | 表格在平板上横滚，是"能读全但要点着看"的典型退化 |
| C2 | `.rec-grid` 只在 `@media(min-width:1367px)` 里是 `repeat(3` | 基础规则不得写死三列；1367 断点必须存在 | 曾经在 1200 就三列，每列 ~300px，中文方案名换行到不可读 |
| C3 | 1200–1366px 保持两列，且 1367 断点声明在 1200 **之后** | `@media(min-width:1200px)` 内 `.rec-grid` 是 `repeat(2`，无 `repeat(3`；且 1367 块的字符偏移 > 1200 块 | 层叠顺序写反时，1200–1366 会被后面的三列覆盖，肉眼看代码很难发现 |
| C4 | `m-table` 的每个 `<td>` 都带 `data-label` | 正则扫 `<td …>`，缺 `data-label` 且不在白名单（`class` 含 `op/ops/action/actions/nolabel`、或带 `data-nolabel`）就报行号 | 卡片化后 `<td>` 靠 `::before` 显示表头，漏一个就变成两列无标题数字 |
| C5 | `.match-card` / `.rec-card` / `.cmp-row` 上没有 >375px 的固定 `min-width` | CSS 规则体与行内 `style` 都查 | 375px 是常见最小屏；固定宽度是横向溢出的头号原因 |
| C6 | 每个内联 `<script>` 都能通过 `node --check` | 抽 `<script>` 正文写临时文件跑 node，跳过 `application/ld+json`、`src=` 与空块 | `selfcheck.py` 只数括号，管不住"括号配平但语法错"，`Unexpected token` 只有 node 能抓 |

SKIP 的语义是"该模板没有这个结构"，不是通过：例如 `daily.html` 没有 `m-table`，C1/C4 就 SKIP；报告里每个 SKIP 都写了原因。

## 二、它**不能**覆盖什么（别用它替代真机）

1. **真实布局**：所有断言只看"规则是否存在、值是否对"，不看浏览器实际算出来的盒子。`calc()`、`min()`、`auto-fill`、`z-index` 层叠、`position:sticky` 的实际吸附行为，它一概不知道。
2. **断点之间的实际宽度**：C3 只验证"1200 块写两列、1367 块写三列"，不验证内容在该宽度下是否真的不溢出（例如某张卡片里有一个 400px 的图或超长英文赔率串）。
3. **iOS / Safari 特有行为**：长按选中、双击缩放、`-webkit-line-clamp` 的实际行数、`env(safe-area-inset-*)` 在刘海屏上的取值、`dvh` 在地址栏收起时的抖动、`input` 聚焦时软键盘遮挡（`scroll-margin-bottom` 只是缓解，真机才知道够不够）。
4. **字体差异**：`font-size` 断言不了"中文落在我以为的那一行"。Windows 微软雅黑与 iOS PingFang 的字宽差 5–10%，换行位置会不同。
5. **暗色主题**：不校验配色对比度、不校验新加的 class 是否用了已定义的 CSS 变量（可在手工清单里看）。
6. **运行时**：接口失败、空数据、超长队名、JS 抛错后的降级，全部不在静态检查范围。C6 只保证"能解析"，不保证"跑起来不报错"。
7. **可访问性**：不检查 `aria-*`、焦点顺序、键盘可达性、对比度 AA。
8. **性能**：不检查图片尺寸、字体加载、首屏阻塞。

一句话：**它能防"改 CSS 时把断点/标签改回去"，不能证明"页面在手机上好看"。**

## 三、手工验收清单（4 宽度 × 5 视图）

视图对应路由：V1 = `/`（首屏）、V2 = `/`（展开一场详情 + 赔率对比弹层）、V3 = `/daily`、V4 = `/history`、V5 = `/settings`。

| # | 宽度 | 视图 | 看什么（一句话） |
|---|---|---|---|
| 1 | 375px | V1 今日首屏 | 决策条是否 sticky 且不超过两行，折叠按钮点开能看到全文 |
| 2 | 375px | V2 详情/对比弹层 | 展开详情不出现横向滚动条，赔率对比表格是否已成卡片且每行有表头 |
| 3 | 375px | V3 每日分析 | 统计卡是否两列、文字不截断，顶部口径说明不挤压标题 |
| 4 | 375px | V4 历史战绩 | 概率档表格能否完整读全（当前是 `pr-table`，见"已知缺口"） |
| 5 | 375px | V5 系统设置 | 输入框聚焦时是否被软键盘顶出可视区，保存按钮 ≥44px |
| 6 | 480px | V1 今日首屏 | 断点边界：仍在单列，卡片标题与赔率按钮不重叠 |
| 7 | 480px | V2 详情/对比弹层 | 弹层宽度是否 92%，关闭按钮可点且不压住内容 |
| 8 | 480px | V3 每日分析 | 与 375 相同的两列统计卡在 480 是否过宽留白 |
| 9 | 480px | V4 历史战绩 | 表格若仍是表格，是否出现横向滚动（记录为缺口而非接受） |
| 10 | 480px | V5 系统设置 | 表单控件是否 16px 以上、点击不缩放页面 |
| 11 | 768px | V1 今日首屏 | 平板两列：`.rec-grid` 是否两列、卡片不拉成一条超宽 |
| 12 | 768px | V2 详情/对比弹层 | `m-table` 是否已卡片化（断点 900），而不是横滚表格 |
| 13 | 768px | V3 每日分析 | 头部导航是否换行到第二行且不遮住标题 |
| 14 | 768px | V4 历史战绩 | 统计卡网格是否 2 列，长联赛名是否溢出卡片 |
| 15 | 768px | V5 系统设置 | 两列表单是否对齐，说明文字不挤在输入框里 |
| 16 | 1440px | V1 今日首屏 | 内容是否限宽居中（≤1280），右侧串关面板不压内容，卡片三列 |
| 17 | 1440px | V2 详情/对比弹层 | 弹层居中、`max-width:500px`，背景不出现双滚动条 |
| 18 | 1440px | V3 每日分析 | 统计卡 5 列不换行，口径说明块宽度跟随容器 |
| 19 | 1440px | V4 历史战绩 | 表格留白是否过大（宽屏下表格 100% 宽度） |
| 20 | 1440px | V5 系统设置 | 内容是否限宽，避免一行文字拉满整屏 |

**必测边界（额外一条，2 分钟）**：1366px 与 1367px 各截一张 Today 首屏 —— 1366 应为两列、1367 变三列；若 1366 就三列，说明 `@media(min-width:1367px)` 被前面的 `@media(min-width:1200px)` 覆盖或顺序写反（C2/C3 会抓，但也值得目视确认）。

记录方式：手机/DevTools 截图，文件名 `docs/ui-shots/<视图>-<宽度>.png`，同一轮 PR 里附 4 张关键图即可（不建议 20 张全贴）。

## 四、自测：断言不是摆设（变异测试）

把模板复制到临时目录，人为破坏 6 处，再跑同一脚本，确认每条断言都会 FAIL：

```powershell
# 复制 + 破坏（示意，勿在仓库内执行）
# 1) 900px → 880px（C1）2) 删 td 的 data-label（C4）
# 3) 1200 块两列 → 三列（C3）4) 1367 → 1400（C2）
# 5) 加 .rec-card{min-width:420px}（C5）6) 脚本尾部插入 var broken = ;（C6）
python tools/check_responsive.py --templates "$env:TEMP\uicheck_mut"
```

实测结果（2026-12-03）：干净仓库 `PASS 12 · FAIL 0 · SKIP 12`，退出码 0；变异副本 `PASS 6 · FAIL 7 · SKIP 12`，退出码 1，C1–C6 全部命中。说明断言会真的失败，而不是永远绿。

## 五、真实运行输出

### 5.1 仓库当前状态（`tools/check_responsive.py`）

```
=== 响应式 / 前端静态检查 ===
扫描目录：C:\Users\HP\Documents\Default Project\jingcai-analyzer\templates
扫描 4 个模板：
  - daily.html  481 行 · 114 条 CSS 规则 · 1 个 <script>
  - history.html  513 行 · 153 条 CSS 规则 · 1 个 <script>
  - index.html  3364 行 · 756 条 CSS 规则 · 3 个 <script>
  - settings.html  204 行 · 58 条 CSS 规则 · 1 个 <script>

[C1] m-table 在 ≤900px 断点内改卡片堆叠
  SKIP daily.html                   未使用 m-table
  SKIP history.html                 未使用 m-table
  PASS index.html:736               ≤900px 内 8 条 .m-table 规则，含卡片化与 attr(data-label)
  SKIP settings.html                未使用 m-table

[C2] .rec-grid 只在 ≥1367px 为三列
  SKIP daily.html                   未定义 .rec-grid
  SKIP history.html                 未定义 .rec-grid
  PASS index.html:713               三列仅在 ≥1367px 生效；基础列 = repeat(auto-fill,minmax(min(400px,100%),1fr))
  SKIP settings.html                未定义 .rec-grid

[C3] 1200–1366px 保持两列且断点顺序正确
  SKIP daily.html                   未定义 .rec-grid 断点
  SKIP history.html                 未定义 .rec-grid 断点
  PASS index.html                   1200 断点两列；区间 704 / 713（1200 行 / 1367 行）
  SKIP settings.html                未定义 .rec-grid 断点

[C4] m-table 的 td 都带 data-label
  SKIP daily.html                   未使用 m-table
  SKIP history.html                 未使用 m-table
  PASS index.html                   26 个 <td> 均带 data-label（白名单外）
  SKIP settings.html                未使用 m-table

[C5] 卡片类没有 >375px 的固定 min-width
  PASS daily.html                   卡片类规则 0 条，无 >375px 固定宽度
  PASS history.html                 卡片类规则 0 条，无 >375px 固定宽度
  PASS index.html                   卡片类规则 13 条，无 >375px 固定宽度
  PASS settings.html                卡片类规则 0 条，无 >375px 固定宽度

[C6] 内联 <script> 通过 node --check
  PASS daily.html                   1 个内联脚本通过，跳过 0 个（JSON-LD/外链/空）
  PASS history.html                 1 个内联脚本通过，跳过 0 个（JSON-LD/外链/空）
  PASS index.html                   2 个内联脚本通过，跳过 1 个（JSON-LD/外链/空）
  PASS settings.html                1 个内联脚本通过，跳过 0 个（JSON-LD/外链/空）

汇总：PASS 12 · FAIL 0 · SKIP 12
RESULT: ALL PASS
EXITCODE=0
```

### 5.2 变异副本（证明断言会失败）

```
扫描目录：C:\Users\HP\AppData\Local\Temp\uicheck_mut
[C1] FAIL index.html  使用 m-table 但 ≤900px 断点内缺少：tr/td 没有 display:block、td::before 没有 attr(data-label)
[C2] FAIL index.html  ≥1367px 内没有 .rec-grid{repeat(3…} 规则
[C3] FAIL index.html:708  1200px 断点内 .rec-grid 不是两列：grid-template-columns:repeat(3,minmax(0,1fr))
[C4] FAIL index.html:1588  m-table 的 td 缺 data-label：<td>
[C5] FAIL index.html:732  .rec-card{min-width:420px} 会在 375px 屏横向溢出
[C6] FAIL index.html:984  node --check 失败：var broken = ;
汇总：PASS 6 · FAIL 7 · SKIP 12
RESULT: FAIL
EXITCODE=1
```

### 5.3 回归：`tools/selfcheck.py` 仍然通过

```
[1/5] Python 语法: 41 个文件
[2/5] 损坏字符检查: 41 个文件
[3/5] 顶层重名检查: 41 个文件
[4/5] index.html JS 平衡: 圆括号 2370/2370 花括号 856/856 反引号 98
[5/5] 关键接口: 9/9 存在
RESULT: ALL OK
EXITCODE=0
```

（文件数会随并行开发变化，上面是跑这段时的真实输出，不必对齐。）

## 六、已知缺口（这些场景目前会漏）

1. **`pr-table` 不在覆盖内**：`history.html` 现在用的是 `pr-table`（不是 `m-table`），且用 `overflow-x:auto` 包裹。C1/C4 对它 SKIP，所以"历史战绩的表格在平板上要横滚"这个隐患目前是**已知未拦**。下一条最该补的就是这条：把断言从"m-table"泛化为"任何 table 在 ≤900px 都必须卡片化 + td 带 data-label"。
2. **CSS 变量未校验**：新加的 class 若引用了未定义的 `var(--xxx)`，浏览器静默失效，脚本看不出来（历史上踩过 `var(--mono)`）。
3. **JS 运行时不检查**：`node --check` 只查语法；函数名拼错、DOM id 不存在、`undefined.length` 都要真机或单测。
4. **极端文本长度**：不注入超长队名/联赛名，无法发现 12 个字的球队名把卡片撑开。
5. **`100vh`/`dvh` 兜底是否生效**：只确认写了 `100dvh`，不确认旧 Safari 回退顺序正确。
