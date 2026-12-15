# 正式服 GPT / Gemini

在“商品刊登资料 → 生成刊登资料 → 生成通道”选择 GPT 或 Gemini。默认仍为 GPT，Gemini 模型为测试服配置的 gemini-4-neon。配置双通道后先选择模型再手动开始生成。单通道旧配置继续使用原有流程。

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

Gemini 单服务进程最多同时发送 10 个 AI 请求，所有用户、批次和 Gemini 密钥共享此上限。一把 Gemini Key 可以达到 10，并不是必须准备 5 把 Key；增加 Key 不会把总上限乘高。GPT 保留原有每 Key 并发配置，两个提供方使用独立请求池。429 冷却与故障不会自动切换到另一个模型。

实际并发仍受任务数量、SKU 工作线程及上游额度影响。现有单进程服务共享 10 个 SKU 工作线程，不承诺两个模型同时各占满 10 个请求。运行状态接口 `/api/admin/runtime` 的 `ai.providers` 分别报告两条通道的活跃请求、等待和冷却数量。

## 私有配置

- `CATALOG_LISTING_AI_CHANNEL=gpt`：默认通道。
- `CATALOG_LISTING_AI_GPT_*`：GPT 的 ENABLED、MODEL、BASE_URL、KEY / KEYS、STREAM、VISION、SUPPLEMENT。
- `CATALOG_LISTING_AI_GEMINI_*`：Gemini 的同名配置。
- 旧的 `CATALOG_LISTING_AI_KEY` 等单通道配置保留；未配置命名通道时按原规则运行。
