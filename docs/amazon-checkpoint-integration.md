# 复选框验证接入与标签页复用

## 接入位置

- `browser-helper/checkpoint.js`：插件和后台浏览器共用的有界逐步处理器。识别 Amazon US/CA `/checkpoint/continue`，核对控件和标签，等待 document complete，勾选、灰显重勾、等待启用及单次点击；未识别页面转人工。
- `browser-helper/amazon.js`：导入、资料、图片三种采集模式检测后调用。每轮先核对当前任务，取消后不继续动作。
- `browser-helper/worker.js`：保存每任务尝试预算和共享验证槽；验证回到首页后在原标签页返回任务 ASIN。空闲标签页按站点复用，串行分配避免并发覆盖。请求 ID 与文档 ID 校验防止旧页面把结果写进新任务。
- `catalog/amazon_browser_worker.py`：备用浏览器识别后执行相同处理器，包括导航超时、报价和图片等待期间出现的验证页。身份和配送核验仍走商品库既有流程。
- `catalog/images.py`、`catalog/listing_source_evidence.py`：HTTP 检测复选框页面和重定向；直接图片/详情请求在已配置备用浏览器时调用一次，否则保留人工接管。报价/资料采集继续使用既有 collect_quote_page 通道，不重复调用。
- `catalog/images.py` 下载包和 `browser-helper/manifest.json` 已包括新模块；版本 2.2.4。

## 标签页行为

成功、失败、取消、超时只结束任务，保留采集页供下次加载。只复用助手记录的空闲 Amazon 页，不占用其他任务的页面；美国和加拿大页分开。新任务在原页打开精确 ASIN 商品地址，不从搜索结果猜选商品。保留浏览器会话和用户已设置的配送地区；每个商品仍重新核验地区。无可复用页时才新建，主动关闭后按需补充。

## 验证

```sh
node --test browser-helper/*.test.mjs
python -m pytest -q tests/test_amazon_browser.py tests/test_capture_verification.py tests/test_source_capture.py tests/test_amazon_import.py tests/test_listing_source_attributes.py tests/test_source_images.py tests/test_listing_generation_parallel.py
python validation/amazon_checkpoint_check.py
```

插件测试覆盖加载延迟、灰色按钮、重勾、超时不点击、三种模式续跑、验证槽并发、任务取消、页面复用、旧结果拒绝及 US/CA 隔离。真实 Chrome 的全部网络请求被本地 fixture 截获，四个场景覆盖 US/CA、初始未勾选/已勾选、重新触发监听、返回首页后恢复同一 ASIN；不代表真实 Amazon 一定放行。

2026-12-08 验证记录：30 项插件测试通过；Python 范围回归 161 项通过、3 项权限测试失败。已在集成本次改动前的独立副本复现同样三项失败（viewer 权限预期 403），未修改权限实现。Chrome 本地页面四个场景全部通过。日志位于工作区 `outputs/checkpoint-library-integration-20261208/`。

## 生效方式

Git 推送只更新仓库，不会自动部署服务器。更新后端部署并重启服务后，员工下载新版助手覆盖原目录、在扩展管理页重新加载，再刷新商品库并启动新任务。后台浏览器需按既有部署说明安装配置；无数据库迁移。
