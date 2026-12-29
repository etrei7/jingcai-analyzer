#!/usr/bin/env bash
# 确保站点可访问（/api/data 返回 200）；若不可达则调用 PythonAnywhere API 重载 web app 后重试。
#
# 背景：PA 免费账号的 web app 空闲一段时间后，会出现「worker 其实还活着（APScheduler 日志照常打），
# 但外网请求再也到不了 Flask」的情况：访问日志是 499（约 180s 后断开），error.log 里没有任何请求记录，
# 只有手动 Reload 才能恢复（2026-12-21、2026-12-28、2026-12-29 均如此）。
# 本脚本被 GitHub Actions 的定时任务调用：探活失败 -> POST PA reload API -> 再探活。
#
# 需要仓库 Secret: PA_API_TOKEN（PythonAnywhere API token，Authorization: Token ...）
# 可选环境变量: SITE / PA_USER / PA_DOMAIN / OUT
set -u

SITE="${SITE:-https://ls7.pythonanywhere.com}"
PA_USER="${PA_USER:-LS7}"
PA_DOMAIN="${PA_DOMAIN:-ls7.pythonanywhere.com}"
OUT="${OUT:-/tmp/data.json}"
API="https://www.pythonanywhere.com/api/v0/user/${PA_USER}/webapps/${PA_DOMAIN}/reload/"

fetch() {
  curl -sS --connect-timeout 15 --max-time 60 -o "$OUT" -w '%{http_code}' "$SITE/api/data" 2>/dev/null || true
}

ok=0
for i in 1 2 3; do
  code=$(fetch)
  echo "probe $i: HTTP ${code:-000}"
  if [ "$code" = "200" ]; then ok=1; break; fi
  sleep 10
done

if [ "$ok" != "1" ]; then
  if [ -z "${PA_API_TOKEN:-}" ]; then
    echo "::error::site unreachable and PA_API_TOKEN secret is missing"
    exit 2
  fi
  for r in 1 2 3; do
    echo "site unreachable -> reload $r via PythonAnywhere API"
    rcode=$(curl -sS --max-time 60 -X POST -H "Authorization: Token ${PA_API_TOKEN}" \
      -o /tmp/pa_reload.json -w '%{http_code}' "$API" 2>/dev/null || true)
    echo "reload $r: HTTP ${rcode:-000} $(head -c 200 /tmp/pa_reload.json 2>/dev/null)"
    sleep 25
    for i in 1 2 3 4 5 6; do
      code=$(fetch)
      echo "  after reload $r probe $i: HTTP ${code:-000}"
      if [ "$code" = "200" ]; then ok=1; break 2; fi
      sleep 15
    done
  done
fi

if [ "$ok" != "1" ]; then
  echo "::error::site still unreachable after reloads"
  exit 1
fi
echo "site OK: /api/data HTTP 200, $(wc -c < "$OUT") bytes"
