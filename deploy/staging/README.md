# 测试服刊登资料

`CATALOG_ENVIRONMENT=staging` 时，尚未绑定并验证沃尔玛店铺的批次可以保存、生成和校验刊登草稿。模型仍使用测试服 AI 配置，不会使用模拟 AI 响应。

这类草稿使用通用本地测试规格，涵盖标题、描述、卖点、图片、颜色、材质和售价；不代表沃尔玛官方类目规范。美加来源各自保留站点和币种。同一批次仍不能混用美加商品。已有草稿的商品类型名称会保留，但其校验采用测试规格。

页面会显示“测试服 · 无需绑定店铺”。本地测试校验跳过真实店铺的仓库、编码授权及平台图片下载核验，报告带有 `test_only` 标记，不生成提交 payload，也不能用于实际上架。提交和库存 API 继续要求真实授权。

绑定验证成功后恢复官方规格流程，测试报告失效，须重新选择真实类目并校验。未设置 staging 的环境不开放此功能。

回归验证：

```bash
python -m pytest -q tests/test_walmart_staging_drafts.py
cd frontend
npm run build -- --mode staging
```

## GPT / Gemini 对比

测试服“生成刊登资料”区域提供通道选择。新批次先选择模型，再手动点击生成。通道和模型名记录在任务中；后台排队、重启恢复、补采后的续跑沿用该任务的选择。配置中的模型名发生变化时，会提示恢复原通道，避免把旧任务交给另一个模型。

同一商品可创建两个测试批次分别运行，便于对比。已有字段和人工修改会保留，切换通道不会清空草稿。任务运行期间不能替换通道。

在已有 Gemini 测试配置的服务器上，使用以下环境变量执行测试服安装脚本：

```bash
JIWU_STAGE_RESTORE_AI_CHANNELS=1 bash /path/to/staging/install.sh
```

安装脚本调用 `restore-ai-channels.py`：将当前测试服 Gemini 配置保存为独立通道，只读取正式服的 AI 配置来恢复 GPT，并把默认通道设置为 GPT。不会修改正式服配置。修改前保存权限为 600 的测试服配置备份。未找到完整配置时停止，不覆盖原文件。

私有配置键为：

- `CATALOG_LISTING_AI_CHANNEL=gpt`：默认通道。
- `CATALOG_LISTING_AI_GPT_*`：GPT 的 ENABLED、MODEL、BASE_URL、KEY / KEYS、STREAM、VISION、SUPPLEMENT。
- `CATALOG_LISTING_AI_GEMINI_*`：Gemini 的同名配置。

两个通道不会互相借用密钥。旧的无通道配置保留；不在 staging 环境时，仍使用原有单通道配置。前端及生成任务仅保存模型名和通道标识，不返回或保存密钥。
