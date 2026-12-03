import io, re
p = "bizzoiro_client.py"
s = io.open(p, encoding="utf-8").read()

# 1) 去掉模块级锁：PA 用 fork 预加载 worker，模块导入时若别的线程正好持锁，
#    子进程会继承"已上锁"的 Lock，之后任何加锁操作永久阻塞。
s = s.replace("_enrich_events_lock = threading.Lock()\n",
              "# 注意：这里不能用 threading.Lock —— PA 以 fork 方式起 worker，\n"
              "# 锁若在构建进程里被持有，会被子进程继承成\"永久上锁\"，富化线程随即死等。\n")

# 2) _load_enrich_events_disk：去掉加锁，改成先占位（占位失败也立即释放）
s = s.replace("""            if lst and (time.time() - ts) < _ENRICH_DISK_TTL:
                with _enrich_events_lock:
                    if not _enrich_events_cache['list']:
                        _enrich_events_cache['list'] = lst
                        _enrich_events_cache['ts'] = ts""",
"""            if lst and (time.time() - ts) < _ENRICH_DISK_TTL:
                if not _enrich_events_cache['list']:
                    _enrich_events_cache['list'] = lst
                    _enrich_events_cache['ts'] = ts""")

# 3) _refresh_enrich_events_async：用普通标志位代替锁
s = s.replace("""    global _enrich_refreshing
    with _enrich_events_lock:
        if _enrich_refreshing:
            return
        _enrich_refreshing = True""",
"""    global _enrich_refreshing
    if _enrich_refreshing:
        return
    _enrich_refreshing = True""")

s = s.replace("""            if lst:
                with _enrich_events_lock:
                    _enrich_events_cache['list'] = lst
                    _enrich_events_cache['ts'] = time.time()
                _save_enrich_events_disk(lst)""",
"""            if lst:
                _enrich_events_cache['list'] = lst
                _enrich_events_cache['ts'] = time.time()
                _save_enrich_events_disk(lst)""")

s = s.replace("""        finally:
            with _enrich_events_lock:
                _enrich_refreshing = False""",
"""        finally:
            _enrich_refreshing = False""")

# 4) _cached_bz_events：读缓存不再加锁
s = s.replace("""    with _enrich_events_lock:
        cached = _enrich_events_cache['list']
        fresh = bool(cached) and (time.time() - _enrich_events_cache['ts']) < _ENRICH_TTL
        if fresh:
            return cached
    _load_enrich_events_disk()
    with _enrich_events_lock:
        cached = _enrich_events_cache['list']""",
"""    cached = _enrich_events_cache['list']
    if cached and (time.time() - _enrich_events_cache['ts']) < _ENRICH_TTL:
        return cached
    _load_enrich_events_disk()
    cached = _enrich_events_cache['list']""")

io.open(p, "w", encoding="utf-8", newline="\n").write(s)
print("remaining lock refs:", s.count("_enrich_events_lock"))
