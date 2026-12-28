# 在宝塔服务器启用 Redis 热缓存

默认关闭。商品、刊登草稿、AI 生成结果和续传进度仍以 PostgreSQL 为准。Redis 只存短期查询结果，不是备份，也不替代数据库锁、连接池和备份任务。

## 启用

1. 部署含此改动的版本。常规 `deploy/update-git.sh` 会安装 `deploy/requirements.lock` 中的 Python 客户端；Redis 服务需单独安装。可在项目目录执行 `.venv/bin/python -c 'import redis; print(redis.__version__)'` 检查客户端。
2. 在宝塔安装或使用独立的本机 Redis，仅监听回环地址，不开放公网端口。缓存值包含商品资料和任务摘要。对当前 16 GB 主机，专用实例可先设 `maxmemory 512mb`、`maxmemory-policy allkeys-lru`。这两项影响整个实例，不能在其他业务共用的实例上直接套用。
3. 用宝塔文件编辑器修改私有配置 `/etc/jiwu.env`。以下示例适用于本机已设密码的 Redis，替换密码及实际端口、库号：

```ini
CATALOG_REDIS_URL=redis://:替换为编码后的密码@127.0.0.1:6379/0
CATALOG_REDIS_NAMESPACE=jiwu-production
```

密码中的特殊字符需做 URL 编码。若本机专用实例未设密码，地址写成 `redis://127.0.0.1:6379/0`。不要附加 URL 查询参数。不要将实际连接串贴进日志、聊天或仓库。所有读写同一商品库的进程应使用相同的数据库连接串、Redis 地址和命名空间，测试环境单独配置。

4. 等正在生成和提交的任务结束，在空闲时段执行：

```bash
systemctl restart jiwu
systemctl is-active jiwu
journalctl -u jiwu --since "5 minutes ago" --no-pager | grep -F 'Redis cache unavailable'
```

## 验证与关闭

用商品库管理员账号登录，打开同一站点的 `/api/admin/runtime`，查看 `database.redis`。应有 `configured: true` 和 `connected: true`。在 10 秒内用同一账号、相同筛选条件连续打开商品列表两次，再查看指标。无相关写入时第二次应命中，`hits` 增长。

- `hits`、`misses` 按缓存条目计数，批次进度按每个批次分别计算；`hit_rate` 为 0 到 1 的比值。指标按应用进程累计，重启后归零。
- `errors` 为缓存错误次数，`bypassed` 为跳过次数（例如冷却期间或单条超过 2 MiB）。连接异常时直接访问数据库，约 16 秒后由后续请求重试。配置错误或客户端缺失需修复后重启。
- 关闭时删除或注释 `CATALOG_REDIS_URL`，空闲时重启服务。无需清空 Redis 或迁移数据。

## 刷新范围

商品列表缓存 10 秒、统计 15 秒、预上架列表 5 秒、批次进度 8 秒、排队或运行中任务的轻量 SKU 轮询 4 秒、Keepa 额度展示 3 秒。应用提交相关写入后更新缓存版本；直接执行 SQL、其他进程未启用相同配置或失效通知失败时，页面可能短暂显示旧值。鉴权、编辑保存、正式校验、任务续传和 Keepa 扣费决策不依赖缓存。
