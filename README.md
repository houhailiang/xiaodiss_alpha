# 小递闪送 → 阿尔法销售收款通知

把这句话发给 Codex 即可安装。

> 请从 https://github.com/houhailiang/xiaodiss_alpha 安装技能，使用仓库根目录的 SKILL.md，安装名为 xiaodiss-alpha。用 Python 3.11 或更新版运行 scripts/setup_runtime.py，完成后只验证 receipts.py --help。

重新打开 Codex 后可说「用 $xiaodiss-alpha 预览近两天的小递收款」。核对完可以指定小递单号提交。连接的是成凯电子的阿尔法站点。业务查询、取图、上传和保存通过 HTTPS 接口完成，Codex 负责看原图。仅运行 Python 扫描不会自动决定收款账户。

## 配置登录

Windows 用户在本机 PowerShell 运行以下命令。程序提示输入账号和密码，密码不回显。两个技能共用阿尔法账号和登录态。

```powershell
$skill = "$HOME\.codex\skills\xiaodiss-alpha"
python "$skill\scripts\vault.py" alpha set
python "$skill\scripts\vault.py" xiaodi set
```

- 可选环境变量为 `ALPHA_USERNAME`、`ALPHA_PASSWORD` 和 `XIAODI_USERNAME`、`XIAODI_PASSWORD`，同一站点成对设置，优先于本机配置。不要将凭据写进仓库。
- 每次运行先校验缓存。无有效登录态时按配置尝试一次密码登录，未配置、验证失败或要求短信及设备验证时，打开独立 Chrome，等待三分钟。请用目标账号登录，小递登录后打开订单列表。普通 Chrome 保存的密码不会自动导入。网络中断时保留已有会话，下一次运行重新检查。
- Windows 在 `%LOCALAPPDATA%\Codex\ReceiptAccounts` 用当前用户的 DPAPI 保护密码和会话。macOS 和 Linux 使用个人状态目录下权限 0600 的本机文件，内容为明文。将上面的 `set` 改为 `logout` 可清除技能缓存，`forget` 同时删除本机密码。这些命令不注销浏览器，也不清除环境变量。
- 原图和防重复提交记录在该目录的 `xiaodi` 子目录，仅在本机留存，未做额外加密。切勿上传该目录或在多台设备同时处理同一批。

## 业务规则

按北京时间昨天至今天的下单时间查询，每页 50 条。货款状态降序排列，整页均已收付且有剩余记录才继续。使用 `sendCname`、`paymentForGoods` 和“商户二维码收款”的 `opTime`、`opImg`。收款方以图为准，收款时间精确到秒。

只匹配同一客户未收款、未通知的正额人民币出货单，先找唯一单张，再从最近 20 张内找唯一组合。组合范围可通过 `--recent` 调整。无法匹配、重复候选、图片不可靠或多条收款轨迹均跳过。多张出货单合为一张通知，按单核对明细。

`scan` 获取待核图清单，`preview` 核对草稿，只有 `submit` 上传原图并保存。上传前记录订单、图片摘要与出货单号，保存后回查明细、金额、账户、时间和附件。遇到中断运行 `status` 核查。上传或保存结果未知时保留记录并按申请单号人工核实。详细命令和核图清单见 [SKILL.md](SKILL.md)。

离线测试可在仓库根目录执行 `python -m unittest discover -s tests`。
