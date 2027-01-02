# 用自己的 Cloudflare 账户做跨网寻址

这个 Worker 只帮已配对的 Android App 找到电脑的新临时网址。它不代理模型、对话、文件和计算流量，也不分配固定隧道。临时网址仍由 Quick Tunnel 提供。无需官方账号或 TMCP。全新安装默认独立运行，不会联系任何预配目录。

## 在桌面端操作

1. 打开「设置 → 移动访问 → 远程访问」，在「跨网重连」选择「自建 Cloudflare 寻址」。如果已经配对，先保存手机草稿，再在电脑上关闭远程访问并解绑。仅切换下拉框不会保存。
2. 点「登录 Cloudflare 并部署」，在系统浏览器核对账户和授权内容，由本人确认。登录用随桌面安装的 Wrangler。允许读取账户、管理 Workers 脚本和 D1。Wrangler 还会请求离线访问权限，部署流程不会把这份授权保存为长期运行凭据。多个账户需选定一个。如果账户还没有 workers.dev 子域名，系统另行询问是否开通一个免费名称。已有名称不会改动。
3. 返回设置等待「已连接」。首次为当前账户创建 Worker 和 D1，签发本机独立的发布令牌，连通性验证通过后写入本机。以后从「更新部署」重新登录，复用 Worker、数据库和发布令牌。点「检查连接」只验证，不发布地址。
4. 核对会话和权限，主动开启远程访问，用 App 扫码。两端数字一致后在电脑确认并选择记住。电脑正常退出后再次启动，等待新临时网址完成验证，App 将在原权限内重连。电脑需要在线、解锁且服务正在运行。手机浏览器跨域后需重新扫码。
5. 第二台电脑重复上述步骤，或由管理员按下文签发单独的发布令牌，再选「已有寻址服务器」。请勿复用第一台的发布令牌。

登录时只允许本机 `localhost:8976/oauth/callback` 回调。取消、超时或选择错误账户时不会尝试读取手动令牌。临时登录目录在流程结束后清理，不复用系统钥匙串和全局 Wrangler 登录态。取消后请关闭旧网页并重新发起。已在服务商侧创建的资源可能保留，先核对再更新，不自动删除账户资源。可在 Cloudflare 管理授权。

## 高级设置与命令行

使用已有 API Token 时，只给目标账户 Workers Scripts Edit 和 D1 Edit。将令牌单独一行放在当前用户的 `~/.config/benchthread/cloudflare.token`，Unix 目录权限 0700，文件权限 0600。Windows 在自己的用户目录下创建同一路径，安装 pywin32 校验权限，确保仅本人、系统和管理员可访问。不要放在项目内、截图、命令行参数或手机中。显式设置的 `CLOUDFLARE_API_TOKEN` 优先，包括空值，避免误用旧令牌。

在「高级设置」填写 32 位账户 ID，点「一键部署」。也可以在项目外的 `~/.config/benchthread/worker.json` 配置账号。下面从 TCode 仓库根目录执行，Python 3.12+ 环境需有 `httpx`。部署只用 Python，不需要 Wrangler 登录、npm 全局安装或付费域名。

```sh
mkdir -p -m 700 ~/.config/benchthread
cp -n mobile/worker/worker.example.json ~/.config/benchthread/worker.json
# 在个人编辑器中填写 worker.json 的 account，并单独保存 cloudflare.token
chmod 600 ~/.config/benchthread/cloudflare.token
python mobile/worker/deploy.py deploy
python mobile/worker/deploy.py status
python mobile/worker/deploy.py enroll --config-dir ~/.config/benchthread/one-computer
```

- [模板](worker.example.json)只含账户 ID 占位符和 Worker 名，不能写令牌。可用 `CLOUDFLARE_ACCOUNT_ID`，或在子命令前给 `--account`、`--name`、`--config`。CLI 要求先在 Cloudflare 开通 workers.dev。已有其他用途的同名资源请换名称。默认 Worker 为 `benchthread-mobile`，数据库名为 Worker 名加 `-routes`。
- 记下 `enroll` 输出的登记编号。私有目录中的 `route.json` 只供一台电脑使用。用受保护的方式交给该电脑的管理员。桌面选「已有寻址服务器」，仅填该文件的 `directory` 和 `token`，检查连接后验证并保存。无桌面环境可直接指定[该系统的配置目录](../README.md#route-files)，文件已存在会停止。不可把管理令牌当作发布令牌。
- 同一账户再次 `deploy` 原地更新，不需重新 `enroll`。在旧版本上运行前先核实资源和数据库结构兼容。版本更新后 D1 绑定和原配对不应变化。检查要覆盖已配对 App 的新地址查找和身份核验。
- 停用单台电脑时在电脑关闭远程访问并解绑，然后选「独立运行 → 停用寻址服务」。必要时在管理机运行 `python mobile/worker/deploy.py revoke 登记编号` 使该发布令牌失效并清除对应记录。编号以 `status` 输出为准。轮换发布令牌需重新登记、配置及配对。更换管理令牌只需更新原文件或显式环境变量，不影响已发放的发布令牌。
- `disable` 关闭此 Worker 的 workers.dev 和预览入口，影响所有使用者，保留 D1。再运行 `deploy` 可恢复。关闭目录不能替代在电脑端撤销手机。手机离线时仍可能查询旧目录，直到手机清除绑定或完成新配对。电脑和 App 都不会改投其他目录。

## 数据、费用与故障

| 现象 | 处理 |
| --- | --- |
| 提示未授权或过期 | 重新登录，或更新原令牌文件。核对账户、权限和显式环境变量。端口 8976 被占用时结束另一次登录。 |
| 同名服务、账户不符、D1 绑定异常 | 停止更新，核对账户与名称。不要覆盖、清空或重建已有业务库。 |
| 部署结果未确认 | 先执行 `status`，检查实际 Worker、D1 绑定和登记编号。新 workers.dev 地址可能尚未生效。恢复网络后重试，清理确认无主的登记。 |
| 临时地址未生效或 429 | 保留正在验证的连接，等待 DNS 和 HTTPS。遇到新地址申请限流至少等待 5 分钟。不要反复开关、关闭 TLS 校验或重新部署目录。 |
| 目录已连，App 没有自动恢复 | 确认使用记住的 Android 配对、未过期、时间正确，电脑已验证新入口。核对部署者、发布令牌、访问额度和网络。同网可发现或在 App 手填新临时网址，原电脑身份仍须核实。 |
| 需要稳定公网网址 | 选用[自有固定 HTTPS 入口](../README.md#fixed-endpoint)。目录能缩短找回地址的时间，不能控制临时域名的发布时间。 |

D1 保存发布令牌摘要、电脑公钥派生标识、临时网址、时间与到期信息。仅显式 `enroll --measure` 的合成验收记录本次新地址发布和第一次查询时刻。查找标识是一条线索，不授予访问权限。目录运营者和 Cloudflare 可能观察到网络元数据。使用 Quick Tunnel 时业务流量也经过 Cloudflare，请先核对数据政策。

正式设备每 300 秒保活，持续一天约 288 次，换址即时发布。过期 900 秒后查询无结果，正常停止尽力撤下。过期隐藏不等于物理删除。每个边缘节点按来源 IP 分读写限流，不能阻止所有滥用，公网查询也消耗资源。脚本不购买域名或升级套餐，受账户现有计费规则约束。预算还要计入其他 Worker、重试、无效请求和索引写入，见 [Workers 额度](https://developers.cloudflare.com/workers/platform/pricing/)与 [D1 额度](https://developers.cloudflare.com/d1/platform/pricing/)。需要时关闭公开入口。

本地只跑协议回归可用 Node.js 22.19+，在本目录运行 `npm ci`、`npm test`。这些测试用隔离的 Miniflare，不访问你的账户。
