---
name: bili-download
description: bili-tools（B站工具箱）成员之一。把 B 站（bilibili）视频下载到本地文件：默认下载整个视频（加 --quality 得到画面+声音的 mp4，不加是 360p 只有画面），加参数只抽音频（体积小，适合做播客素材）。当用户说「下载这个 B 站视频」「把这条链接存到本地」「下载 BV 号视频」「只要这个视频的音频/声音」「B站视频下载」「bilibili download」，想要的是视频或音频文件本身（而不是逐字稿文字）时使用。注意：要的是文字稿不要用本 skill——直接走 bili-transcript，它自己会取音频，不需要先下载。
---

# B站视频下载（bili-download）

## 这个 skill 干什么

单一职责：把一个 B 站视频（BV 号或视频页链接）下载到本地。

- **默认下整个视频**：加 `--quality 720`（可选 360/480/720/1080）得到画面+声音合成好的 mp4，画面优先 H.264；**不加 `--quality` 时是 360p、只有画面没有声音**（体积小，适合截帧）；
- 加 `--audio-only` 只抽音频（默认转成 m4a，体积小得多）；
- 全部在用户自己的电脑上执行，没有服务器。

要逐字稿请直接用 `bili-transcript`（它内部自己取音轨，不需要先跑本 skill 下载）。

## 前提

- 引擎已安装：`pip install -e .` 装好后命令在**任何目录**可跑；未安装时须在**仓库根目录**临时指定代码位置——Git Bash / macOS / Linux：`PYTHONPATH=src python -m bili_tools.download ...`；Windows PowerShell：`$env:PYTHONPATH="src"; python -m ...`；Windows CMD：`set PYTHONPATH=src&& python -m ...`。装没装好可用 `python -m bili_tools.download --help` 验证（能打印参数表即在）。缺依赖会退出码 3 并给中文提示。
- 凭证：工具自己按真实优先级取——**进程环境变量** `BILI_COOKIE` > `--credentials-file` > **进程环境变量** `BILI_CREDENTIALS_FILE` > 命令**运行目录**下的 `.data/bili_cookies.json`（存在即优先）> **仓库根目录** `.data/bili_cookies.json`（`--login-one` 扫码默认写这份）。⚠️ **本命令不读 `.env` 文件**：`BILI_COOKIE`/`BILI_CREDENTIALS_FILE` 只认终端导出的进程环境变量，`BILIBILI_COOKIE` 也不认；跨目录跑又要求同池时显式 `--credentials-file <仓根>/.data/bili_cookies.json`。取不到会以未登录状态尝试下载（公开视频通常也能下，会员/受限视频会失败）并打印提示。**命令与日志里永远不出现 cookie 明文。**
- 需要 ffmpeg 做音频转码/合成：系统 PATH 里有 ffmpeg 即可，或用 `--ffmpeg-path` 指定路径。

## 怎么调

`BV1DEMO0000x` 为示例占位 BV 号（假号），换成你要下载的真实视频：

```bash
# 下载整个视频（默认行为）到 downloads 目录
python -m bili_tools.download BV1DEMO0000x -o downloads

# 要能直接播放的视频（有声音）：指定清晰度
python -m bili_tools.download BV1DEMO0000x --quality 720 -o downloads

# 给的是完整视频页链接也行
python -m bili_tools.download "https://www.bilibili.com/video/BV1DEMO0000x" -o downloads

# 只要音频（默认转 m4a）
python -m bili_tools.download BV1DEMO0000x --audio-only -o downloads
```

## 参数

| 参数 | 作用 |
| --- | --- |
| `video`（位置参数） | 必填，BV 号或视频页 URL |
| `--audio-only` | 只下载音频流（体积小；不加则下整视频） |
| `--full-video` | 下载整视频（默认就是这个行为，显式写出来更清楚，与 `--audio-only` 二选一） |
| `--quality N` | 整视频清晰度上限，可选 360/480/720/1080。指定后下载带声音的 mp4（画面优先 H.264）；不指定时沿用旧行为：360p、只有画面没有声音。加了 `--audio-only` 时不起作用 |
| `--audio-format FMT` | 音频目标格式，默认 `m4a`（与原始流格式一致时跳过转码） |
| `-o/--output DIR` | 输出目录，默认当前目录 |
| `--credentials-file PATH` | 本地凭证池文件路径。不指定该参数时按 进程环境变量 `BILI_CREDENTIALS_FILE` > 运行目录 `.data/bili_cookies.json`（存在即用）> 仓根 `.data/bili_cookies.json` 依次取池；本命令不读 `.env`，环境变量只认终端导出的进程值 |
| `--no-cookie` | 不使用任何凭证（公开视频通常也能下，受限视频会失败） |
| `--no-direct-link` | 跳过高清直链路径，直接用 yt-dlp 下载（排障用） |
| `--ffmpeg-path PATH` | ffmpeg 可执行文件路径（默认从 PATH 找；缺失时保留原始格式） |

## 产物与输出

成功时终端打印：

```
下载完成: <本地文件路径>
文件大小: <字节数> bytes
时长: <秒数> 秒
```

失败时报「下载失败: <人话原因>」（例如给了无效 BV 号会直说「这不是有效的 B 站视频编号或链接（BV 号或完整 URL），请检查后重试」），退出码非 0。转述给用户的是**结论**——下到了哪个文件、多大、什么格式，不是终端输出的逐行复读；打印 `[注意]` 行时（例如没找到 ffmpeg、保留了原始音频格式）必须把这条质量/形态信息用人话带上，不许吞掉。

## 成本

下载全程走 B 站公开链路，**免费**，不碰任何大模型。

## 登录凭证失效怎么办

下载失败且报错像登录/风控问题（受限、需登录、-352/-412）时：

1. 先跑免费自检：`python -m bili_tools.transcript --check`，确认凭证池里哪个账号「在线校验=失败」；
2. 号过期由用户本人手机扫码更新：`python -m bili_tools.credit_farm --login-one <原号名>`。命令同时打印终端可扫的字符二维码并保存图片（**仓根** `.data/qrcode_<号名>_<第几张>.png`，文件名带张序，以命令输出里打印的图片路径为准）——用户在终端前就扫屏幕字符码；Agent 界面（能看图）就把 PNG 图片展示给用户扫；扫完**必须在手机上点「确认登录」**才算成，每张码约 3 分钟有效、超时自动换码（最多 3 张）；
3. 池里没号也可以先试 `--no-cookie` 下公开视频；
4. 不要试图伪造或读取 cookie 内容。会员专属内容不要尝试绕过。

## 常见坑

- **要逐字稿别绕道下载**：用户说「转成文字」时直接走 `bili-transcript`，不要先下载再转写。
- **没装 ffmpeg**：音频会保留原始格式（可能不是 m4a）并打印 `[注意]`，如实告知用户拿到的文件是什么格式；想转 m4a 就先装 ffmpeg。
- **b23.tv 短链打不开就换形式**：让用户点开短链复制完整 URL 或直接给 BV 号。
- **受限视频需要登录**：会员/付费内容未登录会失败，属正常边界，如实报告，不要尝试绕过。
- **高清下载失败**：可加 `--no-direct-link` 换 yt-dlp 路径重试一次，仍失败就如实报告原因。
- **输出目录不存在会自动创建**：给相对路径即可（如 `-o downloads`）。
