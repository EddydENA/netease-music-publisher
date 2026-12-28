# 网易云音乐人批量上传工具（netease-music-publisher）

> **使用前提**：本工具仅负责已入驻账号的作品预检与批量上传，**网易云音乐人身份需要自行注册与认证**。请先前往网易云音乐人开放平台（`https://music.163.com/st/musician`）完成入驻后再使用本工具。

参照 [EddydENA/fanqie-publisher](https://github.com/EddydENA/fanqie-publisher) 的架构设计：**Playwright 原生上传 + GUI/CLI 共用核心引擎 + 发前本地质检 + 发后平台对账 + 多账号会话隔离**，彻底摆脱 Chrome 扩展 `file_access_denied` 文件上传权限限制。

## 核心特点

- **双入口共用内核**：`netease_gui.py`（Tkinter 桌面窗口）与 `netease_upload.py`（命令行）共用同一套扫描、质检、配置、会话与 Playwright 上传函数。
- **零额外依赖**：仅依赖 `playwright>=1.40.0`，音质（WAV 采样率/时长）与封面尺寸（JPEG/PNG 像素宽高）均用 Python 标准库直接解析。
- **开箱支持两种目录结构**：
  1. **扁平编号配对**：`01_歌名_专辑名.wav` + `01_歌名_封面.jpg` 自动配对。
  2. **子文件夹专辑**：每个子文件夹视为 1 张专辑，内含多首音频、封面及可选的 `album.json`（模板见 `examples/album_meta.example.json`），支持在 `tracks_meta` 中为每首曲目单独配置歌名、语种、曲风、情绪、场景与主创说。
- **已实测支持向已有专辑批量追加多曲目**（2026-12-27 实测一次性向《雨夜茶室》成功追加 10 首 48kHz 无损 WAV 并进入审核）：
  - 通过 `--target-album` 或 `album.json` 的 `target_album` 字段选中已有专辑；
  - 自动按每批 5 首切分并精准定位带 `[multiple]` 属性的批量上传框，避开单曲卡片内的「替换」上传框；
  - 上传完成后按独立歌曲卡片作用域（`[data-nm-card-idx]`）逐首填齐歌名、语种、曲风、情绪、场景、AI 工具声明与专属主创说，并按文件名反推配对以防并发上传乱序。
- **安全边界清晰**：
  - `draft`（默认）：上传封面与音频、填好专辑描述与宣传文案，点击 **「保存至草稿箱」**。
  - `stage`：有头浏览器传完并填好表单后**暂停在签约授权之前**，由你亲自核对 AI 属性申报与协议条款后提交。
  - `publish`：自动推进到第 3 步签约授权页并主动切换为 **「非独家永久授权」**（避开默认独家 3 年），停在手机短信验证码前由你亲自确认提交。
  - 绝不自动越权签署独家协议、绝不绕过验证码、默认如实追加 AI 辅助创作披露语。

## 快速开始（Windows）

1. 双击 **`run.bat`**（无黑框启动桌面 GUI；排错可运行 `run.bat debug`）。
2. 点右上角 **「登录 / 新建」**，在弹出的 Chromium 中扫码登录网易云音乐人，进入后台后点提示框「确定」保存本地会话 `auth_<账号>.json`。
3. 默认会自动扫描 `../首批试水作品/` 并显示质检结果；确认全部通过后点 **「开始上传」**（建议先用「存草稿箱」或「半自动预填」）。

## CLI 常用命令

```bash
# 1. 扫码登录并保存会话（仅首次需要）
python netease_upload.py login --account main

# 2. 离线扫描并做音频/封面质检（不启动浏览器）
python netease_upload.py scan "./music"

# 3. 演练预检（--dry-run 不启动浏览器也不上传）
python netease_upload.py upload "./music" --dry-run

# 4. 仅上传第 1 张到草稿箱
python netease_upload.py upload "./music" --account main --filter 1 --mode draft

# 5. 半自动预填（有头浏览器停在签约授权前）
python netease_upload.py upload "./music" --account main --filter 1 --mode stage

# 6. 向已有专辑批量追加多曲目并直达非独家永久授权签约页（需人工短信验证）
python netease_upload.py upload "./album_expand_pack" --account main --target-album "专辑名称" --mode publish

# 7. 平台对账
python netease_upload.py audit "./music" --account main
```

## 运行单元测试

```bash
python -m unittest discover -s tests -v
```
