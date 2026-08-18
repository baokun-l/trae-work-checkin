# Trae Work 每日积分自动领取程序

## 功能概述

- **登录认证**：交互式浏览器登录，自动获取并保存 Token，支持 Token 自动刷新
- **每日签到**：通过 Trae Work 官方 API 自动领取每日 200 Work 专属积分
- **积分查询**：查询当前积分总额、已用量、剩余量及积分包明细
- **定时任务**：配置 Windows 计划任务（早 9:00 / 中 12:30 / 晚 20:30 三个时间点）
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
| `checkin` | 执行签到（刷新Token + 签到） |
| `status` | 查看签到状态与积分余额 |
| `refresh` | 手动刷新 Token |
| `all` | 全流程：刷新Token + 签到 + 查积分（定时任务用） |
| `schedule` | 配置 Windows 定时任务（早/中/晚） |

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
└── logs/                      # 日志目录
    └── trae_checkin_YYYY-MM-DD.log
```

## 安全说明

- `credentials.json` 包含 Access Token 和 Refresh Token，已通过 `.gitignore` 排除
- 日志中 Token 仅显示前 20 字符 + "..." 隐藏
- 定时任务以当前用户身份运行，不需要 SYSTEM 权限
