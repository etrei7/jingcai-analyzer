import io
p = "AGENTS.md"
s = io.open(p, encoding="utf-8").read()
add = """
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
"""
if "场外富化（Bzzoiro）的并发铁律" not in s:
    io.open(p, "w", encoding="utf-8", newline="\n").write(s.rstrip("\n") + "\n" + add)
    print("appended")
else:
    print("already present")
