# AGENTS.md

竞彩足球分析应用（Flask + 前端直连竞彩 API）。本文件记录**改动本项目时必须遵守的约定**。

## 推送前自检（必跑）

任何改动后、推送前，务必运行：

```bash
python tools/selfcheck.py
```

必须输出 `RESULT: ALL OK`（退出码 0）。它检查：
1. 所有 `*.py` 语法（`py_compile`）
2. 所有 `*.py` 是否含损坏字符（U+FFFD / 私用区 U+E000–U+F8FF）
3. 所有 `*.py` 顶层是否有**重名函数/类**（同名后者会静默覆盖前者）
4. `templates/index.html` 最后一个 `<script>` 的圆括号/花括号/反引号是否配平

**改动分析/结算逻辑时，另跑回归测试**（无需数据库/网络）：

```bash
python tools/test_logic.py
```

覆盖：数学模型归一化（泊松/Dixon-Coles/去水/凯利）、各玩法结算（1X2/AH/CS/HTFT）、半全场赔率反推、串关组合、缺字段/None 不崩。必须 `RESULT: ALL OK`。

**改动展示层（`/api/analyze` 聚合字段、首页面板）时**，另跑两条离线检查：

```bash
python tools/test_edge_board.py     # Edge 差值榜口径：已开赛剔除、赔率/概率/凯利门槛、排序、同类场次命中率注入
python tools/test_calibration_ci.py # 命中率 Wilson 95% 置信区间 + ROI 置信带：边界/单调性/降级透传
node tools/check_edge_board_ui.js   # index.html 内联脚本可否解析 + renderEdgeBoard 渲染（stub DOM，不需要浏览器）
```

> 置信区间用 Wilson 解析式而非 bootstrap：本机与 PA 免费版都没有 numpy，解析式无抽样假设、可直接算，
> 且与 `segment.n` 一一对应。ROI 带由命中率区间经分层平均赔率线性换算，不额外引入第二层抽样。

> 这些检查源自真实事故：`api_football_client.py` 曾因"换行丢失 + 损坏字符"导致 `SyntaxError`，模块**始终无法导入**，API-Football 富化静默失效很久无人察觉。

**改动缓存、校准、后台线程时**，另跑：

```bash
python tools/test_calibration_ctx.py   # 构建线程是否自带 app context + 校准失败结果是否被错误缓存
```

**改动数据源时间字段（Bzzoiro `event_date` 解析、场次编号、已开赛过滤）时**，另跑：

```bash
python tools/test_bzzoiro_time.py   # UTC->北京时间、竞彩销售日(date)、周四001 编号、started 一致性、已开赛过滤
```

> 时间字段口径：Bzzoiro 的 `event_date` 是 UTC ISO，必须落成 `date`（**竞彩销售日**：凌晨 12 点前开赛的场次归前一天）+ `commence`（带 +08:00 的真实开赛时刻）。
> 只写 `match_time` 会让 `match_time_util.started()` 永远判“未开赛”，已开赛场次会被继续推荐（2026-11-26 事故）。
> 编号按销售日分组 + `DAY_NAMES[(weekday+1)%7]`，否则会整体错一天（周四的场次被叫成“周三​001”）。

## 部署

- 线上：PythonAnywhere（`https://LS7.pythonanywhere.com`），源码在 `/home/LS7/jingcai-analyzer`。
- 本机**无 git**（推送用 GitHub Contents API）。
- 服务器拉取**必须清代理**（默认代理已失效）：
  ```bash
  cd ~/jingcai-analyzer && git -c http.proxy= -c https.proxy= pull
  ```
  拉取后到 **Web → Reload**，浏览器 **Ctrl+F5**。

## 关键约束与坑（务必避免）

- **竞彩官方数据**：服务器端直连 `sporttery.cn` 会 **403**（白名单限制）。竞彩数据只能由**浏览器前端直连** `webapi.sporttery.cn`（需 `Referer: https://m.sporttery.cn/`）。后端 `cache` 只走 Bzzoiro。
- **前台只展示竞彩官方场次**：`index.html::refreshData` 仅用竞彩直连结果渲染（`jc.length>=1` 即展示）；
  取不到竞彩时调用 `renderNoJingcai()` 显示空状态并继续后台等待，**绝不回退**到 Bzzoiro/模拟场次；
  无竞彩即视为无数据（推荐/价值盘/回测面板均置空）。系统设置已移除 Bzzoiro 数据源开关。
- **竞彩场次结合 Bzzoiro 备用源分析**（`/api/analyze` 竞彩路径）：
  ①`enrich_jingcai_matches` 富化伤停/裁判/天气/状态/排名/AI预览；
  ②`fetch_predictions`（300s 缓存）按 `bz_event_id` 映射为 `pred_map` 传给 `analyze_matches`
  （期望进球/概率/信心/predicted_result 均生效）；
  ③`odds_tracker` 初盘→即时；④国际盘 `intl_value`；⑤`rankings.enhance_matches` 排名。
  即"展示只用竞彩，分析结合 Bzzoiro"。
- **禁止用 PowerShell 以字面 `\n` 写 Python/JS 文件**：会破坏换行与中文编码，产生语法错误或损坏字符。
- **前端 JS 禁止嵌套模板字符串**（反引号套反引号）：会让整段 `<script>` 解析失败、页面全白。
- 所有对 `*.py` / `templates/*.html` 的写入都应保持 **UTF-8（无 BOM）**；`backtest.py` 现存 BOM 属历史遗留，改动时建议去掉。
- 数值展示防呆：赔率/赔率类字段做 `toFixed`/运算前先判空或转数值（`(odds||0)`），避免 `undefined.toFixed()` 报错。
- `analyze_single_match` 末尾的 cleanup 会 **pop 字段**；前端用到的字段（如 `travel_distance_km`、`ai_preview`）**不要**加入该删除列表。
- 后台任务/定时任务耗时操作要并发或加缓存，避免阻塞 PythonAnywhere 单 worker。

## 数据可信度红线（2026-11-23 审计后新增，改动时不得回退）

审计全文见 `docs/AUDIT-2026-11-23.md`。以下四条是"战绩面板能不能信"的底线：

1. **前视防护**：已开赛（`m['started']` 或 `status in ('live','finished')`）的场次**禁止写入** `bt_bets`。
   入口在 `data_pipeline.record_jingcai_plays`、`value_engine.record_value_picks`（`parlay_tracker` 同理）。
   否则赛后刷新页面会用已知赛果"预测"，命中率虚高。
2. **估算赔率不得进串关**：模型推算的赔率（`estimated=True`）只作参考，
   不得用于 `combo_odds`/返奖展示；方案 `_build` 返回 `actionable=False` 时前端不显示"投X返Y"。
   官方盘口判定一律用 `hcp_pick['source'] == '官方盘口'`、`tg_pick['source'] == '竞彩官方'`。
3. **结算必须能消歧**：队名兜底匹配时用 `_pick_by_date()`（±3 天窗口，多候选无日期则放弃结算）；
   `bt_bets` 结算时写入比分快照（`home_score/away_score/home_score_ht/away_score_ht`），
   没有比分的事后无法区分"模型错"还是"结算错"。
4. **统计口径**：`compute_summary` 的 `total` 只算市场口径（非 estimated）、`period` 真正过滤 `settled_at`、
   void 单独计数不进 loss；`calibration` 的盈亏平衡率用 `mean(1/odds)` 而非 `1/mean(odds)`。
5. **没有状态就不许结算**：`bizzoiro_client` 的 `GET /events/{id}/` 对**未开赛**赛事也返回 200，
   且 `home_score/away_score` 默认 0-0。任何"按 ID 补查赛果"的路径必须先过
   `data_pipeline.is_finished_event(ev)`（无 `status` 字段一律不放行），否则会把没踢的比赛按 0-0 平局入账。
   2026-11-23 前线上 90 天内有 5759 条注单因此被判错（占 47%），用 `resettle_recent()` 重算修复；
   重算入口是 `instance/RESETTLE` 文件标记（PA console 的 env 没有 `BZZOIRO_API_KEY`，
   只能在 webapp 进程里跑），报告写 `instance/resettle_report.json`。

去重键用 `data_pipeline._dedupe_key()`：竞彩编号（`周一001`）带**周日期戳**，避免每周 001 重排后
把新一周场次静默吞掉；`backtest.record_prediction` 对编号类 ID 只与近 3 天记录比对。

JSON 落盘统一走 `atomic_json.dump()`（临时文件 + fsync + `os.replace`），避免进程被杀留下半截文件。

`/health` 会暴露 db 探活、`bt_bets` 行数、instance 可写性；任一项异常返回 `status='degraded'`。

## 本地跑起来（无 git、无 venv 时的临时办法）

```powershell
# 依赖装到工作区 venv（不要在项目里留 .venv，PA 也不需要）
python -m venv <workspace>\venv-jingcai
<workspace>\venv-jingcai\Scripts\python.exe -m pip install -i https://mirrors.aliyun.com/pypi/simple/ Flask==3.0.0 Flask-SQLAlchemy==3.1.1 APScheduler==3.10.4 requests==2.31.0
$env:PORT='5057'; $env:DATABASE_URL='sqlite:///<workspace>/tmp_test.db'   # 用临时库，别动 instance/jingcai.db
<workspace>\venv-jingcai\Scripts\python.exe app.py
```

注意：`tools/selfcheck.py` 在 venv python 下会因 `__pycache__` 写入被拒而误报 FAIL，
**自检一律用系统/DASH 自带的 python**（`py_compile` 需要写 pyc）。

线上定时任务不要再依赖进程内 APScheduler（PA 免费版会卸载 worker），改用
`tools/daily_job.py --task pipeline|news|settle`，在 PA **Tasks** 页配 cron 触发。

**免费账户没有 Tasks 功能**（PA API 实测返回 403
`Scheduled tasks are not available on free accounts`），因此线上默认走
`maintenance.py` 的「请求驱动维护」：访问 `/` 或 `/api/data` 且距上次维护超过
`MAINT_INTERVAL_HOURS`（默认 6 小时）时，后台线程补跑一次
`settle_finished()` + `news_ingest.refresh()`；`/health` 的 `maintenance` 字段
展示 `enabled/interval_hours/last_run/running`，可用 `MAINT_ENABLED=0` 关闭。
升级付费账户后可在 Tasks 页添加 `tools/daily_job.py`，两者可共存（幂等，靠去重键）。

## 数据源

- **Bzzoiro**（后端可访问）：赛事、赔率、伤病、裁判、天气、AI 预览、积分榜等。
- **API-Football**（`API_FOOTBALL_KEY`）：积分榜排名/状态/主客场/净胜球（免费版 100 次/天，已做内存缓存与限流降级）。
- **国际博彩公司赔率**（Bzzoiro `/odds/`，`market=1x2|asian_handicap|double_chance|draw_no_bet`）：用于"国际盘口对比/价值差"。注意单次返回**硬上限 50 条**。
- **赔率变动懒加载**（`bizzoiro_client.fetch_odds_movement_for_matches` → `/api/odds-movement?ids=`）：
  前端**首屏后**按 `bz_event_id`（没有时退回 `raw_event_id`）批量取「初赔→即赔」趋势（最多 12 场），
  只返回轻量字段 `{trend, total, pressure_side}`；每场 120s 缓存 + 空值负缓存，避免页面 60s 自动刷新时重复打上游。
  注意：Bzzoiro 只认数字事件 ID，竞彩编号（如「周一001」）查不到数据，必须用 `bz_event_id`。
  ⚠️ 该函数名被 `app.py` 按名导入——改名必须同步 `app.py`，否则接口会静默返回 `success:false`。
- **官方首发（Phase 2）**：`lineup_client.py` 用 API-Football `/fixtures/lineups`，**仅开赛前 120 分钟**内、
  **严格匹配**（联赛 + 日期 + 主客双队名）才展示；后台线程拉取 + 10 分钟缓存；受额度/限流保护。
  **只读展示**（阵型/首发），不改方向；命中后 AI 预览标注"官方首发已确认"。接口 `/api/lineup`。
- **资讯（RSS，Phase 1）**：`news_ingest.py` 抓 Sky/BBC/Goal/ESPN 的 **RSS**（不抓正文），
  关键词分类（伤停/停赛/轮换/主帅/首发）→ 队名匹配（`team_names` + `team_alias`）→ 存
  `instance/news_cache.json`。`apply_to_matches` 对分析**只做保守降级或提示**（预测方伤停/停赛
  不利才降级，不改方向）；`scheduler.refresh_news` 每 15 分钟刷新；接口 `/api/news`、
  `POST /api/news/refresh`。前端比赛卡「资讯」区展示。无网络/无信号时静默失效。
  分析请求时 `news_ingest.ensure_fresh_async` 会在缓存过期时**后台刷新**（不阻塞）；
  `daily_report` 把匹配到的资讯标题写入总结的「场外因素」段（`daily_report['news']`）。
  匹配规则 `_fixture_ok`：新闻要么只提到 1 支已知球队，要么同时提到本场 2 支球队才采纳；
  且**队名只从标题前 48 字**识别（正文/摘要/标题后半句常提对手，会误挂），避免误挂。

## 回测闭环

- 表 `bt_*`（`odds_snapshots` / `bets` / `summary`），定时任务见 `scheduler.py`。
- 结算按 Bzzoiro `match_id` 精确查；流水线 `data_pipeline.run_full()` 采集+结算。
- **结算覆盖率**：`data_pipeline.settle_finished()` 构建「事件ID + 队名」双索引
  （近 7 天 `fetch_finished_events` + 数字ID并发补查），ID优先、队名兜底，
  竞彩编号场次也能闭环。`record_jingcai_plays` 无 `bz_event_id` 时用竞彩编号记录（靠队名结算）。
  `backtest.settle_bet` 已不再被调用，保留作 API 兼容。
- **超期作废**：`data_pipeline.expire_stale(days=7)` 把超 7 天仍无赛果的待结算 bet/parlay
  标记 `outcome='void'`（pnl=0），保持统计口径干净；在 `run_full` 中调用。
- **队名别名学习**（`team_alias.py`，存储 `instance/team_aliases.json`）：结算命中同场时，
  用 `learn(事件名, 记录名)` 自动登记「英文→中文」别名（含小写键，上限 5000）；
  `canon()` = `TEAM_NAME_CN` + 学习别名。`backtest._cn`、`settle_finished`、`daily_settlement`、
  `_filter_by_jingcai`、`parlay_tracker._key` 均已改用它，持续提升队名兜底结算率。
- 战绩汇总 `compute_summary` 有 60s TTL 缓存，结算后调 `clear_summary_cache()`。
- **历史预测结算**（`scheduler.daily_settlement`）：数字 `raw_event_id` 按 Bzzoiro 事件ID精确查；
  竞彩编号（如「周日001」）走 `bizzoiro_client.fetch_finished_events()` 拉近几日已完赛事件按队名
  规约匹配。解决竞彩预测永远「待验证」的问题。`history._save_history` 有 3000 条容量上限。
- **只统计竞彩官方场次**：`bt_bets.jingcai` 标记 + `_migrate_bt_bets` 自动加列。
  前端 `/api/analyze` 处理竞彩场次时经 `data_pipeline.record_jingcai_plays` 写入（用 `bz_event_id`
  赛后结算），并按 (match_id, play_type) 去重。`compute_summary(jingcai_only=True)` 只聚合竞彩记录；
  `data_pipeline.run_pipeline` 已停用 Bzzoiro 全量采集。旧非竞彩记录保留但不计入战绩（可恢复）。
- **价值盘引擎**（`value_engine.py`）：以国际锐盘去水概率为基准、Dixon-Coles 在对数几率空间
  校准，`edge = p×竞彩赔率−1 ≥ 2%` 才推荐，分数凯利(1/4, 上限5%)定注。
  权重**自适应**：`get_weights()` 按已结算竞彩样本量把锐盘权重在 0.9→0.6 间调整（缓存 300s）；
  概率**等渗校准**：`get_isotonic()` 用已结算 VAL 样本(≥200)做 PAVA，否则恒等（缓存 300s）。
  **错配防护**：锐盘与竞彩隐含概率差异 >25pp 时视为事件错配、放弃该场价值盘（避免 +100% 假价值）。
  记录为 `bt_bets.play_type='VAL'`（判定同 1X2），`/api/value-stats` 出 ROI + Brier/log-loss + 权重。
  参数（阈值/凯利/边界）为保守默认，样本足够后可用最大似然拟合。前端「价值盘·锐盘基准」区。
- **信心分级 + 同类场次校准**（`calibration.py`）：按已结算竞彩场次统计
  ①各信心等级 ②`玩法|赔率区间`分段 ③联赛 的命中率 vs 盈亏平衡(1/平均赔率)；
  样本足够(等级≥50/分段≥30)且优势<-5pp 时**自动降级**（高→中→低，只降不升）。
  `apply_calibration` 在 analyze 后调用，返回的 `seg_bad` 会让串关排除该场；
  `/api/calibration` 出 buckets/segments/leagues 供前端展示。`bt_bets` 增 `confidence_level`/`league`。
- **价值覆盖**：`analysis.py` 给每场打 `overpriced`（推荐方向竞彩赔率相对锐盘 edge≤-3%）标记，
  串关的稳胆/高信心/双确认方案**排除 overpriced 场次**；AI 预览会提示"价值不足"。
- **单场多玩法独立回测**：竞彩记录 1X2/AH/TG/HTFT（真实赔率）与 CS（估算）。
  官方盘口来源：`hhad`→AH、`ttg`→TG(`analysis._tg_from_official`/`result.tg_pick`)、
  `hafu`→HTFT；非官方(模型)推算的一律 `estimated=True`，不计入 ROI 但计命中率。
  `backtest._eval_play` 支持 TG 精确进球结算（`'7+'`=≥7）。
- **基本面改判约束**：仅当基本面强信号且目标方向赔率 ≤2.8 时才允许改判；目标为高赔冷门时
  只降信心、不改方向（回测显示"改判到高赔"是 1X2 命中率崩塌的主因）。
- **已开赛场次剔除**：`match_time_util.started()`（`hour<12` 视为次日凌晨）——串关、价值盘、
  单项总进球、每日总结都会跳过已开赛场次；比赛卡显示「已开赛」。`/api/backtest/diag` 供数据体检。
- **今日分析综述**：`daily_report.py::build_report(analyzed, recs, value_recs, stats)` 把当前结果聚合成
  `daily_report`（计数 / 稳健方案 / 价值机会 / 需回避 / 场外因素 / 风险提示 / 一句话结论），
  随 `/api/analyze`、`/api/data` 返回。**独立页 `/daily`**（`templates/daily.html`，导航「每日分析」）：
  前端直连竞彩 → POST `/api/analyze` → 渲染 `daily_report`，每 60 秒自动刷新（页面隐藏暂停）。不落库。
  `daily_report['text']` 为**可直接阅读/复制的整段分析总结**（`_build_text` 生成；页面「复制总结文本」）。
  `_ANOMALY_EDGE=50`：正期望 >50% 视为**数据异常**（多为国际盘错配），归入「回避」、
  不计入「价值机会」（`value_valid_count`）。
  价值项带 `contra`（与推荐方向相反，文本会提示"勿与本场推荐混买"）；回避项带 `direction`
  （默认指"推荐方向"，不代表整场不可看）。
  首屏后 **8 秒自动补刷一次**（`coldRetryDone`），消除国际盘/价值盘的后台预热空窗。
  **05:30 浏览器通知**：/daily 页可开启，05:30~06:30 窗口内（每天一次）先 `refresh()` 再弹 Notification；
  需页面保持打开且授权通知（localStorage `dailyNotify`/`dailyNotifyLast`）。服务端无法定时推竞彩（拿不到场单）。
- **资讯/首发 A/B 对比**：`bt_bets.news_flag` / `lineup_flag` 记录推荐时是否已有信号；
  同一 (match_id, play_type) 重复记录时会把更完整信号**补写到已有行**（仍保持去重）。
  `backtest.ab_summary()` + `/api/ab-test` 对比「有资讯 / 有首发 / 有任一 vs 无」的命中率、
  ROI、盈亏；前端回测区「A/B 对比」面板。用于量化 Phase1/2 是否真有增量。
- **串关级追踪**：表 `bt_parlays`，逻辑在 `parlay_tracker.py`（`record_parlays` 记录 /
  `settle_parlays` 结算 / `parlay_summary_cached` 汇总，60s TTL）。单场命中率≠串关命中率。
  结算任一腿未中即整套未中；腿的结算玩法/pick 由 `analysis.py::_infer_leg_meta` 从 option 推断
  （新增盘口串关选项时需同步该函数与 `parlay_tracker.eval_leg`）。接口 `/api/parlay-stats`。

## 死代码（已清理）

以下无引用函数**已删除**（经 AST 静态分析 + 本地 `import app` / test_client 验证无碍）：

- `bizzoiro_client.py::_format_time`、`fetch_actionable_results`、`fetch_same_odds_stats`、`_monte_carlo_same_odds`
- `analysis.py::_goal_distribution`、`_stable_random`
- `jingcai_scraper.py::_get_share_token`
- `backtest.py::persist_summary`
- `history.py::verify_prediction`

新增删除：
- `models.py::Match` / `Recommendation` / `TeamStat`（旧表模型，全站无引用；仅保留 `db`）
- `config.py::REFRESH_INTERVAL`（未使用）
- `templates/index.html::fetchData`（未调用）

重写（非删除）：
- `app.py::_filter_by_jingcai`：由「联赛+顺序」硬匹配改为**按队名规约精确匹配**（主客队名都需匹配）。
  仅当 `jingcai_list` 提供含队名的 dict 条目才匹配；旧 `[id, league]` 格式跳过，避免错配。

保留（有意）：
- `odds_tracker.py::track`（已被 `track_many` 取代，保留作 API 兼容）
- `scheduler.py::warmup_cache`（手动预热入口）
- HTTP 接口 `/api/realtime`、`/api/team-data`、`/api/jingcai`、`/api/jingcai-token`
  （前端未调用，但属对外 API 面，保留以防外部集成依赖）

> 注意：`data_generator.generate_matches` 经 `from data_generator import generate_matches as generate_mock_matches` **别名导入**使用，**不可删**（静态分析会误报为未引用）。

## 玩法级专业评估 + 推荐闸门（2026-11-23 新增）

- `play_review.py::review(period)`：每种玩法单独评估——命中率 + **Wilson 95% 置信区间**、
  盈亏线 `mean(1/赔率)`（不是 `1/平均赔率`）、`edge = 命中率 − 盈亏线`、二项 z 检验 p 值、
  按投注额加权的 ROI 及近似置信区间、月度序列、近 30 天 vs 之前对比、样本量分级（A≥300/B≥100/C≥30/D）。
  结论只有三档：`usable` / `watch` / `pause`，另有 `reference`（估算赔率玩法）与 `insufficient`（样本不足）。
  接口 `/api/play-review?period=all|30d|90d|7d`；前端在「历史战绩 → 历史预测回测 → 玩法专业评估」。
- `reco_policy.py::apply_policy(parlays, tg_recs, val_recs)`：读 `play_review`（缓存 30 分钟），
  `pause`/`reference` 的玩法**不进推荐列表**，被移除的记进 `suppressed` 供前端解释；
  `insufficient` 保留但附「样本不足、仅小注观察」提示。`/api/data`、`/api/analyze`、`/api/daily`
  三处返回体都带 `policy` 字段；`daily_report.build_report(..., policy=...)` 会把移除原因写进 risk_notes。
  **顺序约束**：必须先记录回测（保留证据）再过滤展示，否则被过滤的推荐会从证据里消失。
- 信心口径修复：`analysis.py` 的「语义一致性」段现在按**被推荐选项**的赔率封顶
  （`confidence_score ≤ 1/该选项赔率`），并把 >2.2 赔率的高信心降为中——避免「推荐 2.6 的冷门却标高信心」。
- 半全场结算：`data_pipeline._ht_scores(ev)` 兼容 `home_score_ht`、`ht_home`、`score.halftime` 等形态；
  取不到半场比分时仍是 `void`（历史 269 条全 void 即此原因，不要用"全场比分"冒充半场）。
- 回归测试：`tools/test_play_review.py`（26 条断言，覆盖 Wilson 边界、盈亏线、判定三档、估算玩法）。
  跑法同 `tools/test_settle_offline.py`（用 venv 解释器 + `PYTHONDONTWRITEBYTECODE=1`）。

## 模型内核（2026-11-24 起）

- `model_core.py` 是唯一的 1X2 与 λ 来源：Dixon-Coles 泊松，λ 来自历史比分，赔率只按 weight 融合（默认 0.20）。
- 参数文件在 `instance/model_params.json`，由 `maintenance.py` 的 `MODEL_REFRESH` 标志触发重建；重建要联网拉比分，只能在 webapp 进程里跑（PA console 没有 BZZOIRO key）。
- `MODEL_EVAL` 标志跑时间切分验证（`holdout_eval`），用验证选出的 reg 与 league_effects 重建线上参数，结果写 `instance/model_eval.json`。
- 选题在 `analysis._pick_by_ev()`：按凯利分数排序，赔率 ≤8、概率 ≥10%、f>1% 才算正期望；不满足标 `no_bet`，只展示不推荐。
- 模型验证分两级：`MODEL_EVAL`（单次 80/20 时间切分）与 `MODEL_WF`（滚动起点 4 折，写 `instance/model_wf.json`）。改了 `model_core.py` 的训练/评分逻辑后两者都要重跑，且 `model_wf.json` 的 `robust` 必须为 true 才算通过；基线一律用「每场所在联赛的基率」，不用全局基率（否则结论虚高）。
- 不要退回"信心 = 1/最低赔率"：那是循环口径，已被审计否掉。

## 场外富化（Bzzoiro）的并发铁律（2026-11-30）

- **禁止在这条链路上用 `threading.Lock`**：PA 以 fork 方式起 worker，模块导入时若有线程持锁，
  子进程会继承"已上锁"的互斥量，之后 `_load_enrich_events_disk` / `_cached_bz_events` 永久阻塞，
  线上表现就是 `/api/analyze` 卡满 20s、富化恒 0 场（2026-11-30 事故根因）。
  现在缓存读走普通 dict 赋值，刷新用布尔标志位，最坏情况是重复拉一次数据。
- `_enrich_disk_loaded` 必须**读完磁盘之后再置 True**；先置位会让并发请求看到"已加载但列表为空"。
- `instance/bz_events.json` 是富化赛事快照（TTL 3 小时），worker 冷启动靠它恢复；
  `/health` 的 `enrich.mem_len / disk_loaded / disk_age_sec` 用来判断是缓存没热还是上游没数据。
- 正常情况 `/api/analyze` 应在 3~6 秒返回（`enrich.sec` 同理）；20s 预算只是兜底，
  一旦看到 `timed_out: true` 且 `matched: 0`，先查 `_enrich_disk_loaded` 与锁，而不是怀疑数据源。
- `/health` 同时给 `bzzoiro`（历史拼写）与 `bizzoiro` 两个字段，探测体含 `base_url/key_len/code/error`。

## 双机协作与发布纪律（2026-12-03）

背景：两台电脑都直接向 GitHub `main` 推送，`AGENTS.md` 与 `templates/index.html` 已被互相覆盖过多次
（「模型验证分两级」那条规则就丢过一次）。`release_push.py --apply` 是 GitHub Contents API 逐文件 PUT，
**PUT 不带冲突校验**：远端文件在这期间被别人改过，会被静默覆盖。以下为硬约束。

### 1. 推送前必须先跑 preflight

脚本在工作区目录 `C:\Users\HP\Documents\deepseek-harness\default-workspace\preflight_push.py`：

```
python preflight_push.py --files app.py,analysis.py,AGENTS.md
```

- 它先 GET 远端 contents 取 sha 与内容，再算本地 blob sha（`sha1('blob %d\0' + data)`）比对。
- 表头固定为 `file / remote_sha / local_sha / state`，`state` 取 `ok | conflict | new`。
- 退出码：`0` 可推；`1` 无 `GITHUB_TOKEN`（只做只读比对）或限流/网络错误；`2` 检测到远端有他人改动。
- 退出码非 0 **不得**继续 `release_push.py --apply`。`--force` 只在确认"远端那次改动就是我自己在另一台机器上推的"
  之后使用，并在提交说明里写清原因；不确定就停下来问。

### 2. 冲突处理：谁改的模块谁负责合并

- 检测到冲突时，由**改动该文件/模块的人**负责把两边改动合并进同一份文件，按函数/段落逐块合，双方的改动都不能被整段丢弃。
- **禁止整文件覆盖**：不允许用"我本地这份比较新"为由直接 PUT 整个文件；也不允许 `git checkout --ours/--theirs` 式的一刀切。
- 合并后本地跑 `tools/selfcheck.py`（5 项全 OK）再重跑 preflight，直到 `state` 全部 `ok`。
- 公共文件（`AGENTS.md`、`templates/index.html`、`app.py`）冲突时优先保留双方新增条目，只对真正矛盾的同一行做取舍。

### 3. AGENTS.md 只允许追加，不允许重写

- 新规则一律**追加到文件末尾**（按日期起节），不重排、不删减、不"顺手整理"他人写下的条目。
- 需要修正旧条目时，新增一条注明「修正某日某条」，保留原文，让历史可追溯。
- 这条同样适用于 `docs/AUDIT-*.md`：审计文档只增不改。

### 4. 模型验证分两级（此前被覆盖丢失，此处补回）

模型验证分两级：`MODEL_EVAL`（时间切分，单次 80/20，写 `instance/model_eval.json`）与
`MODEL_WF`（滚动起点 4 折，写 `instance/model_wf.json`）。改了 `model_core.py` 的训练或评分逻辑后
**两者都要重跑**，且 `model_wf.json` 的 `robust` 必须为 `true` 才算通过；
基线一律用**每场所在联赛的基率**，不用全局基率（否则结论虚高）。

### 5. PythonAnywhere 侧

`pa_upload.py --reload` 是整文件覆盖上传，同样先过 preflight（至少对 `app.py`、`analysis.py` 跑一遍），
避免把刚被合并掉的旧版本又推回线上。

### 免费版「空闲后访问卡死 499」与自愈（2026-12-29 追加）

- 症状：站点空闲一段时间后，外网请求 499（约 180s 后断开，access.log `response-time≈180`），
  而 error.log 里 APScheduler 的定时日志照常每 15/30 分钟在打（worker 还活着），Flask 内没有任何请求日志；
  `/ping`、`/health`、首页全部超时。2026-12-21 / 12-28 / 12-29 都是同一种（PA 平台侧问题，不是我们的代码）。
- 恢复：到 PA **Web → Reload**，或
  `POST https://www.pythonanywhere.com/api/v0/user/LS7/webapps/ls7.pythonanywhere.com/reload/`
  （header `Authorization: Token <PA token>`）→ 约 30~60s 后恢复；reload 若回 409 `slow_startup_error` 再 POST 一次即可。
- 自愈：GitHub Actions 的 `site-watchdog`（每 3 小时，cron `30 */3 * * *`）与 `daily-snapshot` 都会先跑
  `tools/ci_ensure_awake.sh`：`/api/data` 探活失败 → 调 PA reload API → 再探活。
  token 存在仓库 Secret `PA_API_TOKEN` 里（**不要写进代码或仓库**）。
- GH Actions 的 schedule 实测经常延迟数小时（曾延迟 8 小时才跑），所以自愈不是即时的；
  用户报「打不开」时先手动 reload 最快。


## 资金曲线 / CLV / 写接口鉴权（2026-12-03 追加）

- 新增 `equity.py`（资金曲线与回撤）与 `clv.py`（收盘价对比），分别由
  `GET /api/equity`、`GET /api/clv` 暴露；历史战绩页在「玩法专业评估」上方渲染
  「资金曲线与收盘价（CLV）」一栏，数据缺失时如实说明缺什么，不用 0 冒充结果。
- 口径：`equity` 只统计 `jingcai=True` 且非估算、outcome in (win, lose) 的注单；
  `summary.max_drawdown_pct` 是逐注真回撤，`points[].drawdown_pct` 是按日收盘回撤，
  前者一定不小于后者，别把两个数混着比。
- `clv` 需要「下注时赔率 + 临场收盘赔率」成对存在，覆盖率低时 `available` 可能为
  False 并给 `reason`，这是诚实降级，不要为了好看去估算收盘价。
- `POST /api/backtest/run` 现在是**写接口**：必须配置环境变量 `BT_RUN_TOKEN`，
  请求带 `X-Admin-Token`（或 `?token=`）且匹配才执行；未配置时一律 403（fail-closed）。
  不要在代码里写默认令牌。
- `bt_bets` 新增 `model_version` / `model_weight` 两列，`_migrate_bt_bets()` 会自动补列；
  旧记录留空归入「未标注」，不参与按版本的优劣比较。
- 回归：`tools/test_equity_clv.py`（venv 解释器跑）覆盖空库、两日曲线、估算/非竞彩
  噪声排除、版本过滤、period 过滤与 CLV 缺价降级；跑完退出码必须为 0。

## HTTP 重试 / 缓存单飞 / 异步回测 / 概率分档（2026-12-03 追加）

- **所有第三方 HTTP 走 `http_client.get`**：默认超时 8s、重试 2 次、指数退避（带抖动），
  只重试网络异常与 408/425/429/5xx；4xx 立即抛 `HttpError`（配置错误要快速暴露）。
  需要测试替换 `requests` 的模块（如 `bizzoiro_client`）要把自己的 `requests` 传进去：
  `http_client.get(url, module=requests, ...)`，不要改成全局 Session——PA 是 fork 起
  worker，模块级连接池/锁在 fork 后是隐患。
- **`cache.get_data` 用时间租约做单飞**（`_claim('build')` / `_release('build')`），
  不用 `threading.Lock`。拿不到租约：有旧缓存复用旧的，没有就最多等 3 秒再看一次。
  改缓存逻辑时不要重新引入模块级锁。
- **`POST /api/backtest/run` 已是异步**：立刻返回 `202 + {job_id, poll}`，任务在后台线程跑
  （stage: pipeline → settle-history → equity），用 `GET /api/backtest/run/status?job_id=`
  轮询，状态 `running/done/error`。同一时刻只允许一个任务（重复提交返回 409 + 已有 job_id）。
  两个接口都受 `BT_RUN_TOKEN` 保护。
- **`GET /api/model-calib`** 读 `instance/model_calib.json`（`MODEL_CALIB` 标志触发，
  用线上参数做样本外分档），没有则退回 `instance/model_eval.json` 的 `calibration`。
  不要在这个接口里现算——构建数据集要联网拉上千场比分。
- 回归：`tools/test_http_client.py`（HTTP 重试，runtime python 跑不了 requests，用 venv）、
  `tools/test_cache_job.py`（缓存单飞 + 异步任务 + model-calib，venv 跑）。

## 单 worker 铁律（2026-12-04，事故后追加）

PythonAnywhere 免费版 webapp **只有一个 uWSGI worker**（日志 `spawned uWSGI worker 1 (pid: N, cores: 1)`）。
一个请求卡住 = 全站排队 300 秒 → harakiri 杀 worker → 用户看到"网站一直在加载"。

硬性约束：

1. **请求线程里只做轻活**：读内存/读文件 + 返回。禁止在请求里：现场序列化大 payload、
   同步抓上游、构建缓存、拟合模型、跑上千条结算。
2. **`/api/data` 只许 `send_file(instance/payload.json)`**。快照由后台构建线程用
   `atomic_json.dump` 写好；没有快照就立刻回 `warming`，绝不回落到"同步抓上游"。
   历史事故就是这个回落路径把整站拖死的。
3. **禁止模块级 `threading.Lock`**（PA 用 fork 起 worker，子进程会继承已上锁的互斥量，
   之后所有 `with lock:` 永久阻塞）。单飞一律用时间租约（见 `cache._claim/_release`）。
4. **长任务必须带超时且 `shutdown(wait=False)`**：`ThreadPoolExecutor` 用
   `fut.result(timeout=…)`，超时后 `_ex.shutdown(wait=False)`，否则 `with` 退出会等线程跑完。
5. **`/api/analyze` 的阶段标记**：日志里有 `[an] 富化前/富化后/赔率追踪后/…` 的
   `+x.xs`，出问题先看这份时间线定位是哪一段。`ENRICH_BUDGET_SEC` 默认 **4** 秒。
6. 目标：任何页面/接口 p95 < 8 秒。超过就说明又把活放回请求线程了。

排查入口：`/health`（`maintenance.last_run`、`enrich`、`bizzoiro`）、
`var/log/…error.log` 里的 `[an]` 与 `[slow]`（≥5 秒的请求会打一条 `[slow]`）。
