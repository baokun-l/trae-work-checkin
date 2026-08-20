# Trae Work 每日积分自动领取程序

## 功能概述

- **登录认证**：交互式浏览器登录，自动获取并保存 Token，支持 Token 自动刷新
- **每日签到**：通过 Trae Work 官方 API 自动领取每日 200 Work 专属积分
- **积分查询**：查询当前积分总额、已用量、剩余量及积分包明细
- **定时任务**：配置 Windows 计划任务（早 9:00 / 中 12:30 / 晚 20:30 / 深夜 22:00 四个时间点）
- **领取频率控制**：四道防线应对 9074 服务器繁忙/限流 —— ① 并发锁（同时仅一个领取进程）② 请求间隔（不同检查点至少间隔 30 分钟）③ 进程内退避重试（命中 9074 后按 2/5/10/15/20 分钟温和重试，约 40 分钟，捕捉窗口解除后的安静时刻）④ 跨检查点退避暂停（重试用尽仍限频则自动暂停并递延恢复）
- **异常重试**：网络错误自动重试（3 次），HTTP 5xx 自动重试，4xx 直接返回
- **日志记录**：每日日志文件，记录所有操作与状态

## 快速使用

```bash
# 1. 登录（首次使用，浏览器登录获取 Token）
python trae_work_checkin.py login

# 2. 验证签到功能
python trae_work_checkin.py checkin

# 3. 查看当前状态
python trae_work_checkin.py status

# 4. 配置每日定时任务（需管理员权限）
python trae_work_checkin.py schedule
# 或运行 PowerShell 脚本
powershell -ExecutionPolicy Bypass -File setup_scheduled_task.ps1
```

## 命令一览

| 命令 | 说明 |
|------|------|
| `login` | 交互式登录，获取并保存凭证（首次使用） |
| `checkin` | 执行签到（刷新Token + 签到），受频率控制约束 |
| `checkin --force` | 绕过频率闸门强制单次领取（显式手动触发用） |
| `status` | 查看签到状态与积分余额 |
| `refresh` | 手动刷新 Token |
| `all` | 全流程：刷新Token + 签到 + 查积分（定时任务用） |
| `schedule` | 配置 Windows 定时任务（9:00 / 12:30 / 20:30 / 22:00） |

## API 调研结论

### 认证 API（api.trae.com.cn）
- `POST /cloudide/api/v3/trae/oauth/ExchangeToken` — RefreshToken 换 AccessToken
- `POST /cloudide/api/v3/trae/GetUserInfo` — 获取用户信息

### 签到/积分 API（api.trae.cn）
- `POST /trae/api/v2/ug/checkin_credits/status` — 查询签到状态
- `POST /trae/api/v2/ug/checkin_credits/claim` — 领取每日积分
- `POST /trae/api/v2/pay/ide_user_ent_usage` — 查询积分余额

### 认证方式
- Header: `Authorization: Cloud-IDE-JWT <access_token>`
- Header: `X-User-Region: CN`
- Header: `X-Device-Id: <device_id>`

## 文件结构

```
trae_work_checkin/
├── trae_work_checkin.py       # 主程序
├── setup_scheduled_task.ps1   # PowerShell 定时任务配置脚本
├── .gitignore                 # 忽略凭证/日志文件
├── README.md                  # 本文件
├── credentials.json           # 凭证文件（运行 login 后生成，勿提交）
├── claim_guard.json           # 限频守护状态（跨进程共享，运行时生成）
├── claim.lock                 # 领取并发锁（运行时生成）
└── logs/                      # 日志目录
    └── trae_checkin_YYYY-MM-DD.log
```

## 频率控制机制（应对 9074 限频 / 服务器繁忙）

> **根因**：`9074` 有两种文案 —— `操作太过频繁啦，请稍后尝试` 与 `当前参与用户太多，
> 请稍后再试`。二者本质都是**服务器当前繁忙 / 并发限流**，窗口过后即恢复正常（这也是
> 为什么手动在空闲时段点一下往往就能领到）。因此策略不是「再减少次数」（早已做到单次
> 尝试），而是「耐心等待窗口解除」。

程序通过四道防线，让自动领取在繁忙时**耐心重试捕捉安静时刻**，同时绝不因密集请求把自己卡死：

1. **并发保护**（`claim.lock`）：`os.open(O_CREAT|O_EXCL)` 原子语义，同一时刻只允许
   一个领取进程，从根本上杜绝定时任务与手动运行叠加猛刷（进程崩溃遗留的锁超过 10 分钟自动回收）。
2. **请求间隔**（`MIN_CLAIM_INTERVAL_MIN = 30` 分钟）：**不同检查点之间**至少间隔
   30 分钟，由持久化的 `claim_guard.json` 跨进程/跨定时任务统一协调。
3. **进程内退避重试**（`INRUN_RETRY_BACKOFF = [120, 300, 600, 900, 1200]` 秒）：
   单次 `claim` 遇 9074 后**不紧循环猛刷**，而是按 2/5/10/15/20 分钟间隔温和重试
   （单次检查点最多 6 次、约 40 分钟），专门捕捉限频窗口解除后的安静时刻。每次重试前
   会先免费查状态，一旦发现已签到（手动或他处）立即收手，不浪费 claim 次数。
4. **跨检查点退避暂停 / 自动恢复**（`BACKOFF_PAUSE_MIN = [30, 60, 120, 240, 360]` 分钟）：
   进程内重试用尽仍限频，则自动暂停并递延恢复时间，恢复后由**下一检查点**
   （9:00 / 12:30 / 20:30 / 22:00）再试。每日最多 `MAX_DAILY_CLAIM_ATTEMPTS = 20`
   次尝试（含重试与成功），留足余量又不失控，次日自动重置。

**关键设计**：每次运行先查签到状态（免费请求，不计限频），已签到立即收手且**不消耗
任何 claim 次数**；领取只在必要时发起。Trae 客户端自身的「领取」按钮走独立逻辑，本
频率控制对其无任何影响——手动领取仍可正常进行。

如需绕过闸门显式手动触发，使用 `checkin --force`（仍保持并发锁与退避重试节奏）。

## 安全说明

- `credentials.json` 包含 Access Token 和 Refresh Token，已通过 `.gitignore` 排除
- `claim_guard.json` / `claim.lock` 为运行时状态文件，已通过 `.gitignore` 排除
- 日志中 Token 仅显示前 20 字符 + "..." 隐藏
- 定时任务以当前用户身份运行，不需要 SYSTEM 权限
