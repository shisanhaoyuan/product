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

5. 用一条已经提交且可用的图片路径，将域名替换为该桶的 OSS 外网域名。用不带 Cookie、凭据和查询参数的 GET 核对 200、图片 MIME、内容和摘要，再确认 HEAD 返回 200。未缓存的图片首次 HEAD 可能返回 404，只有 GET 才触发镜像回源。正式刊登必须先上传，验证 HEAD 和 GET 均通过后再发送直链。不要向沃尔玛提交临时签名地址。
6. 应用只清理它登记的副本。镜像回源在清理后可能重新缓存旧图片，建议在确认国内回源可持续使用后，为该专用前缀配置 45 天过期作为兜底。

## 部署与退出

首次配置时，按 jiwu.env.example 在 /etc/jiwu.env 设置桶名及角色，完成上面的验证后，单独一行写入 CATALOG_LISTING_OSS_DIRECT=1。

开启后，美国站所有店铺（含新店）新提交和重试默认使用 OSS。已启用单店试用的服务器更新后自动生效，无需改动原名单。CATALOG_LISTING_OSS_STORES 是额外启用的数字店铺 ID，以英文逗号分隔；加拿大站只有明确列入时才使用 OSS。

要恢复仅指定店铺启用，设置 CATALOG_LISTING_OSS_ALL_US=0 并在 CATALOG_LISTING_OSS_STORES 填写店铺 ID，修改配置后重启服务。
新版 update-git.sh 在停服前下载可选 SDK 及依赖，下载失败可使用以下单次镜像命令重试：

```bash
PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ bash /www/wwwroot/jiwu/deploy/update-git.sh
```

所有待传主图优先于附图和色板图，同级按小批顺序处理。默认 3 路并发（CATALOG_LISTING_OSS_WORKERS 可设 1–4），同桶跨进程共享名额，均分 CATALOG_LISTING_OSS_MBPS 的上传限速（默认共 6 Mbps，每路至少 1 Mbps）。每张图最多尝试 3 次，上传后验证匿名 HEAD、GET 和 SHA-256。已验证的同图在上次引用后 24 小时内可直接复用。

图片准备好即可发送。等待期限为入队后 300 秒；同店后续小批的主图可等至前一小批冷却结束后 120 秒，取两个截止时间中较晚者。附图不延长等待。上传失败或到期后，只替换已验证的图片，其他图片自动使用国内原链接，无需人工确认。上传任务不会自动再次提交已发出的 Feed。

审核进度按 SKU 显示排队中的 OSS 图片就绪数，取得 Feed 编号后按 walmart_listing_attempts.payload_json 显示当次主图线路。日志 Listing OSS main fallback 记录原站主图的小批编号和 SKU，Listing OSS transfer 记录传输异常。国内原图始终保留。

共用图片在所有引用发布满 7 天，且最近 7 天无新提交后清理。无发布回执的引用保护 30 天。清理后再次读取会触发镜像回源。
暂停全部新同步需设置 ALL_US=0、将 STORES 留空并重启，保留 DIRECT=1 继续清理；完全停用设 DIRECT=0 并重启。已提交的北美链接仍需可读，不要在审核中撤掉其读取权限。
