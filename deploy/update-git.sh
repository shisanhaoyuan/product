#!/usr/bin/env bash
# Update an existing installation configured by 宝塔部署说明.md.
# The function is parsed before Git changes this file on disk.
set -Eeuo pipefail

wait_for_health() {
  local origin=$1 backup_dir=$2 timeout=${3:-300}
  local started=$SECONDS next_notice=30 state
  while (( SECONDS - started < timeout )); do
    state=$(systemctl show jiwu --property=ActiveState --value)
    case "$state" in
      failed|inactive|deactivating)
        printf '服务已退出启动流程，状态：%s。\n' "$state" >&2
        return 1
        ;;
    esac
    if curl --fail --silent --show-error --max-time 3 -H "Host: ${origin#https://}" http://127.0.0.1:8765/api/health > "$backup_dir/health.json" 2> "$backup_dir/health-error.txt"; then
      if systemctl is-active --quiet jiwu; then return 0; fi
    fi
    if (( SECONDS - started >= next_notice )); then
      printf '等待服务就绪（含启动迁移）：已等待 %s 秒，最多 %s 秒。\n' "$((SECONDS - started))" "$timeout"
      next_notice=$((SECONDS - started + 30))
    fi
    sleep 1
  done
  printf '服务在 %s 秒内未通过健康检查。\n' "$timeout" >&2
  return 1
}

backup_database_only() (
  local dest=$1
  umask 077
  exec 8>/run/lock/jiwu-backup.lock
  flock -n 8 || { echo '已有备份任务运行。' >&2; exit 1; }
  echo '快速更新：正在备份 PostgreSQL，跳过图片打包。'
  runuser -u jiwu -- .venv/bin/python -m catalog --env-file /etc/jiwu.env backup "$dest/catalog.dump"
  cd "$dest"
  test -s catalog.dump
  pg_restore --list catalog.dump >/dev/null
  sha256sum catalog.dump > SHA256SUMS
  echo '数据库备份完成，已检查归档目录。' | tee data-backup.txt
)

main() {
  if [[ ${1:-} == --help ]]; then
    printf '%s\n' 'Usage: sudo bash /www/wwwroot/jiwu/deploy/update-git.sh [--quick [expected-commit]]' \
      '默认备份数据库及图片。--quick 仅跳过图片打包，可指定预期的 main 提交。'
    return
  fi
  local quick=0 expected=''
  if [[ ${1:-} == --quick ]]; then
    quick=1
    shift
    if (( $# )); then
      expected=$1
      [[ $expected =~ ^[a-f0-9]{7,40}$ ]] || { echo '提交号格式错误。' >&2; return 1; }
      shift
    fi
    command -v pg_restore >/dev/null || { echo '缺少 pg_restore。' >&2; return 1; }
  fi
  [[ $# == 0 && $EUID == 0 ]] || { printf '%s\n' '请以 root 运行，参数见 --help。' >&2; return 1; }
  umask 027
  local app_dir=/www/wwwroot/jiwu data_dir=/www/server/jiwu-data
  local backup_root=/www/server/jiwu-backups before_sha target_sha backup_dir origin
  local stopped=0 patrol_timer_active=0 oss_wheels=''
  for executable in git node npm flock systemctl runuser curl pg_dump tar; do
    command -v "$executable" >/dev/null || { printf '缺少命令：%s\n' "$executable" >&2; return 1; }
  done
  exec 9>/run/lock/jiwu-update.lock
  flock -n 9 || { printf '%s\n' '已有更新任务运行。' >&2; return 1; }
  cd "$app_dir"
  [[ -x .venv/bin/python && -f /etc/jiwu.env ]] || {
    printf '%s\n' '本脚本仅更新已完成首次安装的服务。' >&2; return 1;
  }
  [[ $(git branch --show-current) == main ]] || { printf '%s\n' '当前不是 main 分支，停止更新。' >&2; return 1; }
  [[ -z $(git status --porcelain) ]] || { printf '%s\n' '服务器有本地代码修改，请先处理，未覆盖。' >&2; return 1; }
  node -e 'const [m,n]=process.versions.node.split(".").map(Number); if(!((m===22&&n>=12)||m>=24)) {console.error("需要 Node 22.12+ 或 24+");process.exit(1)}'
  # Use the backup account and the exact same parser before any service is stopped.
  origin=$(runuser -u jiwu -- .venv/bin/python - <<'PY'
from urllib.parse import urlparse
from catalog.config import load_env_file
try:
    values = load_env_file('/etc/jiwu.env')
except (OSError, ValueError) as exc:
    raise SystemExit(f'停服前检查失败，未停止服务：{exc}') from None
assert values.get('CATALOG_AUTH_ENABLED') == '1', '团队登录必须启用'
assert values.get('CATALOG_COOKIE_SECURE') == '1', '需使用 HTTPS Cookie'
assert values.get('CATALOG_DATABASE_URL','').startswith(('postgresql://','postgres://')), '先完成 PostgreSQL 首次迁移'
assert values.get('CATALOG_IMAGE_STORAGE') == 'filesystem', '当前部署使用图片目录'
assert values.get('CATALOG_IMAGE_ROOT') == '/www/server/jiwu-data/images', '图片目录配置不符'
origin = values.get('CATALOG_PUBLIC_ORIGIN', '')
u = urlparse(origin)
assert u.scheme == 'https' and u.hostname and not u.username and not u.password and not u.query and not u.fragment and u.path in ('', '/'), '请先配置实际 HTTPS 访问地址（域名或 IP）'
assert u.hostname != 'catalog.example.com', '请替换示例域名'
print(origin.rstrip('/'))
PY
  )
  git fetch origin main
  before_sha=$(git rev-parse HEAD)
  target_sha=$(git rev-parse origin/main)
  [[ $target_sha == "$expected"* ]] || { echo 'main 与预期提交不一致，未停服。' >&2; return 1; }
  git merge-base --is-ancestor "$before_sha" "$target_sha" || {
    printf '%s\n' '本地与远端历史已分叉或本地领先，停止更新。' >&2; return 1;
  }
  # Resolve optional wheels before downtime. Never source the secrets file as shell.
  if grep -Eq '^[[:space:]]*CATALOG_LISTING_OSS_DIRECT=1[[:space:]]*$' /etc/jiwu.env; then
    oss_wheels=$(mktemp -d /var/tmp/jiwu-oss-wheels.XXXXXXXX)
    trap 'rm -rf -- "$oss_wheels"' EXIT
    git show "$target_sha:deploy/requirements.lock" > "$oss_wheels/runtime.lock"
    git show "$target_sha:pyproject.toml" | .venv/bin/python -c \
      'import sys,tomllib; print(*tomllib.loads(sys.stdin.read())["project"]["optional-dependencies"]["listing-oss"],sep="\n")' > "$oss_wheels/oss.txt"
    .venv/bin/python -m pip download --only-binary=:all: -d "$oss_wheels" \
      -c "$oss_wheels/runtime.lock" -r "$oss_wheels/oss.txt"
  fi
  install -d -m 700 -o jiwu -g jiwu "$backup_root"
  backup_dir=$(mktemp -d "$backup_root/update-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
  chown jiwu:jiwu "$backup_dir"
  printf '%s\n' "$before_sha" > "$backup_dir/previous-commit.txt"
  printf '%s\n' "$target_sha" > "$backup_dir/target-commit.txt"
  git archive --format=tar.gz -o "$backup_dir/previous-code.tar.gz" "$before_sha"
  .venv/bin/python -m pip freeze > "$backup_dir/previous-dependencies.txt"
  if [[ -d web/dist ]]; then tar -czf "$backup_dir/previous-frontend.tar.gz" -C web dist; fi
  trap 'if [[ -n $oss_wheels ]]; then rm -rf -- "$oss_wheels"; fi; if [[ $stopped == 1 ]]; then systemctl stop jiwu || true; printf "更新未完成，服务已停止。备份：%s；原提交：%s。请检查错误后再启动，勿直接覆盖数据库。\n" "$backup_dir" "$before_sha" >&2; fi' EXIT
  # Stop before backup so the backup includes the last accepted write.
  stopped=1
  if systemctl is-active --quiet jiwu-giga-patrol.timer; then
    patrol_timer_active=1
    systemctl stop jiwu-giga-patrol.timer
  fi
  if systemctl cat jiwu-giga-patrol.service >/dev/null 2>&1; then
    systemctl stop jiwu-giga-patrol.service
  fi
  systemctl stop jiwu
  if (( quick )); then
    backup_database_only "$backup_dir"
  else
    bash deploy/backup.sh > "$backup_dir/data-backup.txt"
    cat "$backup_dir/data-backup.txt"
  fi
  git merge --ff-only "$target_sha"
  .venv/bin/python -m pip install -r deploy/requirements.lock
  if [[ -n $oss_wheels ]]; then
    .venv/bin/python -m pip install --no-index --find-links "$oss_wheels" \
      -c deploy/requirements.lock -r "$oss_wheels/oss.txt"
    .venv/bin/python -c 'import alibabacloud_oss_v2, alibabacloud_credentials.client'
    rm -rf -- "$oss_wheels"
    oss_wheels=''
  fi
  .venv/bin/python -m pip install --no-deps -e .
  .venv/bin/python -m pip check
  (cd frontend && npm ci --include=dev && npm run build)
  chgrp -R jiwu catalog web browser-helper .venv
  chmod -R g+rX catalog web browser-helper .venv
  systemctl start jiwu
  if ! wait_for_health "$origin" "$backup_dir"; then
    printf '%s\n' '服务健康检查失败，以下为最近启动日志：' >&2
    journalctl -u jiwu -n 80 --no-pager -o short-iso > "$backup_dir/startup-journal.txt" 2>&1 || true
    cat "$backup_dir/startup-journal.txt" >&2
    if [[ -s "$backup_dir/health-error.txt" ]]; then cat "$backup_dir/health-error.txt" >&2; fi
    exit 1
  fi
  # Keep an already-installed weekly task current; do not enable it implicitly.
  if [[ -f /etc/systemd/system/jiwu-giga-patrol.service ]]; then
    install -m 644 deploy/jiwu-giga-patrol.service /etc/systemd/system/jiwu-giga-patrol.service
    install -m 644 deploy/jiwu-giga-patrol.timer /etc/systemd/system/jiwu-giga-patrol.timer
    systemctl daemon-reload
    if [[ $patrol_timer_active == 1 ]]; then systemctl start jiwu-giga-patrol.timer; fi
  fi
  stopped=0
  trap - EXIT
  printf '更新完成：%s → %s\n备份：%s\n请登录 %s 核对商品及图片。\n' "$before_sha" "$target_sha" "$backup_dir" "$origin"
}

main "$@"
