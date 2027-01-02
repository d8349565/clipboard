# ClipHist

> Windows 剪贴板历史与局域网互传工具：常驻系统托盘，自动保存复制过的文本、图片、文件与富文本，支持快速检索、提示词管理，以及与小米手机一键互传。

[下载最新版](https://github.com/d8349565/clipboard/releases/latest) ·
[使用指南](docs/guide.md) ·
[更新记录](CHANGELOG.md) ·
[反馈问题](https://github.com/d8349565/clipboard/issues)

![ClipHist 主界面：雾蓝主题最近记录与深色主题提示词库](docs/images/preview-panel.png)

## 安装与快速开始

支持 **Windows 10 / 11（64 位）**。

**单文件版（推荐）**：前往 [GitHub Releases](https://github.com/d8349565/clipboard/releases/latest) 下载 `ClipHist-x.y.z-windows-x64.exe` 双击即用。升级前请先从托盘右键退出旧版，原有配置与历史会自动保留。

**源码运行**（需 64 位 Python 3.12）：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start_cliphist.bat
```

**30 秒上手**：启动后系统托盘出现 ClipHist 图标 → 复制任意文字或截图 → 按 `Alt+C` 唤出面板 → 键入关键词筛选，按 `Enter` 或双击即可复用。

## 核心特性

- **全格式本地记录** — 支持文本、图片、文件、HTML、RTF 与链接，自动跳过带 Windows 隐私标记的内容；SQLite 本地存储并对图片自动无损压缩。
- **即搜即用与批量拖出** — 唤出即输入筛选、支持按类型过滤、可选直接粘贴回原窗口，多选文件/图片可直接拖入文件夹或网页上传区。
- **收藏与提示词库** — 常用记录支持收藏与拖拽排序；独立「提示词」页支持分类、置顶与检索，复用时只输出正文。
- **轻打扰预览与多主题** — `Space` 或 `Ctrl` + 悬停弹出独立小窗预览，提供跟随系统 / 灰白 / 雾蓝 / 深色主题与自定义尺寸。
- **小米互传一键直达（实验性）** — 同一局域网或电脑移动热点直连手机自带「小米互传」，支持多入口快捷发送与接收后自动入库。

## 小米互传

![ClipHist 小米互传界面：常用设备一键发送与接收完成自动入库](docs/images/preview-mishare.png)

- **多种发送入口** — 列表行内快捷发送图标、`Alt+S` / 多选批量发送、托盘「发送最新记录 / 选择文件」、互传窗口拖入本地文件，以及设置中可开启的**资源管理器文件右键菜单**（无需管理员权限，多选自动合并）。
- **常用设备直发与核对** — 记住上次手机与网络，在同地址或本机移动热点下自动直发并 3 秒关闭；遇到同名多设备或共享局域网 IP 变化自动暂停提示核对，并自动避让 Docker/WSL/VPN 等虚拟网卡。
- **接收完成即用** — 手机发来的文件保存到下载目录 `ClipHist 互传` 并自动加入「最近记录」顶部（不覆盖系统剪贴板），完成页支持一键复制与双击打开。

## 常用快捷键

| 快捷键 | 功能 |
| --- | --- |
| `Alt+C` / `Alt+P` | 打开面板 / 暂停或恢复监听 |
| `Enter` / 双击 | 复用选中记录（按设置复制或直接粘贴） |
| `Ctrl+Enter` | 仅复制选中记录 |
| `Alt+S` | 用小米互传发送所选内容 |
| `Space` / `Ctrl` + 悬停 | 开关小窗预览 / 临时预览 |
| `Ctrl+1` / `2` / `3` | 切换最近记录 / 收藏 / 提示词 |

完整快捷键、小米互传细则、设置项、数据存储与常见问题排查见 **[使用指南](docs/guide.md)**。

## 隐私与安全

- **纯本地数据** — 历史、收藏与提示词仅保存在 `%APPDATA%\ClipHist`，无云同步与遥测；提示词以明文保存。
- **局域网互传边界** — 免登录模式不校验设备身份，仅开窗期间（默认 10 分钟）对外可见，不同步系统剪贴板；请在可信网络使用并核对设备与 IP。
- **用户级集成** — 开机自启与资源管理器右键菜单仅写入当前用户目录/注册表，无需管理员权限，关闭开关即可清理。

## 开发与打包

```powershell
# 运行测试
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q

# 打包 Windows 单文件 EXE（输出 dist\ClipHist.exe，加 -Mode onedir 生成目录版）
powershell -ExecutionPolicy Bypass -File build_windows.ps1
```

版本变化见 [CHANGELOG.md](CHANGELOG.md)；界面图标采用 [Lucide](https://github.com/lucide-icons/lucide)，许可见 [assets/ui/LICENSE.lucide](assets/ui/LICENSE.lucide)。
