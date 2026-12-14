<#
.SYNOPSIS
    一键启动订单管理 FastAPI 后端开发服务器（Windows PowerShell 脚本）。

.DESCRIPTION
    【作用是什么】
    1. 开启严格报错模式，避免某一步失败后脚本静默继续执行；
    2. 基于脚本自身所在目录（$PSScriptRoot）定位 backend 及其独立虚拟环境 .venv；
    3. 检查虚拟环境 Python 是否存在，不存在时给出清晰的中文安装指引并立即中止；
    4. 安全切换到 backend 目录，以应用工厂（--factory）与热重载（--reload）模式启动 Uvicorn（127.0.0.1:8001）；
    5. 无论服务是 Ctrl+C 正常退出还是异常崩溃，都在 finally 中恢复原终端工作目录。

    【类似的方法 / 替代方案】
    - 批处理脚本（.bat / .cmd）：写法老旧，对中文路径与 UTF-8 编码、错误处理支持较差；
    - 手动激活环境后再敲命令：`cd backend; .\.venv\Scripts\Activate.ps1; uvicorn ...`（步骤繁琐，且可能污染当前终端环境变量）；
    - 使用 Makefile / Taskfile / Docker Compose 统一编排启动。

    【为什么要用这个方法】
    不依赖手动激活虚拟环境，直接用 `& $pythonExe -m uvicorn ...` 精准调用 `.venv` 里的解释器，
    避免误用系统全局 Python 导致的依赖缺失或版本冲突；同时借助 PowerShell 的路径与异常机制，
    让 Windows 中文路径下的开箱启动既安全又幂等。
#>

# 【作用是什么】将非终止性错误（如路径不存在、命令调用失败）提升为终止性异常，立即停止脚本。
# 【类似的方法】PowerShell 默认为 'Continue'（出错后继续跑下一行）；Bash 中对应 `set -e`。
# 【为什么要用这个方法】防止前置检查或切换目录失败后，脚本在错误目录下继续执行造成难以排查的级联报错。
$ErrorActionPreference = 'Stop'

# 【作用是什么】使用 $PSScriptRoot（当前 .ps1 文件所在的绝对目录）与 Join-Path 拼接后端目录和虚拟环境解释器路径。
# 【类似的方法】使用相对路径 `.\backend\.venv\Scripts\python.exe` 或字符串手动拼接 `"$pwd\backend"`。
# 【为什么要用这个方法】无论用户在桌面、项目根目录还是其他任意目录调用本脚本，都能精准定位到本项目的 backend，
# 且 Join-Path 会自动规范路径分隔符，避免多斜杠/少斜杠问题。
$backendDir = Join-Path $PSScriptRoot 'backend'
$pythonExe = Join-Path $backendDir '.venv\Scripts\python.exe'

# 【作用是什么】启动前校验虚拟环境 Python 可执行文件是否存在，缺失则抛出中文指引。
# 【类似的方法】直接执行 `Test-Path $pythonExe`（不带 -LiteralPath）。
# 【为什么要用 `-LiteralPath`】按字面量匹配路径，不把路径中可能出现的 `[` `]` `*` `?` 当作通配符解析，
# 在包含特殊字符的 Windows 路径下更安全。
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw '请先进入 backend，执行 python -m venv .venv，再用 .venv\Scripts\python.exe -m pip install -r requirements-dev.txt 安装依赖。'
}

# 【作用是什么】把当前工作目录压入目录栈并切换到 backend 目录，供 Python 模块解析 `app.main`。
# 【类似的方法】直接使用 `cd $backendDir`（即 `Set-Location`）切换目录。
# 【为什么要用 `Push-Location` + `try / finally { Pop-Location }`】
# 如果直接用 `cd`，当用户按 Ctrl+C 停止后端或脚本中途抛异常时，终端会被永久留在 `backend` 目录；
# 使用目录栈配对 `finally { Pop-Location }` 可保证无论正常退出还是异常中断，都会自动恢复调用前的原始目录。
Push-Location $backendDir
try {
    # 【作用是什么】通过调用运算符 `&` 执行虚拟环境内的 python.exe，以模块方式启动 Uvicorn：
    # - `-m uvicorn`：确保加载的就是当前 .venv 中安装的 uvicorn，而非系统 PATH 里的其他版本；
    # - `app.main:create_app --factory`：告诉 Uvicorn `create_app` 是一个返回 FastAPI 实例的应用工厂函数；
    # - `--host 127.0.0.1 --port 8001`：仅监听本机回环地址 8001 端口（安全且与前端 Vite 代理配置对齐）；
    # - `--reload`：开发期监听代码文件改动并自动重启（生产部署时应去掉 --reload）。
    & $pythonExe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8001 --reload
} finally { Pop-Location }
