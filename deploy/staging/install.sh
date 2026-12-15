#!/usr/bin/env bash
# Fetch only the staging ref; production's checkout, unit and timers stay in place.
set -euo pipefail
umask 027
[[ $EUID == 0 ]] || { echo '请在宝塔 root 终端执行'; exit 1; }
exec 9>/run/lock/jiwu-stage-deploy.lock
flock -n 9 || { echo '另一个测试服部署正在运行'; exit 1; }
repo=/www/wwwroot/jiwu
base=/opt/jiwu-stage
data=/www/server/jiwu-stage-data
settings=/etc/jiwu-stage.env
site=/www/server/panel/vhost/nginx/jiwu_stage.conf
nginx=/www/server/nginx/sbin/nginx
pg() { runuser -u postgres -- psql -X -qAt -v ON_ERROR_STOP=1 "$@"; }

git -C "$repo" fetch origin refs/heads/staging
revision=$(git -C "$repo" rev-parse FETCH_HEAD)
release="$base/releases/$revision"
for cert in fullchain.pem privkey.pem; do
    test -s "/etc/letsencrypt/live/jiwu-ip/$cert" || { echo "缺少现用 IP 证书 $cert"; exit 1; }
done
if [[ -e $site ]] && ! grep -Fxq '# Managed by jiwu staging' "$site"; then
    echo '测试站点配置文件名已被占用'; exit 1
fi
if [[ ! -e $site ]] && [[ -n $(ss -H -lnt 'sport = :8443') ]]; then
    echo '8443 已被其他服务使用'; exit 1
fi
if ! systemctl is-active --quiet jiwu-stage && [[ -n $(ss -H -lnt 'sport = :8766') ]]; then
    echo '8766 已被其他服务使用'; exit 1
fi
if ! id jiwu_stage >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin jiwu_stage
fi
install -d -m 0755 "$base" "$base/releases" "$release"
install -d -m 0700 -o jiwu_stage -g jiwu_stage "$data" "$data/images"
if [[ ! -e $release/.built ]]; then
    git -C "$repo" archive "$revision" | tar -x -C "$release"
    cd "$release"
    "$repo/.venv/bin/python" -m venv .venv
    .venv/bin/python -m pip install -r deploy/requirements.lock
    .venv/bin/python -m pip install --no-deps -e .
    (cd frontend && npm ci --include=dev && npm run build -- --mode staging)
    chmod -R g+rX .
    chgrp -R jiwu_stage .
    touch .built
fi
cd "$release"

# A dedicated role authenticates over the local Unix socket using peer authentication.
if [[ -z $(pg -d postgres -c "SELECT 1 FROM pg_roles WHERE rolname='jiwu_stage'") ]]; then
    runuser -u postgres -- createuser --no-superuser --no-createdb --no-createrole jiwu_stage
fi
test "$(pg -d postgres -c "SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) AND rolcanlogin AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid) FROM pg_roles WHERE rolname='jiwu_stage'")" = t
if [[ -z $(pg -d postgres -c "SELECT 1 FROM pg_database WHERE datname='jiwu_stage'") ]]; then
    runuser -u postgres -- createdb -O jiwu_stage -T template0 jiwu_stage
fi
test "$(pg -d postgres -c "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='jiwu_stage'")" = jiwu_stage
runuser -u jiwu_stage -- psql -w -X -d jiwu_stage -c 'SELECT current_user, current_database()' || {
    echo 'PostgreSQL 本机认证请在 pg_hba.conf 的 local 通配规则之前配置 local jiwu_stage jiwu_stage peer，再重载 PostgreSQL。'; exit 1
}
if [[ ! -e $settings ]]; then
    cat > "$settings" <<'ENV'
CATALOG_ENVIRONMENT=staging
CATALOG_AUTH_ENABLED=1
CATALOG_DATABASE_URL=postgresql:///jiwu_stage
CATALOG_PUBLIC_ORIGIN=https://8.153.77.160:8443
CATALOG_COOKIE_SECURE=1
CATALOG_IMAGE_STORAGE=filesystem
CATALOG_IMAGE_ROOT=/www/server/jiwu-stage-data/images
CATALOG_LISTING_RESULT_WORKER=0
CATALOG_LISTING_AI_ENABLED=0
CATALOG_DB_POOL_SIZE=4
ENV
    chown jiwu_stage:jiwu_stage "$settings"
    chmod 600 "$settings"
fi
for setting in CATALOG_ENVIRONMENT=staging CATALOG_DATABASE_URL=postgresql:///jiwu_stage CATALOG_IMAGE_ROOT="$data/images" CATALOG_PUBLIC_ORIGIN=https://8.153.77.160:8443; do
    grep -Fxq "$setting" "$settings" || { echo '测试服配置与预期不符'; exit 1; }
done
if [[ ${JIWU_STAGE_RESTORE_AI_CHANNELS:-0} == 1 ]]; then
    .venv/bin/python deploy/staging/restore-ai-channels.py
fi
stage_cli() { runuser -u jiwu_stage -- .venv/bin/python -m catalog --env-file "$settings" "$@"; }
stage_cli storage-check
if [[ ! -e $data/.amazon-seeded ]]; then
    export_script=$(mktemp /run/jiwu-stage-export.XXXXXXXX)
    trap 'rm -f "$export_script"' EXIT
    install -o root -g jiwu -m 0640 deploy/staging/seed.py "$export_script"
    (cd "$repo" && runuser -u jiwu -- env PYTHONPATH="$repo" .venv/bin/python "$export_script" export /etc/jiwu.env) |
        runuser -u jiwu_stage -- env PYTHONPATH="$release" .venv/bin/python deploy/staging/seed.py import "$settings"
    touch "$data/.amazon-seeded"
fi
if [[ $(pg -d jiwu_stage -c "SELECT count(*) FROM users WHERE role='admin' AND active=1") == 0 ]]; then
    stage_cli create-admin admin
fi

ln -sfn "$release" "$base/next"
mv -Tf "$base/next" "$base/current"
install -m 0644 deploy/staging/jiwu-stage.service /etc/systemd/system/jiwu-stage.service
systemctl daemon-reload
systemctl enable jiwu-stage
systemctl restart jiwu-stage
curl --retry 20 --retry-delay 1 --retry-connrefused -fsS -H 'Host: 8.153.77.160:8443' http://127.0.0.1:8766/api/health
install -m 0644 deploy/staging/nginx.conf "$site"
"$nginx" -t
"$nginx" -s reload
curl --retry 5 --retry-delay 1 --retry-connrefused --noproxy '*' --connect-to 8.153.77.160:8443:127.0.0.1:8443 -fsS https://8.153.77.160:8443/api/health
printf '\n测试服已就绪 https://8.153.77.160:8443/#/products (%s)\n' "$revision"
