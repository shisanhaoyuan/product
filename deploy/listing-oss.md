# 沃尔玛刊登图片：硅谷 OSS

只在店铺提交时复制本地 JPG、PNG。商品查询、图片编辑、草稿校验和未启用的店铺继续走原路径。
保留 CATALOG_IMAGE_STORAGE=filesystem 和原有 CATALOG_PUBLIC_ORIGIN。不要把 CATALOG_LISTING_MEDIA_ORIGIN 改成 OSS，以免回源循环或失去国内兜底。

## 先准备权限

1. 使用独立桶 jiwu-listing-media-usw-20261218（us-west-1），镜像回源仅匹配 api/listing-media/，404 时原路径访问国内 HTTPS 服务，不透传查询参数，不跟随重定向。
2. 生产 ECS 的 JiwuListingMedia 角色只需该桶上述目录的 GetObject、PutObject 和 DeleteObject。凭据使用 ECS 角色临时获取；无需把 AccessKey 写进配置。
3. **未获确认前保留阻止公共访问，保持功能关闭**。签名下载成功只验证了实例权限，不能代替匿名直连验证。
4. 获得授权后，仅在此专用桶关闭阻止公共访问，保留私有 ACL。仅为以下对象路径授予匿名 oss:GetObject，不授权列目录、写入或删除。该权限覆盖符合路径的所有对象，OSS 不验证路径中的应用签名；文件名由服务生成，拥有链接即可读取。切勿在此存放其他文件。

   - jiwu-listing-media-usw-20261218/api/listing-media/*/*.jpg
   - jiwu-listing-media-usw-20261218/api/listing-media/*/*.png

5. 用一条已经提交且可用的图片路径，将域名替换为该桶的 OSS 外网域名。用不带 Cookie、凭据和查询参数的 GET 核对 200、图片 MIME、内容和摘要，再确认 HEAD 返回 200。未缓存的图片首次 HEAD 可能返回 404，只有 GET 才触发镜像回源。主图上传后必须验证 HEAD 和完整 GET，再发送直链。附图采用下述抽检规则。不要向沃尔玛提交临时签名地址。
6. 应用只清理它登记的副本。镜像回源在清理后可能重新缓存旧图片，建议在确认国内回源可持续使用后，为该专用前缀配置 45 天过期作为兜底。

## 部署与退出

首次配置时，按 jiwu.env.example 在 /etc/jiwu.env 设置桶名及角色，完成上面的验证后，单独一行写入 CATALOG_LISTING_OSS_DIRECT=1。

开启后，美国站所有店铺（含新店）新提交和重试默认使用 OSS。已启用单店试用的服务器更新后自动生效，无需改动原名单。CATALOG_LISTING_OSS_STORES 是额外启用的数字店铺 ID，以英文逗号分隔；加拿大站只有明确列入时才使用 OSS。

要恢复仅指定店铺启用，设置 CATALOG_LISTING_OSS_ALL_US=0 并在 CATALOG_LISTING_OSS_STORES 填写店铺 ID，修改配置后重启服务。
新版 update-git.sh 在停服前下载可选 SDK 及依赖，下载失败可使用以下单次镜像命令重试：

```bash
PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ bash /www/wwwroot/jiwu/deploy/update-git.sh
```

## 固定 5 Mbps 环境

同桶默认 2 路并发，所有服务进程共享名额。北京时间 08:00–22:00 上传合计限速 3 Mbps，其他时间 4 Mbps，按每次开始上传的时间计算，不是整台服务器的流量整形。每路至少 1 Mbps。环境变量详见 jiwu.env.example。只配置 CATALOG_LISTING_OSS_MBPS 时沿用原来的全天限速；设置 NIGHT_MBPS 时需带上同一 CATALOG_LISTING_OSS_ 前缀。

如已开通加速，可设置 CATALOG_LISTING_OSS_ACCELERATE=1，重启服务后仅 PutObject 使用 oss-accelerate.aliyuncs.com（另计加速费）。匿名检查、沃尔玛直链、删除仍走美国西部普通域名。设回 0 即可恢复原线路。

所有待传主图优先于附图和色板图，同级按小批顺序处理。每张图上传时携带 Content-MD5，匿名 HEAD 校验 HTTP 200、类型和大小。主图、失败重试图片及默认按摘要抽取的 5% 附图还须通过匿名 GET 和 SHA-256 校验。将 CATALOG_LISTING_OSS_SAMPLE_PERCENT 设为 100 可恢复全量校验。未完整校验的附图升为主图须重新验证；已完整验证的同图在上次引用后 24 小时内可直接复用。

首次上传失败后依次等待 10、30、300、1800 秒再试，最长 5 次尝试。已标记 failed 的旧图不自动扫库重传。权限错误按上传或删除方向暂停 5 分钟，部分账号或桶级异常暂停整个桶 5 分钟；暂缓期间其他店铺的刊登仍按原有时限回退。故障日志仅输出异常类型、状态码、服务端错误码、请求 ID 和 EC，不输出链接或原始响应。

## 刊登调度

默认按店铺每批 30 个 SKU、间隔 400 秒；需一起首发的变体组不拆开。已入队小批不会重新分组。明确的 HTTP 429 使原小批在原店铺队列中等待，取配置间隔、平台有效恢复时间、指数退避（400 秒起，上限 3600 秒）三者较晚值。默认最多自动重试 4 次，CATALOG_WALMART_FEED_RETRIES=0 可关闭。审核页显示等待时间。已获 Feed、结果不确定、历史拒绝均不自动重提。

图片准备好即可发送。等待期限为入队后 300 秒；同店后续小批的主图可等至前一小批冷却结束后 120 秒，取两个截止时间中较晚者。附图不延长等待。上传失败或到期后，只替换已验证的图片，其他图片自动使用国内原链接，无需人工确认。上传任务不会自动再次提交已发出的 Feed。

审核进度按 SKU 显示排队中的 OSS 图片就绪数，取得 Feed 编号后按 walmart_listing_attempts.payload_json 显示当次主图线路。日志 Listing OSS main fallback 记录原站主图的小批编号和 SKU，Listing OSS transfer 记录传输异常。国内原图始终保留。

共用图片在所有引用发布满 7 天，且最近 7 天无新提交后清理。无发布回执的引用保护 30 天。清理后再次读取会触发镜像回源。
暂停全部新同步需设置 ALL_US=0、将 STORES 留空并重启，保留 DIRECT=1 继续清理；完全停用设 DIRECT=0 并重启。已提交的北美链接仍需可读，不要在审核中撤掉其读取权限。
