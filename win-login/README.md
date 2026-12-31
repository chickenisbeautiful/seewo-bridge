# Windows 登录器（会话同步器）

配合 `server/` 里的 seewo-bridge 服务端使用。它从这台电脑微信里「希沃云班」小程序的加密存储中**只读**提取当前登录会话，推送给服务端，并持续保持同步。

它**不能代替登录**：token 失效后，仍需你在微信里打开一次小程序完成换证；登录器负责的是提醒你，并在你换证后自动把新会话同步过去。

## 首次配置

```powershell
cd win-login
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Configure -ServerUrl http://127.0.0.1:8787
# 按提示输入访问密钥（server\.env 里的 ACCESS_KEY）；也可以直接加 -AccessKey
```

配置保存在 `%LOCALAPPDATA%\SeewoBridge\login-tool.json`，访问密钥用 DPAPI 加密，只有当前 Windows 用户在本机可以解密。

## 日常使用

双击 `Start-SeewoLogin.cmd`（或在登录器目录运行它），登录器隐藏在通知区的托盘里运行：

- 图标：蓝色 = 正常，黄色 = 无会话/连接不上/出错，红色 = 需要重新登录
- 左键单击 / 点击气泡：打开网页面板（自动带入访问密钥，无需手输）
- 右键菜单：立即同步会话、打开面板、查看状态、查看最近日志、退出

需要开机自启时（可选）：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-Autostart.ps1          # 在「启动」文件夹创建快捷方式
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-Autostart.ps1 -Remove
```

## 命令行模式

```powershell
# 只同步一次并退出：0 = 会话正常，2 = 需要重新登录，1 = 失败
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Once

# 打印服务端状态
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Status

# 在控制台窗口里持续运行（不进托盘），关闭窗口即可结束
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -NoTray
```

可选参数：`-StorageDirectory`（自动定位失败时手动指定小程序存储目录）、`-ChildUid`（覆盖当前选中的孩子）、`-SchoolUid` / `-ClassUid`（没有任何历史留言时显式指定发送所需标识）、`-HeartbeatSec`（默认 300）、`-PollSec`（默认 20）。

## 工作机制

- 监听小程序存储文件的变化，等写入稳定（2 秒）后重新读取；会话内容确实变了才推送，否则不产生网络请求。
- 每 300 秒向服务端报一次到；服务端把内容相同的推送当作心跳，不访问希沃接口。
- 每 20 秒读取一次服务端状态；进入「需要重新登录」时气泡提醒并鸣响，恢复后再次提示。
- 只发送 `token`、家长/孩子标识、未过期的 Cookie 及其过期时间。token 只存在于内存和网络传输中，不写文件、不写日志。
- 小程序会写入一条**空域名 (`""`)** 的 WAF Cookie 项，Windows PowerShell 5.1 的 `ConvertFrom-Json` 会因此抛错；登录器改用 `JavaScriptSerializer` 解析成字典（并跳过该空域名），解析失败时退化为只用 token 登录。根验证脚本 `Test-SeewoChat.ps1` 也做了同样处理。

## 排错

| 现象 | 处理 |
|---|---|
| `尚未配置服务端` | 先运行 `-Configure` |
| `未找到希沃云班小程序的本地存储` | 在微信里打开「希沃云班」小程序并登录 |
| `访问密钥不正确（服务端返回 401）` | 重新 `-Configure`，密钥要与 `server\.env` 的 `ACCESS_KEY` 一致 |
| `无法连接服务端` | 服务端没启动或地址不对；本机用 `server\run-local.ps1 -Start` 或 `docker compose up -d` |
| 托盘提示需要重新登录 | 在微信里打开一次「希沃云班」小程序，登录器会自动同步 |

## 维护注意

- `SeewoLogin.ps1` 含中文，必须保存为 **带 BOM 的 UTF-8**，否则 Windows PowerShell 5.1 会按本地代码页解码导致乱码。
- 需要 Windows PowerShell 5.1；系统执行策略受限时按上面的方式加 `-ExecutionPolicy Bypass`。
- 脚本里不要使用与参数同名（不区分大小写）的局部变量，例如 `$status` 会与开关参数 `$Status` 冲突。
