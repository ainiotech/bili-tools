---
name: bili-transcript
description: 把 B 站视频单个/批量/按关键词转成逐字稿（原文 + 大模型校对稿 + 句级时间轴），全程在本地执行。当用户说「B站逐字稿」「把这个 B 站视频转成文字」「B站转写」「字幕提取」「批量逐字稿」「关键词转写」「bilibili 视频文字稿」，或甩来 BV 号 / bilibili.com 视频链接要文字稿时使用。也用于先按关键词在 B 站搜一批视频再统一转写。
---

# B站逐字稿（bili-transcript）

## 这个 skill 干什么

把 B 站视频转成逐字稿，三种取稿方式：**单视频**（BV 号或完整 URL）、**批量**（清单文件每行一个）、**关键词**（先搜一批再全部转写）。每个视频产出三个文件：原始稿、校对稿、句级时间轴 JSON。

**全部在你自己的电脑上跑**：命令是本地 `python -m bili_tools.transcript ...`，没有服务器、没有远程执行。转写时工具自己取音频（内部完成），**不需要**先用 bili-download 下载视频文件。

取稿路线按顺序试：**视频自带 CC 字幕（免费）→ 大模型听音识别（付费，约几分钱/条）→ 硅基流动识别（免费额度的替代方案）**。一条 `auto` 命令自动逐级尝试，不用人挑。

## 前提

- 项目仓库根目录，依赖已装（`pip install -e .`；未装则命令前加 `PYTHONPATH=src`）。
- 仓根 `.env` 决定哪些路线可走（`cp .env.example .env` 后按需填；缺什么会怎样见「成本」表和主入口 skill 的配置引导）。
- 没字幕的视频走识别时需要 ffmpeg 切片长音频：系统 PATH 里有即可，或 `.env` 里 `BILI_TRANSCRIBE_FFMPEG` 指定其路径。
- 凭证：工具自己按顺序取——`--cookie-file` 指定的池 > 仓根 `.data/bili_cookies.json` 凭证池轮转取号 > 环境变量 `BILI_COOKIE`/`BILIBILI_COOKIE` > 未登录（会打印风控警告）。**命令与日志里永远不出现 cookie 明文。**

## 怎么调

**第一步永远是自检**（免费，只调 B 站公开接口；报告池内号数、每个号在线是否有效、各级转写当前可用与否）：

```bash
python -m bili_tools.transcript --check
```

**单视频**（BV 号或完整 URL；产物默认落 `out/transcripts/`）：

```bash
python -m bili_tools.transcript BV1xx411c7mD
```

**关键词**（先搜后转，搜索本身免费；含空格的词用双引号包裹即可）：

```bash
python -m bili_tools.transcript --keyword "北欧风 装修" --max-results 5
```

**批量**（清单文件每行一个 BV 号或 URL）：

```bash
python -m bili_tools.transcript --batch list.txt
```

用户没同意花钱时，一律加零费用硬闸门 `--free-only`（只认 CC 字幕，拿不到就如实失败）。

## 参数

| 参数 | 作用 |
| --- | --- |
| `video`（位置参数） | 单视频：BV 号或完整视频 URL（b23 短链不支持） |
| `--batch FILE` | 批量清单文件，每行一个 BV 号或 URL |
| `--keyword WORD` | 关键词，经 B 站搜索后批量转写 |
| `--max-results N` | 关键词模式最多转写几个视频，默认 10 |
| `--out DIR` | 产物输出目录，默认 `out/transcripts` |
| `--cookie-file PATH` | 显式指定凭证池 JSON 文件（默认用仓根 `.data/bili_cookies.json`） |
| `--channel auto\|cc\|siliconflow` | 转写路线：`auto`=CC 字幕→大模型识别→硅基流动 逐级尝试（默认）；`cc`=只认 CC 字幕；`siliconflow`=直接走硅基流动识别 |
| `--concurrency N` | 批量并发数，默认 12 |
| `--free-only` | 零费用硬闸门：强制只走 CC 字幕，不装配大模型识别、硅基流动和校对 |
| `--check` | 自检：凭证池号数与在线有效性、各转写路线可用性（只调免费 B 站接口） |
| `--verbose` / `-v` | 调试日志 |

## 成本：哪些要钱，哪些不要

| 路线 | 触发条件 | 费用 |
| --- | --- | --- |
| CC 字幕 | 视频自带字幕轨时优先 | **免费**（需要有效登录凭证，匿名基本拿不到字幕轨） |
| 大模型听音识别（Gemini 通道） | 没字幕时的第二条路 | **付费**，约几分钱/条 |
| 硅基流动识别 | 大模型识别不可用时的替代方案 | 服务商免费额度内不花钱；但每条命令的汇总输出按保守口径标「付费=是」——**费用转述以命令输出为准，宁多报不少报** |
| 大模型校对 | 转写完成后对稿 | **付费**（小额，`.env` 有 `NEWAPI_KEY` 才跑） |

- 默认 `auto` 路线下，没字幕的视频会自动走到大模型识别——**这就是要花钱的那一步**：开跑前 stdout 会打成本提示，汇总里每个视频明写「付费=是（…）」。动手前先向用户确认费用。
- 用户没明确同意花钱时，一律加 `--free-only`，绝不偷偷升到付费级。
- GPU 租用烧钱档本项目**不提供、不支持**，链路里没有这一档，相关环境变量不生效。

## 产物

每个视频三个文件，落在 `--out` 目录（默认 `out/transcripts/`）：

- `{BV}_raw.txt` —— 原始稿；
- `{BV}_corrected.txt` —— 大模型校对稿（校对没跑时与原稿相同，见下节）；
- `{BV}.segments.json` —— 句级时间轴 + 如实记录本条稿子来路的字段：
  - `correction_skipped`：校对是否被跳过（true = 这一步没有大模型参与）；
  - `corrected_equals_raw`：校对稿是否与原稿一字不差；
  - `degraded` / `degraded_reason`：是否因大模型识别不可用改走了硅基流动、原因是什么；
  - `paid`：本条走了哪些付费出口（数组，如 `["转写通道=gemini", "LLM纠错"]`）。

stdout 末尾有逐条汇总：状态/所用通道/是否付费/降级说明/产物路径。有失败时退出码非 0：**0** 全部成功；**1** 有视频失败（含全部输入被跳过）；**2** 参数错误；**3** 环境缺依赖（提示 `pip install -e .`）；**130** 用户中断。把汇总和产物路径如实转述给用户。

## 这一步没有大模型参与，必须说（降级必报）

出现以下任一情况，交付时必须向用户明说「这一步没有大模型参与」及质量影响，不许当正常结果悄悄交付：

1. 校对稿与原稿相同（`corrected_equals_raw` 为 true 且 `correction_skipped` 为 true）——通常是没配 `NEWAPI_KEY`，稿子里的错别字没人校对；
2. 没字幕的视频本该走大模型识别、实际改走了硅基流动或如实失败（`degraded` 为 true 或有报错）；
3. 用户主动加了 `--free-only` 时，校对稿=原稿属预期，一句话带过即可。

## 登录凭证失效怎么办（本地扫码补号）

`--check` 看到某号「在线校验=失败」说明 cookie 过期了。补号必须**用户本人手机扫码**：

```bash
python -m bili_tools.credit_farm --login-one <号名>
```

1. 命令在 `.data/qrcode_<号名>.png` 生成二维码图片（每张约 3 分钟有效，超时自动换码，最多 3 张），把图片展示给用户，让他用手机 B 站 App 扫码并在手机上确认；
2. 同名扫码 = 更新这个号的凭证并恢复启用；池文件不存在会自动创建，起个新号名就是加一个新号；
3. 扫完再跑一次 `python -m bili_tools.credit_farm --check`（或 `--login-one` 用的池默认与转写共用仓根 `.data/bili_cookies.json`），确认「在线校验=通过」。

`credit_farm` 的可选参数只有 `--file`/`--state-file`/`--qr-output-dir`/`--max-failures`/`--timeout`，没有其他常驻守护类开关。不要试图绕过风控或伪造 cookie；凭证内容（cookie 值）任何情况下不进对话、日志和 Git。

## 常见坑

- **b23 短链不支持**：命令会拒绝 `https://b23.tv/xxx`，让用户点开短链复制完整 URL 或 BV 号。
- **匿名基本拿不到 CC 字幕**：池里没号时自检会提示「受限」，先引导用户扫码入池再转写，不要空跑一轮把失败当结论。
- **没装 ffmpeg**：没字幕的长音频无法切片转码，识别通道不可用并如实报错（不会偷偷降质）；装 ffmpeg 或在 `.env` 配 `BILI_TRANSCRIBE_FFMPEG`。
- **关键词模式内置搜索**：要逐字稿时别先手动跑 bili-search 再拼清单，`--keyword` 一步到位；用户想先看清单挑片子，才走 search→transcript 组合。
- **「付费=是」以输出为准**：汇总里每个视频的付费标注是保守口径（硅基流动也标付费），转述时不要自行改口说「这个免费」。
- **别把 cookie 打印出来**：工具和凭证池自己管理凭证，agent 不需要（也不应该）读 cookie 内容。
