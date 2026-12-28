# 统一账户认证服务 - 宝塔面板站点初始化指南

> 文档创建时间：2026-07-06 20:37:30
> 最后修改时间：2026-12-28 21:05:00
> 当前版本：V_2.7
> 适用对象：负责服务器部署的运维 / 实施人员
> 核心目标：用一条命令完成本地服务的安装维护与初始化操作
> 文档简略描述：说明 Linux / Windows 两个安装维护入口脚本及其共享核心 `install.py` 的用法（固定使用本地 `.venv`，按宝塔配置命令重启服务），并保留手工初始化步骤作为备用方案

## 快速开始（一键部署，推荐）

代码拷贝到服务器后，进入项目目录执行一次即可。部署包中已由打包脚本生成 Linux / Windows 两个入口及共享核心（幂等，可重复执行，所有依赖安装和运行均固定使用项目根目录 `.venv`）：

```bash
# Linux
cd /www/wwwroot/你的站点目录/unified_auth
bash install.sh

# Windows（cmd / 双击）
cd D:\deploy\unified_auth
install.bat

# Windows（PowerShell）
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

脚本会依次完成：检查 Python → 创建/复用本地 `.venv` → 在 `.venv` 中安装并校验依赖 → 生成或检查 `.env`（随机密钥与管理员密码）→ 数据库迁移 → 初始化基础数据 → 收集静态文件 → 停止旧服务并按宝塔配置的启动命令使用 `.venv` 重启项目服务（`.venv\Scripts\python.exe manage.py runserver 0.0.0.0:8010 --noreload`，Linux 为 `.venv/bin/python`）。每一步都会输出结果，结束时输出步骤汇总、管理员信息与需要管理员手动操作的事项。

> 用户不需要手动执行 `install.py`，它由 `install.sh` / `install.ps1` 自动以 `.venv` Python 调用。安装日志保存在 `logs/install_<时间戳>.log`。

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--host <域名>` | 写入 `ALLOWED_HOSTS`，默认 `*` |
| `--db-mysql` | 使用 MySQL（交互模式下会提示输入数据库信息） |
| `--db-name/--db-user/--db-password/--db-host/--db-port` | 非交互式指定 MySQL 连接参数 |
| `--port <端口>` | 服务监听端口，默认 `8010` |
| `--skip-deps` | 跳过依赖安装（依赖已装好时使用） |
| `--no-service` | 只初始化，不重启服务（由宝塔等外部面板重启） |
| `--restart-wait <秒>` | 停止旧服务后等待宝塔等外部管理器自动重启的秒数，0-60，默认 3 |
| `--restart-command <命令>` | 可选：宝塔项目的重启命令或脚本；提供后优先调用它重启并做健康检查，不传时自动兼容处理 8010 被宝塔旧服务占用 |
| `--force-env` | 重新生成 `.env`（原文件自动备份；未指定 `--db-mysql/--db-sqlite` 时保留原数据库与 Redis 配置） |

MySQL 部署示例：

```bash
bash install.sh --db-mysql --db-name unified_auth --db-user unified_auth --db-password '你的数据库密码' --host auth.example.com
```

```bat
install.bat --db-mysql --db-name unified_auth --db-user unified_auth --db-password "你的数据库密码" --host auth.example.com
```

> 脚本可重复执行（幂等）：已存在的 `.env` 不会被覆盖；依赖是否重装按 `requirements.txt` 哈希判断；中途失败后重跑并加 `--skip-deps` 即可继续。
> 执行完成后会输出后台地址、管理员账号与本次生成的管理员密码（同时写入 `.env` 的 `ADMIN_INIT_PASSWORD`）。
> 安装日志保存在 `logs/install_<时间戳>.log`，服务运行日志保存在 `logs/server.log`，服务 PID 保存在 `logs/server.pid`。

安全提示（生产环境务必遵守）：

- 必须用 `--host` 传入实际域名，默认 `ALLOWED_HOSTS=*` 仅适合内网验证
- `--db-password` 以明文进入 shell 历史，用完后执行 `history -c`，或改用交互式输入
- `.env` 与安装日志都含密码，权限已设为 `600`，不要提交到代码库、不要转发外传
- 首次登录后立即修改 `admin` 密码；`SUPERADMIN_ACCOUNTS` 与 `ADMIN_INIT_PASSWORD` 为同一份随机密码
- 脚本不自动备份数据库，升级前先 `mysqldump`

***

## 代码更新（覆盖升级）

同一脚本可直接用于已上线站点的代码更新：覆盖拷贝新版本代码后执行：

```bash
bash install.sh                 # Linux：按 requirements.txt 变化自动决定是否重装依赖，并重启服务
bash install.sh --skip-deps     # 依赖未变化时更快
# Windows：install.bat 或 install.ps1
```

幂等说明（重复执行不会破坏已有数据）：

| 步骤 | 重复执行行为 |
| --- | --- |
| 本地虚拟环境 `.venv` | 不存在则创建，已存在则复用，不会使用系统 Python 或其他 venv |
| 依赖 | 在 `.venv` 中按 `requirements.txt` 增量安装并校验完整性 |
| `.env` | 已存在则沿用，不覆盖；新版新增配置项只提示，不自动写入 |
| `migrate` | 只应用尚未执行的迁移 |
| `init_data` | 只补新增权限与角色；admin 用户已存在则跳过，不重置密码 |
| `collectstatic` | 覆盖同名静态文件 |
| 服务启动 | 自动停止占用 8010 端口的旧进程；若宝塔等外部管理器自动拉起则直接健康检查，否则按宝塔配置命令 `.venv\\Scripts\\python.exe manage.py runserver 0.0.0.0:8010 --noreload`（Linux 为 `.venv/bin/python`）后台启动并健康检查 |

升级注意：

- 脚本**不自动备份数据库**，涉及表结构变更的版本请先做 `mysqldump` 备份
- 当前服务通过 `runserver` 后台启动，服务器重启后不会自动恢复；请重新执行安装脚本，或自行配置 Windows 服务/任务计划（Linux 可使用 systemd）
- 修改 `.env` 后需重新执行安装脚本（或手动重启服务）使配置生效

***

## 手动初始化（脚本不可用时参考）

### 前提条件

> 以下步骤假设你**已在宝塔面板创建好 Python 站点**，项目代码已上传到站点根目录，依赖尚未安装，数据库尚未初始化。

***

## 第一步：安装依赖

### 方式 A：使用宝塔面板的 Python 管理器（推荐）

1. 进入宝塔面板 → 「软件商店」→ 找到已安装的「Python 管理器」
2. 点击「设置」→「版本管理」
3. 找到你的站点，点击右侧「依赖管理」
4. 在「项目依赖」中添加以下包（每行一个）：

```
django>=3.2,<4.0
djangorestframework>=3.14,<3.15
django-cors-headers>=3.13,<4.0
PyJWT>=2.8,<3.0
cryptography>=42.0,<43.0
pymysql>=1.0,<2.0
redis>=5.0,<6.0
requests>=2.31,<3.0
python-dotenv>=1.0,<2.0
gunicorn>=22.0,<23.0
whitenoise>=6.6,<7.0
aliyun-python-sdk-dysmsapi>=2.1.2,<3.0
```

1. 点击「安装」，等待安装完成

### 方式 B：通过 SSH 终端手动安装

```bash
# 进入站点目录（路径根据实际情况修改）
cd /www/wwwroot/unified_auth

# 激活项目本地虚拟环境 .venv
source /www/wwwroot/unified_auth/.venv/bin/activate

# 升级 pip
pip install --upgrade pip

# 安装依赖
pip install -r requirements.txt
```

> **提示**：如果 cryptography 安装失败（提示缺少 Rust 编译器），先升级 pip 再重试：
>
> ```bash
> pip install --upgrade pip
> pip install cryptography==42.0.5
> ```

***

## 第二步：配置 .env 文件

在站点目录下创建 `.env` 文件（从 `.env.example` 复制后修改）：

```bash
cd /www/wwwroot/unified_auth
cp .env.example .env
```

编辑 `.env`，参考以下配置按实际情况修改：

```ini
# ==================== Django ====================
# 必填：Django 密钥，建议使用随机 50 位以上的字符串
# 生成方法：python -c "import secrets; print(secrets.token_urlsafe(50))"
DJANGO_SECRET_KEY=your-secret-key-here

# 必填：生产环境必须设为 False
DJANGO_DEBUG=False

# 必填：允许访问的域名，多个用逗号分隔
ALLOWED_HOSTS=your-domain.com,www.your-domain.com

# ==================== 数据库 ====================
# 开发环境使用 SQLite（无需修改）
DB_ENGINE=sqlite
DB_NAME=db.sqlite3

# 生产环境使用 MySQL（使用宝塔面板创建的数据库）
# DB_ENGINE=django.db.backends.mysql
# DB_NAME=unified_auth          # 与宝塔面板创建的数据库名一致
# DB_USER=unified_auth          # 与宝塔面板创建的数据库用户名一致
# DB_PASSWORD=your-db-password   # 宝塔面板设置的数据库密码
# DB_HOST=127.0.0.1
# DB_PORT=3306

# ==================== JWT ====================
# 必填：JWT 密钥，建议使用随机 32 位以上的字符串
# 生成方法：python -c "import secrets; print(secrets.token_urlsafe(32))"
JWT_SECRET_KEY=your-jwt-secret-key

# ==================== 超级管理员账户 ====================
# 必填：超管账号和密码，JSON 数组格式
# 注意：密码强度需符合下面的 PASSWORD_MIN_LENGTH 要求
SUPERADMIN_ACCOUNTS=[{"username":"admin","password":"YourStrongPassword123!"}]

# 初始化管理员密码（执行 init_data 时创建的管理员用户密码）
ADMIN_INIT_PASSWORD=YourStrongPassword123!

# ==================== 敏感字段加密与安全缓存 ====================
# 必填：敏感字段加密密钥（64 位 hex，32 字节），用于加密应用 Secret、企业微信 Secret 等
# 生成方法：python -c "import secrets; print(secrets.token_hex(32))"
# 生产环境（DJANGO_DEBUG=False）未配置会直接启动失败；更换密钥后旧密文将无法解密
FIELD_ENCRYPTION_KEY=your-64-hex-field-encryption-key

# 生产必填：共享缓存（Redis），承载 nonce 防重放、限流、Token 撤销等安全状态
# 例如：redis://127.0.0.1:6379/0（宝塔：软件商店安装 Redis 后查看连接地址）
REDIS_URL=redis://127.0.0.1:6379/0

# 是否允许本地内存缓存承载安全状态：生产环境必须为 False
ALLOW_LOCAL_SECURITY_CACHE=False

# ==================== 企业微信登录（可选） ====================
# 企业微信 JS SDK（WwLogin）地址，自托管二维码登录接口下发给前端
# 仅允许企业微信官方 HTTPS 地址（启动时校验白名单），默认如下，通常无需修改
# WECHAT_WORK_JS_SDK_URL=https://wwcdn.weixin.qq.com/node/wework/wwopen/js/wwLogin-1.2.4.js

# UAIS 托管登录回调地址（可选，留空默认 https://<当前域名>/api/v1/auth/wechat_work/callback）
# WECHAT_WORK_CALLBACK_URL=

# 未落库临时身份（persisted=false）的 Refresh Token 有效期（秒）
# WECHAT_WORK_TRANSIENT_REFRESH_TOKEN_EXPIRE_SECONDS=7200

# 租户自托管二维码登录接口限流（每应用每分钟）
# WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT=60
# WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT=30

# ==================== 短信配置（可选） ====================
# 如果需要短信登录功能，配置阿里云短信
# SMS_PROVIDER=aliyun
# SMS_ACCESS_KEY_ID=your-access-key-id
# SMS_ACCESS_KEY_SECRET=your-access-key-secret
# SMS_SIGN_NAME=你的公司
# SMS_TEMPLATE_CODE=SMS_xxxxxxx

# ==================== 安全策略（可选） ====================
# 密码最小长度（默认 8）
# PASSWORD_MIN_LENGTH=8
# 密码必须包含大写字母（默认 True）
# PASSWORD_MUST_HAVE_UPPER=True
# 登录锁定阈值（默认 5 次）
# ACCOUNT_LOCKOUT_THRESHOLD=5
```

> **安全提醒**：
>
> - `DJANGO_SECRET_KEY`、`JWT_SECRET_KEY`、`FIELD_ENCRYPTION_KEY` 必须修改为随机字符串，切勿使用默认值
> - `FIELD_ENCRYPTION_KEY` 用于加密应用 Secret 与企业微信 Secret；生产环境未配置会启动失败，且更换后旧密文无法解密。管理后台应用列表仍可打开并标出无法解密的密钥：微信/企微 Secret 可在应用编辑中重新填写保存，AppSecret 可在应用行内「密钥」中重新生成；也可以从 `.env.bak.*` 恢复原密钥
> - 生产环境需配置 `REDIS_URL` 并将 `ALLOW_LOCAL_SECURITY_CACHE=False`，否则自托管企业微信登录、Token 撤销等安全校验会按 fail-closed 返回 503
> - `SUPERADMIN_ACCOUNTS` 中的管理员密码必须符合密码策略要求（长度≥8，需包含大写字母）
> - 数据库密码使用宝塔面板设置的强密码
> - 从旧版本升级时，部署脚本不会自动改写已有 `.env`，只会提示新增配置项；请参照 `.env.example` 手工补充 `FIELD_ENCRYPTION_KEY`、`REDIS_URL`、`ALLOW_LOCAL_SECURITY_CACHE=False` 后再重新执行部署脚本重启服务，并执行 `python manage.py migrate` 应用新增迁移（`SocialAccount.identity_type`、企业微信 CorpID 唯一约束）

***

## 第三步：初始化数据库

```bash
cd /www/wwwroot/unified_auth

# 激活虚拟环境（路径根据实际情况调整）
source /www/wwwroot/unified_auth/.venv/bin/activate

# 生成数据库迁移文件
python manage.py makemigrations

# 执行数据库迁移
python manage.py migrate

# 初始化预置数据（创建默认租户、权限、角色、管理员用户等）
python manage.py init_data

# 收集静态文件（让 Nginx 能正确访问）
python manage.py collectstatic --noinput
```

> **如果使用 MySQL 数据库**，在执行迁移前确保：
>
> 1. 宝塔面板中 MySQL 服务已启动
> 2. 已创建 `unified_auth` 数据库
> 3. `.env` 中 `DB_ENGINE` 已切换为 `django.db.backends.mysql` 且配置正确

***

## 第四步：验证服务

### 检查数据库连接

```bash
source /www/wwwroot/unified_auth/.venv/bin/activate
cd /www/wwwroot/unified_auth
python manage.py dbshell
# 如果连接成功，会进入 MySQL/SQLite 命令行，输入 \q 退出
```

### 测试 Django 服务

```bash
# 临时启动 Django 开发服务器测试
python manage.py runserver 0.0.0.0:8000
# 访问 http://your-domain.com:8000/admin-panel/ 查看是否正常
# 按 Ctrl+C 停止开发服务器
```

### 验证静态文件

```bash
curl http://your-domain.com/static/admin_panel/js/admin.js
# 如果返回 JavaScript 内容，说明静态文件配置正确
```

***

## 第五步：配置宝塔面板 Python 项目

> 以下步骤在宝塔面板「网站」中找到你的站点，进入站点设置完成配置。

| 配置项         | 推荐值                              | 说明             |
| ----------- | -------------------------------- | -------------- |
| 项目路径        | `/www/wwwroot/unified_auth`      | 代码所在目录         |
| 启动脚本        | `config/wsgi.py`                 | Django WSGI 入口 |
| 监听端口        | `8000`                           | Gunicorn 监听端口  |
| 虚拟环境        | `/www/wwwroot/unified_auth/venv` | pip 安装依赖的虚拟环境  |
| Gunicorn 配置 | `gunicorn.conf.py`               | 项目根目录下的配置文件    |

点击「提交」后，宝塔面板会自动启动 Gunicorn 进程。

***

## 常见问题排查

### Q1：访问页面显示 502 Bad Gateway

**原因**：后端服务未启动或端口不一致（Nginx 转发端口 ≠ 实际监听端口）

**排查步骤**：

```bash
# 1. 检查 8010 端口监听与服务进程
ss -ltnp | grep 8010
ps aux | grep "manage.py runserver"

# 2. 查看服务运行日志（Windows 为 logs\\server.log）
cat /www/wwwroot/unified_auth/logs/server.log

# 3. 手动启动测试（必须使用本地 .venv Python）
cd /www/wwwroot/unified_auth
.venv/bin/python manage.py runserver 0.0.0.0:8010 --noreload
# 观察是否有报错信息；确认 Nginx proxy_pass 指向 http://127.0.0.1:8010
```

### Q2：数据库连接失败（MySQL）

**原因**：数据库配置错误或 MySQL 服务未启动

**排查步骤**：

```bash
# 1. 检查 MySQL 服务状态
systemctl status mysql   # Ubuntu/Debian
systemctl status mysqld  # CentOS

# 2. 测试数据库连接
mysql -u unified_auth -p -h 127.0.0.1 unified_auth

# 3. 确认 .env 中 DB_HOST 是否为 127.0.0.1（不是 localhost）
```

### Q3：静态文件显示 404

**原因**：`collectstatic` 未执行或 Nginx 静态文件目录配置错误

**排查步骤**：

```bash
# 1. 确认静态文件目录存在
ls /www/wwwroot/unified_auth/static/

# 2. 确认 Nginx 配置中的静态文件路径
# 宝塔面板「网站目录」中：静态文件目录 -> /www/wwwroot/unified_auth/static
```

### Q4：cryptography 安装失败

**原因**：pip 版本过低，无法获取预编译 wheel

**解决方法**：

```bash
pip install --upgrade pip
pip install cryptography==42.0.5
```

***

## 快速检查清单

- [ ] 依赖已通过 pip 安装完成
- [ ] `.env` 文件已创建且 `DJANGO_SECRET_KEY` 已修改为随机密钥
- [ ] `.env` 中 `DB_ENGINE` 配置正确（MySQL 或 SQLite）
- [ ] `python manage.py migrate` 执行成功
- [ ] `python manage.py init_data` 执行成功
- [ ] `python manage.py collectstatic --noinput` 执行成功
- [ ] 本地虚拟环境 `.venv` 已创建，依赖已安装并校验
- [ ] 服务启动命令为 `.venv\\Scripts\\python.exe manage.py runserver 0.0.0.0:8010 --noreload`（Linux 为 `.venv/bin/python`）
- [ ] Nginx 已配置反向代理到 `http://127.0.0.1:8010`
- [ ] 管理后台 <http://your-domain.com/admin-panel/> 可正常访问

> 使用一键部署脚本时，以上自动化项均已由 `install.bat` / `bash install.sh` 完成，只需确认脚本结尾列出的手动操作事项和访问检查项。

***

## 登录信息

| 项目       | 值                                     |
| -------- | ------------------------------------- |
| 管理后台地址   | `http://your-domain.com/admin-panel/` |
| 默认管理员用户名 | `admin`（由 `SUPERADMIN_ACCOUNTS` 配置）   |
| 默认管理员密码  | 由 `.env` 中的 `ADMIN_INIT_PASSWORD` 指定  |

> **首次登录后请立即修改默认密码！**

***

## 版本变更记录

### V_2.5（2026-12-28）

- 重新整理部署安装文件：Linux 入口 `install.sh`、Windows 入口 `install.bat` / `install.ps1`、共享核心 `install.py`
- 固定使用项目根目录本地 `.venv` 安装依赖和运行，移除多虚拟环境探测及其他 venv 兼容逻辑
- 部署闭环最后一步自动停止旧服务，使用 `.venv` 启动 `manage.py runserver 0.0.0.0:8010 --noreload`，保存 PID 并健康检查
- 每一步输出步骤结果，结尾汇总步骤、启动命令/服务状态/日志路径以及需要管理员手动操作的事项
- 移除旧版独立 `install.sh` 及旧入口 `deploy.sh` / `deploy.bat` / `install.ps1` / `install.bat`

### V_2.4（2026-12-22）

- 打包时自动生成跨平台部署脚本 `install.py`（Windows / Linux 通用）及入口 `deploy.sh`、`deploy.bat`、`install.ps1`、`install.bat`
- 部署脚本幂等：复用虚拟环境、按 `requirements.txt` 哈希判断依赖更新、不覆盖已有 `.env`、迁移与初始化可重复执行
- 命令行分步展示进度，结束时汇总步骤结果、管理员信息与需要管理员手动操作的事项
- 修复 `CORS_ALLOWED_ORIGINS` 为空字符串时 django-cors-headers 校验失败导致 `migrate` 无法执行的问题

### V_2.2（2026-12-14）

- 新增「安全提示」：域名必传、数据库密码历史、`.env`/日志权限、首次登录改密、升级前备份
- `install.sh` 安全加固：安装日志结束前 `chmod 600`（日志含初始密码），并在结尾提示勿外传
- `install.sh` 安全加固：后台启动分支在 root 下以 `su` 降权为站点用户（www / www-data）运行 Gunicorn，避免 Django 以 root 进程
- `install.sh` 安全加固：`--db-password` 命令行传参时提示密码会留在 `history`
- `.gitignore` 补充 `logs/`、`*.pid`，避免运行期日志与 PID 文件进入版本库

### V_2.1（2026-12-14）

- 新增「代码更新（覆盖升级）」章节：明确同一脚本可用于更新，列出各步骤的幂等行为与升级注意事项
- `install.sh` 增强更新场景：已有 `.env` 时检测新版 `.env.example` 新增配置项并提示补充（不覆盖现有值）
- `install.sh` 后台启动分支增加端口占用检测：端口被其他进程占用（如宝塔 Python 项目管理）时跳过启动并提示，避免更新时起重复进程

### V_2.0（2026-12-14）

- 新增一键安装脚本 `install.sh`：一次执行完成依赖安装、`.env` 生成、数据库迁移、数据初始化、静态文件收集、目录授权与服务启动
- 脚本自动生成随机 `DJANGO_SECRET_KEY`、`JWT_SECRET_KEY` 与管理员密码，避免使用示例默认值上线
- 支持交互式选择 MySQL / SQLite，也支持 `--db-*`、`--host`、`--port` 等参数非交互式部署
- 支持 Supervisor / systemd / 后台进程三种服务启动方式自动探测
- 移除旧的 `linux_setup.sh`（功能已合并到 `install.sh`）
- 清理 `.env.example` 中遗留的真实数据库密码占位

### V_1.0

- 初版：手工初始化步骤说明（依赖安装、`.env` 配置、数据库初始化、静态文件收集、宝塔面板配置）

