# m7a-pet：三月七小助手独立桌宠

与 `March7th Launcher.exe` 完全解耦的轻量桌面宠物，放在本工作区独立维护，不修改 Release（`D:\Games\March7thAssistant_full`）或源码仓库（`D:\Agent_All\Git\March7thAssistant`）。

---

## 1. 环境与编译链说明

| 项目 | 路径 / 版本 |
| --- | --- |
| 复用 Python 环境 | `D:\Agent_All\Git\March7thAssistant\.venv`（Python **3.14.8**） |
| GUI 框架 | `PySide6 6.11.2` |
| 图像处理 | `Pillow 13.0.0`（可选，仅在后续做自动裁边导出时用到） |
| 小助手安装目录（自动发现） | 读 `%LOCALAPPDATA%\March7thAssistant\installs.json`，回退 `D:\Games\March7thAssistant_full` |
| 启动入口（无黑框） | 双击 [run_pet.cmd](file:///d:/Agent_All/Agy_MAS_三月小姐小助手/m7a-pet/run_pet.cmd) |
| 启动入口（带控制台调试） | `D:\Agent_All\Git\March7thAssistant\.venv\Scripts\python.exe main.py` |
| 本地配置持久化 | `pet_settings.json`（运行后自动生成，记录皮肤/位置/大小/开关） |
| 未来如需打包 exe | 可选在同一 `.venv` 下用 `pyinstaller --noconsole --onefile main.py`（当前阶段直接用 `pythonw.exe` 运行，无需打包） |

> 注意：不要更改系统 `PATH` 或默认 Python（3.11）；本子项目只直接调用 `March7thAssistant\.venv` 里的解释器。

---

## 2. 为什么和原 Launcher 的「界面主题」解耦

原 Launcher 设置里的「界面主题」只有 4 个选项：
- `跟随系统` / `浅色` / `深色` → **全部绑定存三（默认 Q 版）**
- `长夜` → **绑定深色主题 + 长夜月 Q 版**

如果直接把「巡猎三月七」塞进原 Launcher 的界面主题，就会和存三的浅色/深色主题打架。  
**`m7a-pet` 将「角色皮肤」与「深浅色主题」彻底拆开：**
- 气泡背景跟随 Windows 系统浅色/深色；
- 皮肤从目录**动态扫描**（内置 `assets/app/images/mascot/` 及其子目录 + 本地 `skins/` + 可选 `<data_dir>/mascot_skins/`），目录里有什么，右键菜单就显示什么；
- 未来如果想把自定义皮肤搬回原 Launcher，只需把 `app/common/mascot.py` 的 `evernight: bool` 泛化成独立设置项 `mascot_skin: str`，文件命名与目录层级 **100% 兼容**。

---

## 3. `m7a.exe` 接口速查表（本项目使用的全部外部接口）

`m7a.exe` 位于小助手安装目录，**查询类命令不需要管理员权限**；运行任务时默认弹一次 UAC（开启「免 UAC 运行」后不弹），退出码和输出回传调用方。

| 命令 | 需要管理员 | 用途 |
| --- | --- | --- |
| `m7a.exe --status` | 否 | 返回 JSON：版本、`data_dir`、`runs_dir`、`gui_running`、`elevation`（`uac`/`task`/`admin`）、`active_run`、`recent_runs`、`accounts` |
| `m7a.exe --list --json` | 否 | 列出所有可用任务 ID 与名称（如 `daily`、`power`、`main`、`currencywars`、`character_export`） |
| `m7a.exe --list-workflows --json` | 否 | 列出「流程编排」里的自定义流程名称 |
| `m7a.exe <任务ID> --after-finish None --detach` | 是（会弹 UAC 或走免 UAC） | 后台启动任务并立即返回运行编号；**务必带 `--after-finish None`** 避免触发配置里的关机/睡眠/退出游戏 |
| `m7a.exe --follow latest` | 否 | 跟随最近一次运行输出直到结束（也支持指定 `RUN_ID`） |
| `m7a.exe --control current pause` | 否 | 暂停正在运行的任务（`pause` / `resume` / `stop`，轮流另支持 `skip`） |
| `m7a.exe --report [RUN_ID] --json` | 否 | 上报某次运行日志与截图（先征得用户同意） |
| `m7a.exe --account <UID/名称/all>` | 视任务 | 指定账号或按轮流顺序运行 |

**常见退出码**：`0` 成功 / `1` 失败 / `2` 参数或账号错误 / `3` 首次免责声明未确认 / `4` 已有任务在运行 / `5` 未获得管理员权限 / `6` 被停止指令中止。

> 在 `m7a-pet` 中，高频状态同步（每 2.5 秒）**直接只读扫描 `userdata/logs/runs/*.json`**，不反复拉起 `m7a.exe` 子进程，零开销、不打扰游戏和 Launcher。

---

## 4. 功能清单（Phase 1 + Phase 2）

- **物理手感**：1:1 复刻原项目 `HomeMascot` 的拖拽弹簧摇摆（刚度 `520`、阻尼 `19`）、落地压扁回弹（`squash_amount`）、左右边缘吸附与任务栏上方落脚。
- **交互**：
  - 左键拖动：拎起摇晃，松手自由落体并 Q 弹回弹（可在菜单关闭「松手重力落地」改为任意悬停）。
  - 透明像素穿透：仅点击到人偶轮廓本身才拦截鼠标。
  - 连点 5 下彩蛋：切换 `chibi_dizzy` 并弹出「别戳啦！」气泡（可在 `skin.json` 自定义台词）。
  - 右键菜单 / 系统托盘：切换皮肤（动态发现）、切换动作（动态列出当前皮肤有的图）、调整大小、置顶、鼠标穿透（托盘可随时恢复）、全屏游戏自动半透明穿透避让。
- **小助手联动**：
  - 空闲 → `chibi_full`
  - 运行中 → `chibi_typing`（首次进入弹当前任务与步骤气泡）
  - 完成 → `chibi_wave`（弹完成气泡）
  - 失败 → `chibi_lost`（弹错误摘要气泡）
  - 快捷菜单：每日实训 / 清体力 / 完整运行 / 货币战争 / 角色面板导出 / 暂停 / 继续 / 停止 / 打开主界面。
