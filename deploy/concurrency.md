# 六人团队并发与多 Key 配置

## 默认调度

- 每个模型同时运行 **20 个生成批次**；每位运营每个模型最多同时运行 **5 个**，GPT 和 Gemini 独立排队。
- 每人最多保留 20 个未完成批次（含采集中、运行中和排队中），全公司最多 100 个；达到上限后提示稍后再提交。
- 超出运行位置的任务存入数据库，提交请求立即返回任务状态，无需等待 AI 完成；页面原有进度轮询继续显示状态。
- 排队任务按提交时间调度，每轮先给不同运营各取一个，约每 2 秒补充空位；达到个人并发上限的运营暂时跳过。
- 来源采集完成后，同一批次的多个 SKU 并行生成和校验，逐条保存。每个模型独立使用 SKU 工作线程池，默认容量为独立 Key 数 × 10 × 2，最多 320。两倍的工作位交叠准备资料与 AI 请求，不能突破真实请求限额。每批默认可使用整个模型工作池；可用 `CATALOG_GENERATION_SKU_PARALLEL` 设置更低的每批上限（1–320），通常不需要手工设置。
- GPT、Gemini 及旧单通道均为 **每把 Key 最多 10 个并发 AI 请求**。5 把 GPT Key 对应 50，4 把 Gemini Key 对应 40。同一通道重复 Key 自动去重。旧变量 `CATALOG_AI_KEY_PARALLEL` 不再生效。
- 配置 5 把 GPT Key 和 4 把 Gemini Key 时，总请求池为 **90**；后台为两通道分别保留 100 和 80 个 SKU 工作位，并分别支持 20 个生成批次协调线程，避免批次线程或 SKU 工作位先于 Key 池耗尽。6 人合计个人额度为 90，但仍受各模型的 50/40 容量约束；全部选择同一模型时无法用满两个模型的总容量。队列的公平调度持续补入空闲位置。
- Key 不固定分配给员工；空闲 Key 轮流领取任务，SKU 开工和 AI 请求领取时优先给当前占用较少的员工。同模型同账号的批次合并计算公平份额，进行中任务不抢占。每个登录账号最多同时占用 **15 个 AI 请求**，GPT、Gemini、所有批次及超时切换通道合并计数；超出的请求等待空位，不会预占 Key。未启用登录时共用一个本地账号额度。
- 同一任务只在事务领取成功后运行，进程内也合并重复派发；每条 SKU 的 Future 独立领取，保存时检查任务、版本和商品身份。模型选择随任务保存，不能因另一个模型空闲而重复处理或切换。
- 超时先尝试同模型其他 Key；同一次请求每把 Key 最多试一次。发生超时且用尽可尝试的 Key，或首选通道全部因超时冷却时，转另一已配置模型。每个新请求仍优先选首选模型。平台写入请求不会因超时自动重放。
- 每个进程按 Key 统计连续超时，正常成功清零。前两次只记录，第 3 次冷却 30 秒。到期仅放行一个真实请求试探，成功恢复并发，再超时则依次冷却 60、120、300 秒，之后维持 300 秒。冷却前已发出的请求晚到的超时或成功不影响恢复。HTTP 认证、限流和网关错误仍按各自策略处理。
- 网络和排队超时用 `AI timeout` 筛选，HTTP 错误导致的冷却用 `AI cooldown` 筛选，按 `request` 关联多次尝试，`channel/key_no` 对应界面通道与序号。查看任务类型、图片数、请求字节和耗时（毫秒）。`stage`：`queue` 本地排队、`pool` 本地连接池（这两者不触发 Key 冷却）、`connect` 连接、`upload` 上传、`response_headers` 等响应头、`first_content` 等流式正文、`generation` 流式输出中、`first_byte` 等非流式正文、`response_body` 非流式读取中；`total_` 前缀表示读取时检测到总耗时超过 150 秒。`action=stale` 表示忽略旧请求结果，`cooldown_s` 为本次新触发的冷却秒数。
- 排队状态不会因等待超过十分钟被误判为中断；后台会继续调度数据库中的等待任务。运行中任务超过十分钟没有进度会标记中断，保留已保存资料，需重新生成未完成项。

## 配置五把 Key

保留原来的 `CATALOG_LISTING_AI_KEY`，新增四把到 `CATALOG_LISTING_AI_KEYS`。在服务器 `/etc/jiwu.env` 的现有 AI 配置处编辑（以下为占位示例，不是可用密钥）：

```dotenv
CATALOG_LISTING_AI_KEY=原有的第一把密钥
CATALOG_LISTING_AI_KEYS='["第二把密钥","第三把密钥","第四把密钥","第五把密钥"]'
CATALOG_GENERATION_WORKERS=20
CATALOG_GENERATION_PER_USER=5
```

`KEYS` 必须为 JSON 字符串数组，外层单引号用于保护 JSON 双引号。重复 Key 会自动去重；不用在多个变量里重复填写第一把。所有 Key 共用现有接口地址及模型，不能混用不同平台的 Key。

也支持现有 `CATALOG_LISTING_AI_ENV_FILE` 指向的私有文件或本机 `.env.listing-ai` 中的 `CATALOG_LISTING_AI_*` 配置。服务器进程环境中的同名变量优先。批次和 SKU 的并发配置从进程环境读取，Key 统一为每把 10 并发。若服务器原来显式设置了较低的 `CATALOG_GENERATION_PER_USER`、`CATALOG_GENERATION_WORKERS` 或 `CATALOG_GENERATION_SKU_PARALLEL`，需同步调整到示例值或移除较低覆盖项。配置后重启服务，不要把真实 Key 提交到 Git。

```bash
chmod 600 /etc/jiwu.env
systemctl restart jiwu
systemctl is-active jiwu
```

每位运营需使用自己的系统账号。共用登录账号会共用该账号的 15 个 AI 请求额度及每个模型 5 个批次运行位置。本机未启用团队登录时，任务使用同一个本地用户配额。

## 其他资源上限

| 资源 | 默认上限 | 环境变量 |
| --- | --- | --- |
| HTTP 同步处理线程 | 32 | `CATALOG_HTTP_THREADS` |
| 已接纳 API 请求 | 48 | `CATALOG_HTTP_ACTIVE` |
| 等待接纳请求 | 64，最多等 2 秒 | `CATALOG_HTTP_WAITING`、`CATALOG_HTTP_WAIT_TIMEOUT` |
| 修改及慢操作请求 | 8 | `CATALOG_HTTP_WORK` |
| 图片 HTTP 请求 | 8 | `CATALOG_HTTP_IMAGES` |
| PostgreSQL 连接 | 每进程 32 | `CATALOG_DB_POOL_SIZE` |
| 等待数据库连接 | 128，最多等 30 秒 | `CATALOG_DB_POOL_WAITING`、`CATALOG_DB_POOL_TIMEOUT` |
| 来源图片下载线程 | 4，另有 16 个等待位置 | `CATALOG_IMAGE_WORKERS` |
| 全部未完成生成批次 | 100 | `CATALOG_GENERATION_QUEUE_LIMIT` |
| 每人未完成生成批次 | 20 | `CATALOG_GENERATION_USER_QUEUE_LIMIT` |

每个进程内，所有模型的 SKU 生成线程共享连接池容量的四分之三（向下取整，最低 1）。默认最多同时占用 24 个连接，其他操作可使用剩余容量。仅在取得数据库连接期间占用名额。获取连接失败时在超时时间内退避重试，已执行的事务和模型调用不会随之重放。多进程部署时应按进程数核算数据库总连接数。

接纳或数据库队列满时返回 503 与 `Retry-After`，生成队列满时返回 429。上架、改价等操作不会因限流被程序自动重放；结果未知时先查处理记录。

数据库只在短事务内使用连接；AI 和远端请求不占用数据库事务锁。已有批次修订、店铺身份、真实编码唯一性及提交幂等检查继续生效。

生成阶段的纯进度更新最多每秒合并写入一次，不占商品库全局写锁，也不重新扫描整批来源和编码池。慢请求期间每 5 秒刷新进度。商品资料保存仍完整校验并立即写入检查点。SKU 线程获取连接时最多重试 3 次，间隔 0.25、0.5、1 秒。批次协调线程获取连接时仍按 1、2、4 秒退避。已配置的环境变量优先于默认值，修改后重启服务生效。

点击「继续生成」会校验原任务 ID 和选中范围，保留已完成和待复核的记录，仅处理未完成的 SKU，最后统一校验。旧版本中断的任务首次续传时会核对上一轮的草稿版本、店铺绑定、来源和范围，仅补回能确认被重新排队的记录。需要主动补填时，选中对应商品后使用「AI 填充选中」。

以上限制按单个服务进程计数，现有 systemd 服务保持一个 Uvicorn 进程。不要直接增加 Uvicorn workers，否则会成倍增加线程、数据库连接和 Key 并发；跨进程的统一配额需另行设计。

管理员登录后可访问 `/api/admin/runtime` 查看各队列、连接池、AI 通道使用及冷却数量，不返回 Key 或数据库连接字符串。这些上限用于控制资源消耗，实际吞吐量取决于服务器资源、商品变体数量及供应商额度。

## 员工本机浏览器

Amazon 数据接入、商品来源采集、图片补采和预上架来源核验共用“集物采集插件”，电脑上安装一次即可。插件随服务端下载包更新，版本与能力握手不匹配时前端会阻止启动并引导更新；使用本机浏览器时沿用该浏览器邮编，Wraith 为独立的可选后台备用通道。

界面仍保留主动切换到旧服务器采集方式的选项。AI 生成、图片落库和沃尔玛 API 操作仍由服务器执行。

## 更新服务器

```bash
cd /www/wwwroot/jiwu
bash deploy/update-git.sh
```

更新脚本会安装新增的连接池依赖、构建前端并重启服务。默认并发值无需额外配置；补充四把 Key 后重启即可启用对应通道。

## 定位 AI 生成的 PostgreSQL 等锁

在宝塔终端进入项目目录，更新服务前用数据库管理员执行以下命令。
它只设置当前业务库，预期输出为 jiwu、on、1s。已有连接在服务重新启动后使用新设置。

```bash
runuser -u postgres -- psql -X -d jiwu -P pager=off < /www/wwwroot/jiwu/deploy/enable-lock-logging.sql
```

日志中按发生时间、数据库进程 PID 对照应用日志的 Catalog lock wait 和 Catalog lock held。
等待期间可以直接执行以下只读查询，查出等待方和阻塞方。
SQL 文本可能包含业务资料，无需将原文贴到聊天中。

```sql
SELECT w.pid AS waiting_pid, w.wait_event, b.pid AS blocking_pid,
       b.state, now() - b.xact_start AS blocking_transaction_age,
       left(b.query, 160) AS blocking_or_last_sql
FROM pg_stat_activity w
CROSS JOIN LATERAL unnest(pg_blocking_pids(w.pid)) AS blocker(pid)
JOIN pg_stat_activity b ON b.pid=blocker.pid
WHERE w.datname=current_database() AND w.wait_event_type='Lock';
```

如需还原为实例默认值，在对应数据库执行下列命令后重新建立连接。

```sql
ALTER DATABASE jiwu RESET log_lock_waits;
ALTER DATABASE jiwu RESET deadlock_timeout;
```
