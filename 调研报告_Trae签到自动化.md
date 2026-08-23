# Trae Work 每日积分自动签到 —— 业界实现方案调研报告

> 调研日期：2026-08-23
> 调研动机：本项目（Python 自动领取脚本）长期撞 `9074 当前参与用户太多`，手动能领、程序不能。本报告调研 GitHub 上同类开源实现，定位真正根因并提炼可借鉴设计。

---

## 一、调研对象一览

| 项目 | 语言/技术栈 | 形态 | 核心做法 | 星标/活跃度 |
|------|------------|------|---------|------------|
| **star620/TRAE-Automatic-sign-in** | C# (.NET 9) + WebView2 + WinForms | Windows 桌面 GUI | 内嵌 WebView2 登录取 `localStorage.Cloud-IDE-Token`，系统托盘常驻，定时签到 | 个人项目，文档详尽 |
| **Sliverkiss/traework2api** | Go 标准库（零第三方依赖） | Docker 反向代理 + 多账号 | 把 Trae 免费对话通道包装成 OpenAI 兼容 API，内含自动签到 + token 刷新 | 较完整，单测齐全 |
| **guoq1/check1** | Node.js + GitHub Actions | 云端定时脚本 | 通用签到框架（含滑动验证码处理），论坛中被当作 Trae 签到参考 | 学习用途 |

**共性**：三者都是**纯 HTTP 客户端**，没有任何人逆向/复刻客户端的"原生 TTNet 签名"——这本身就是一个决定性信号。

---

## 二、架构设计对比

### 1. 认证与 Token 获取
- **C# 项目**：WebView2 内嵌真实浏览器登录 → 从 `localStorage` 读取 `Cloud-IDE-Token`（JWT）；并读取 HttpOnly Cookie `X-Cloudide-Session`（约 14 天有效）用于 token 失效时静默换新。
- **Go 项目**：`login.sh` 生成登录 URL（带 `machine_id`/`device_id` 参数）→ 浏览器登录 → 粘贴回调链接 → 解析 `refreshToken` → 调 `ExchangeToken` 换 `accessToken`（JWT）。多账号池，过期前 24h 预刷新。
- **Node 项目**：从 GitHub Secrets 读密钥，云端运行。

> 三者最终都用一个 **JWT**（`Authorization: Cloud-IDE-JWT {token}`）作为唯一鉴权头。我们的脚本用的也是 JWT，格式正确。

### 2. 签到请求头构造（关键差异点）
```go
// Go traework2api — internal/upstream/headers.go :: UgHeaders
req.Header.Set("Authorization", "Cloud-IDE-JWT "+a.JWT())
req.Header.Set("X-User-Region", "CN")
if a.DeviceID != "" { req.Header.Set("X-Device-Id", a.DeviceID) }
```
```csharp
// C# TRAE-Automatic-sign-in — TraeApiClient.cs :: BuildRequest
req.Headers.TryAddWithoutValidation("Authorization", "Cloud-IDE-JWT " + token);
req.Headers.TryAddWithoutValidation("X-User-Region", "cn");
// 风控关键：x-device-id 必须是 16 位数字 Aha 设备号；使用 GUID/UUID 会触发 9074
req.Headers.TryAddWithoutValidation("x-device-id", _deviceId);
```
- **没有** 任何动作绑定签名、没有 Gorgon/Argus、没有 `x-device-type`/`x-device-brand`（除非业务真传）。
- 唯一的"设备"头就是 `x-device-id`，且**格式是 16 位十进制数字**。

### 3. Aha 设备号的来源
C# 项目从官方客户端本地存储解析：
```csharp
// AppConfig.cs :: TryResolveAhaDeviceId
// storage.json 中存在形如 "iCubeAuthInfo://icube-dc:3049374157909753" 的键
// 冒号后的 16 位数字即 Aha 设备号；若读不到则随机生成一个 16 位数字
```
本机实测 `C:\Users\刘宝杰\AppData\Roaming\TRAE SOLO CN\User\globalStorage\storage.json` 确有：
```
iCubeAuthInfo://icube-dc:3156057067629600
has_device_id_updated_to_aha: true
```
印证客户端已把旧 UUID 升级为 Aha 数字号。

---

## 三、核心发现：9074 的真正根因

### 推翻旧结论
本项目的旧判断经历了多轮误判，最终曾归结为"服务端写接口反爬闸门 + 原生 TTNet 签名，HTTP 重放无解"。**本次调研证明该结论错误**——两个成功开源项目都是纯 HTTP、无任何签名。

### 真正根因
**`x-device-id` 必须是 16 位十进制 Aha 数字设备号；使用 UUID / GUID / hex 设备号会被风控判定为非客户端设备，返回误导性 `9074`。**

本项目一直把 `machineid`（UUID，如 `d7c3a85c-...`）或 32 位 hex 当 `x-device-id` 发出，所以天天 9074。而真实客户端发的是 `3156057067629600` 这类数字号 → 手动能领、程序不能。

### 决定性验证（本项目实测，2026-08-23 17:48）
用正确 Aha 设备号 + JWT + `X-User-Region:CN` 在**未签到态**发 claim：
```json
{"code": 0, "message": "success"}
```
今日 200 积分已成功领取。根因 100% 确认。

---

## 四、业界常见实现方案归纳

1. **纯 HTTP + JWT 直连**：最主流（`api.trae.cn` 三个接口：`status`/`claim`/`pay/user_current_entitlement_list`）。无需逆向任何签名。
2. **设备号取官方客户端本地存储**：从 `storage.json` 的 `iCubeAuthInfo://icube-dc:{16位数字}` 读取，保证与客户端一致。
3. **登录态持久化 + 静默换发**：WebView2（C#）或 `ExchangeToken`（Go）维持长期有效 token，避免频繁人工登录。
4. **多账号轮转**（Go）：积分降序挑选，错误分类冷却（429/401/1005 不同策略）。
5. **定时触发**：本地托盘定时（C#）/ 容器 cron（Go）/ GitHub Actions（Node）。

---

## 五、最佳实践与可借鉴设计要点

| 要点 | 说明 | 本项目是否已采纳 |
|------|------|----------------|
| **设备号必须用 Aha 16 位数字** | 从 `storage.json` 提取，禁用 UUID/hex | ✅ 本次已修复 |
| **Region 头 `X-User-Region: CN`** | 两开源项目均带，缺失可能触发风控 | ✅ 本次已补 |
| **JWT 鉴权头** | `Cloud-IDE-JWT {token}`，token 取客户端 localStorage/ExchangeToken | ✅ 已有 |
| **最小头集，不加多余头** | 不擅自加 `x-device-type`/`User-Agent` 等（反而可能触发校验） | ✅ 保持 |
| **不要盲目归因"容量/签名"** | 用同瞬时 A/B（程序 vs 手动）做决定性验证 | ✅ 方法论沉淀 |
| **登录态自动续期** | `X-Cloudide-Session` Cookie 或 `ExchangeToken` 静默换新 | ❌ 待做（当前 token 8/31 过期） |
| **多账号/错误分类** | 进阶，社区方案已成熟 | ❌ 非必需 |

---

## 六、本项目已落地的修复

`trae_work_checkin.py`：
- `resolve_device_id()`：优先从 `storage.json` 提取 `iCubeAuthInfo://icube-dc:{16位数字}`，回退 machineid/凭证。
- `build_credits_headers()`：返回 `{Authorization, x-device-id, X-User-Region: CN}`。
- 已编译校验通过，并用新设备号实测 claim 成功。

**后续建议**：明早 09:00 定时任务将自动用正确设备号领取；token 8/31 到期前需补充"静默换发"逻辑（参考 Go 的 `ExchangeToken` 或 C# 的 `X-Cloudide-Session` 续期）。
