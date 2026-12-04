# v0.46 电子书（Z-Library）下载链路：根因诊断与账号状态工具

## 一、用户报障与真实根因

报障：登录账号密码后，电子书详情仍报"未发现可验证的公开文件地址，可能需要授权或页面结构已改变"，
"完全用不了"。

用真实登录态逐层取证（owned worker + 原始会话对照）：

1. 登录成功：`/api/auth-status` 返回 `authenticated:true`。
2. 邮箱验证：`GET /verify-email` 已跳转回 `/profile`（= 已验证）；早期未验证时该页返回
   "Send Verification Email" 表单。
3. 会员状态：`auth-status.user.is_premium = false`。
4. 详情页（已登录+已验证+免费）：**没有任何下载锚点**（`/dl/`、`dlButton`、`downloadButton` 全 0），
   `property__file` 块被注释；页面唯一动作链接全部指向 `/up-payment`（升级/付款），
   并含 31 处 `z-premium-recovery` 付费挽回标记、"Favorites/requests are locked until you
   upgrade to Lifetime Premium"、"Your payment did not fully process" 等文案。

**结论**：这不是解析/下载代码缺陷。当前 z-lib.id 站点对该免费账号在服务器侧隐藏全部下载入口，
要求付费升级后才发放 `/dl/` 地址。客户端无论怎么改解析都拿不到不存在的入口；绕过付费授权既不可行也不合规。

## 二、本轮代码改进（把"误导报错"变成"精确诊断+可操作工具"）

- `core/zlib_account.py`
  - 新增固定端点：`profile`、`verify_page`、`resend_verification`
    （`POST /email/verification-notification`，带 `_token`，worker 侧再校验）。
  - `account_status()`：返回 `{authenticated, is_premium, email_verified}`（True/False/None）。
    以 `auth-status` 判认证/会员，以 profile 的未验证横幅（多语言）判邮箱；`verification_status()` 兼容旧调用。
  - `resend_verification()`：读 `verify_page` 的 `_token` 后 POST 重发验证邮件。
- `core/zlib_provider.py`：详情无下载入口且已登录时，不再给笼统报错，而是按诊断给出：
  - 邮箱未验证 → "重发验证邮件"指引（evidence `account_email_unverified`）；
  - 非会员 → 明确"站点对本类书籍要求付费/升级，本软件无法绕过站点授权；可改用免费来源
    （如 Internet Archive）"（evidence `download_requires_premium`）；
  - 其他 → 配额/地区/书籍限制提示（`download_gated_by_site`）。
- `gui/zlib_login_dialog.py`：登录后后台诊断；邮箱未验证时显示"重发验证邮件"按钮并提示去邮箱验证；
  非会员时明确告知付费墙与免费来源替代。新增 worker 生命周期纳入 shutdown。

下载执行链路本身不变且已验证：只要站方发放 `/dl/` 锚点（会员或站方允许的免费额度），
`detail → file_policy → owned worker download` 即可正常下载（见
`test_authenticated_detail_yields_public_dl_option`）。

## 三、测试

- `tests/test_v044_zlib_account.py` 增 6 项：验证端点 schema、付费墙诊断、未验证诊断、
  重发 POST、详情付费墙文案、详情未验证文案；全文件 17 项绿。
- 电子书/聚合聚焦回归 125 过 / 5 跳过；唯一红 `test_v029_direct_download_workflow[music]`
  为既有遗留年代债（与本轮无关）。
- ruff 全绿。

## 四、给用户的操作建议

- 若邮箱未验证：电子书页「Z-Library 账号」→「重发验证邮件」→ 邮箱点链接 → 重试。
- 若已验证但免费账号被付费墙：本站当前要求升级才下载；可改用搜索里的免费来源
  （Internet Archive / Gutenberg / Standard Ebooks 等）下载同书，或遵守站方条款升级。
- 本软件不绕过、不伪造站方授权。

## 五、交付

v0.46.0 full/lite 双 ZIP → 桌面「OmniGrab 便携测试包\v0.46.0」+ SHA256SUMS.txt + 测试说明.txt；
安装 full 至 `%LOCALAPPDATA%\Programs\OmniGrab-v0.46.0`；桌面「OmniGrab v0.46.0.lnk」/
「OmniGrab 最新版.lnk」更新并读回；安装版 --selfcheck exit 0。
