import io
p="bizzoiro_client.py"; s=io.open(p,encoding="utf-8").read()
s=s.replace("_enrich_disk_lock = threading.Lock()\n","")
s=s.replace("        # 注意：这里必须先释放 _enrich_events_lock 再触发刷新，\n        # 否则 _refresh_enrich_events_async 内部再次加同一把非重入锁 → 死锁。\n","        # 刷新在后台线程里做，不阻塞本次请求。\n")
io.open(p,"w",encoding="utf-8",newline="\n").write(s)
print("locks:", s.count("threading.Lock()"), "refs:", s.count("_enrich_events_lock")+s.count("_enrich_disk_lock"))
