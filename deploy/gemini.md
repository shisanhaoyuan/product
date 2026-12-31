# 正式服 GPT / Gemini

常规新建批次会自动打开商品刊登资料并带入商品库资料。启用模型通道后，在批次详情或预上架列表选择 GPT 或 Gemini，再点击 AI 填充。Gemini 模型为 gemini-4-neon。

每个生成任务保存自己的通道与模型名称，排队、后台恢复、补采后续跑均沿用原选择。切换通道不会清空人工修改；需要对比时建议为同一商品创建两个独立草稿批次。生成不等于上架，正式服仍须通过店铺绑定、官方规格和提交校验。

## 启用

先用正常部署流程更新 main，再在宝塔 root 终端执行：

```bash
/www/wwwroot/jiwu/.venv/bin/python /www/wwwroot/jiwu/deploy/enable-gemini.py
systemctl restart jiwu
```

脚本会保留正式服 GPT 和其他配置，仅从测试服读取 Gemini 的 AI 配置。兼容测试服的原单通道或独立 GEMINI 通道；不复制测试服数据库、环境标识、店铺密钥，也不修改测试服文件。正式服配置修改前会创建权限为 600 的备份，重复执行不会重复追加配置。

配置不完整时停止并保留原文件。脚本不输出 AI 密钥；应用接口与任务记录也不会返回密钥。

## 并发

GPT 和 Gemini 都按 **每把独立 Key 最多 10 个 AI 请求**计算，所有员工和批次共享对应 Key 的限额。GPT 5 把 Key 为 50，Gemini 现有 1 把再增加 3 把为 40；同一通道重复填写同一 Key 不增加额度。旧的 `CATALOG_AI_KEY_PARALLEL=2` 已不生效。

两种模型各有独立批次协调池和 SKU 工作线程池，GPT 排满、等待或限流不会占走 Gemini 的工作线程。每位员工每个模型可同时运行 5 个批次；每个模型最多 20 个批次。SKU 工作线程按对应请求额度的两倍配置，用于交叠采图、校验和保存，实际 AI 请求仍严格限为每 Key 10。任务仍按数据库事务领取，单个 SKU 由一名工作线程处理，结果按任务和 SKU 写回，不能跨模型抢同一任务。

在批次详情和预上架列表的模型选择卡片中，每 5 秒显示“使用中 / 总额度”、空闲额度、等待请求、冷却 Key 数及每把 Key 的占用。两个位置共用刷新，关闭页面停止轮询；读取失败显示暂不可用，不能把旧占用当作实时空闲。运行状态接口 `/api/admin/runtime` 的 `ai.providers` 也提供相同计数，不返回密钥。

并发是当前 AI 请求数，不是同时处理的商品数。待填充商品不足、准备资料、平台规格查询、图片下载、保存或上游限流时，不保证一直满载。网络超时先尝试同模型其他 Key，超时且无可尝试的 Key 时再切换备用模型。单把 Key 连续 3 次超时冷却 30 秒，到期用一条真实请求试探，成功恢复正常，再超时逐级延长至 60、120、300 秒。详见[并发调度与超时日志](concurrency.md)。HTTP 429 仍只冷却对应 Key；响应结果未知时不会自动重放非幂等平台操作。模型使用记录会标出实际处理通道。

新增三把 Gemini Key 时，在现有私有配置中保留 `CATALOG_LISTING_AI_GEMINI_KEY`，把额外密钥写入 JSON 数组：

```dotenv
CATALOG_LISTING_AI_GEMINI_KEYS='["第二把密钥","第三把密钥","第四把密钥"]'
```

修改后重启 `jiwu` 生效。不要带着在途任务热改密钥列表；配置和限额按单服务进程管理。现有 systemd 服务保持单个 Uvicorn 进程，多进程统一配额需要额外设计。若之前手动配置过较小的 `CATALOG_GENERATION_SKU_PARALLEL`，删除此项后重启，使用按密钥数自动计算的默认值。

## 私有配置

- `CATALOG_LISTING_AI_CHANNEL=gpt`：默认通道。
- `CATALOG_LISTING_AI_GPT_*`：GPT 的 ENABLED、MODEL、BASE_URL、KEY / KEYS、STREAM、VISION、SUPPLEMENT。
- `CATALOG_LISTING_AI_GEMINI_*`：Gemini 的同名配置。
- 旧的 `CATALOG_LISTING_AI_KEY` 等单通道配置保留；未配置命名通道时按原规则运行。
