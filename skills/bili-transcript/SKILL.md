---
name: bili-transcript
description: bili-tools（B站工具箱）成员之一。把 B 站视频单个/批量/按关键词转成逐字稿（原文 + 大模型校对稿 + 句级时间轴），全程在本地执行。当用户说「B站逐字稿」「把这个 B 站视频转成文字」「B站转写」「字幕提取」「批量逐字稿」「关键词转写」「bilibili 视频文字稿」，或甩来 BV 号 / bilibili.com 视频链接要文字稿时使用。也用于先按关键词在 B 站搜一批视频再统一转写。
---

# B站逐字稿（bili-transcript）

## 这个 skill 干什么

把 B 站视频转成逐字稿，三种取稿方式：**单视频**（BV 号或完整 URL）、**批量**（清单文件每行一个）、**关键词**（先搜一批再全部转写）。每个视频产出三个文件：原始稿、校对稿、句级时间轴 JSON。

**全部在你自己的电脑上跑**：命令是本地 `python -m bili_tools.transcript ...`，没有服务器、没有远程执行。转写时工具自己取音频（内部完成），**不需要**先用 bili-download 下载视频文件。

取稿路线按顺序试：**视频自带 CC 字幕（免费）→ 大模型听音识别（付费，约几分钱/条）→ 硅基流动识别（免费额度的替代方案）**。一条 `auto` 命令自动逐级尝试，不用人挑。

## 前提

- 引擎已安装：`pip install -e .` 装好后命令在**任何目录**可跑；未安装时须在**仓库根目录**临时指定代码位置——Git Bash / macOS / Linux：`PYTHONPATH=src python -m bili_tools.transcript ...`；Windows PowerShell：`$env:PYTHONPATH="src"; python -m ...`；Windows CMD：`set PYTHONPATH=src&& python -m ...`。装没装好可用 `python -m bili_tools.transcript --help` 验证（能打印参数表即在）。缺依赖（如 httpx）会退出码 3 并给中文提示，不会甩裸 traceback。
- 仓根 `.env` 决定哪些路线可走（`cp .env.example .env` 后按需填；缺什么会怎样见「成本」表和主入口 skill 的配置引导）。注意：付费级**只凭 `NEWAPI_KEY` 存在就装配**，`NEWAPI_BASE` 留空不会禁用它们，只会让请求打到代码默认地址（识别→本机 `http://127.0.0.1:3000/v1`、校对→`https://api.openai.com/v1`，后者若接受你的 key 会真实计费），`--check` 红灯只是提示不拦运行——配了 key 必须同时配 base，零费用唯一保证是 `--free-only`。另：听音识别对网关有超出文本兼容的音频要求（音频以 `data:audio/*` 放 `image_url` 块、需网关转 Gemini inline_data），公开托管网关未经本项目端到端验证，详见 SETUP 第 2 节。
- 没字幕的视频走识别时需要 ffmpeg 切片长音频：系统 PATH 里有即可，或 `.env` 里 `BILI_TRANSCRIBE_FFMPEG` 指定其路径。
- 凭证：工具自己按真实优先级取——`--cookie-file` 指定的池 > **仓根** `.data/bili_cookies.json` 凭证池轮转取号（固定仓根，**不**像搜索/下载那样先看运行目录）> **进程环境变量** `BILI_COOKIE` > **进程环境变量** `BILIBILI_COOKIE` > 未登录（会打印风控警告）。⚠️ 取号发生在 `.env` 注入之前，**`.env` 里配 `BILI_COOKIE`/`BILIBILI_COOKIE` 对本命令无效**，应急 cookie 只能在当前终端导出（PowerShell `$env:BILI_COOKIE = '<你的cookie串>'`；CMD `set BILI_COOKIE=<你的cookie串>`；Git Bash `export BILI_COOKIE='<你的cookie串>'`）。**命令与日志里永远不出现 cookie 明文。**

## 怎么调

**第一步永远是自检**（只调 B 站公开接口 + 对你配的网关发一次免费连通性探测，不产生任何费用；报告池内号数与每个号在线是否有效、网关是否应答正常、各级转写当前可用与否）：

```bash
python -m bili_tools.transcript --check
```

以下 `<BV号>` 均为示例占位（如 `BV1DEMO0000x`），换成你要转写的真实视频。

**单视频**（BV 号或完整 URL；产物默认落 `out/transcripts/`）：

```bash
python -m bili_tools.transcript BV1DEMO0000x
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
| `--check` | 自检：凭证池号数/在线有效性、大模型网关连通性、各转写级可用性（只调免费接口，不产生费用） |
| `--verbose` / `-v` | 调试日志 |

## 成本：哪些要钱，哪些不要

| 路线（stdout 人话名） | 触发条件 | 费用 |
| --- | --- | --- |
| CC 字幕 | 视频自带字幕轨时优先 | **免费**（需要有效登录凭证，匿名基本拿不到字幕轨） |
| 大模型听音识别 | 没字幕时的第二条路（要求网关支持本项目的音频载荷，见 SETUP 第 2 节——`--check` 绿灯≠此级可用） | **付费**，约几分钱/条 |
| 硅基流动识别 | 大模型听音识别不可用时的替代方案 | 服务商免费额度内不花钱；但每条命令的汇总输出按保守口径标「付费=是」——**费用转述以命令输出为准，宁多报不少报** |
| 大模型校对 | 转写完成后对稿 | **付费**（小额，`.env` 配了 `NEWAPI_KEY` 即装配运行、base 留空时打到 OpenAI 官方地址——key 若有效照常计费；`--free-only` 连它也不装配） |

- 默认 `auto` 路线下，没字幕的视频会自动走到大模型听音识别——**这就是要花钱的那一步**。成本提示**只在对应付费级真装配时**（`.env` 里配了对应 key）才会在开跑前打出来；一个付费级都没装配时，命令会如实说「无 CC 字幕的视频会失败，不会产生费用」，不会虚惊一场。拿到结果后，汇总里每个视频明写「付费=是（…）」或「付费=否」。动手前先向用户确认费用。
- `--channel cc` **不等于零费用**：它只保证「CC 字幕获取」这一步免费，配了 `NEWAPI_KEY` 时大模型校对同样已装配，拿到字幕后仍会产生付费调用。唯一保证零费用的档是 `--free-only`（识别、硅基、校对一律不装配）。
- 用户没明确同意花钱时，一律加 `--free-only`，绝不偷偷升到付费级。
- GPU 租用烧钱档本项目**不提供、不支持**，链路里没有这一档，相关环境变量不生效。

## 产物

每个视频三个文件，落在 `--out` 目录（默认 `out/transcripts/`）：

- `{BV}_raw.txt` —— 原始稿；
- `{BV}_corrected.txt` —— 大模型校对稿（校对没跑时与原稿相同，见下节）；
- `{BV}.segments.json` —— 句级时间轴 + 如实记录本条稿子来路的字段（**JSON 里是内部口径的字段值，供程序识别；给用户看的人话在 stdout**，见下）：
  - `correction_skipped`：校对是否被跳过（true = 这一步没有大模型参与）；
  - `corrected_equals_raw`：校对稿是否与原稿一字不差；
  - `degraded` / `degraded_reason`：是否因大模型听音识别不可用改走了硅基流动；`degraded_reason` 现在是**人话原因串**（直接可转述给用户的那种，如识别调用失败的具体原因）；
  - `paid`：本条走了哪些付费出口（内部口径数组，如 `["转写通道=gemini", "LLM纠错"]`——`gemini` 对应 stdout 的「大模型听音识别」、`LLM纠错` 对应「大模型校对」）。

stdout 末尾有逐条汇总，全部用人话名（CC 字幕 / 大模型听音识别 / 硅基流动识别 / 大模型校对，不出现内部通道名）：`[i/n] <BV>｜状态=…｜通道=…｜付费=是（大模型听音识别、大模型校对）或 付费=否`，另附「降级：…」行与产物路径。**给用户的是结论与费用预估（如「这 5 条里 4 条走了免费字幕，1 条走了识别花了几分钱」），不是 stdout 逐行复读**；但降级行、付费标注必须一条不落用地体现在你的转述里。有失败时退出码非 0：**0** 全部成功；**1** 有视频失败（含全部输入被跳过）；**2** 参数错误；**3** 环境缺依赖（提示 `pip install -e .`）；**130** 用户中断。

## 这一步没有大模型参与，必须说（降级必报）

出现以下任一情况，交付时必须向用户明说「这一步没有大模型参与」及质量影响，不许当正常结果悄悄交付：

1. 校对稿与原稿相同（`corrected_equals_raw` 为 true；`correction_skipped` 为 true 表示校对没装配，stdout 汇总有「降级：大模型校对未跑（纠错稿=原稿，这一步没有大模型参与）」行）——通常是没配 `NEWAPI_KEY`；配了 key 但地址/模型名不对时调用会失败、稿子同样回落原文（日志有「大模型校对失败」记录），两种情况都是稿子里的错别字没人校对；
2. 没字幕的视频本该走大模型听音识别、实际改走了硅基流动识别或如实失败（`degraded` 为 true；stdout「降级：…」后的人话原因串可直接转述给用户）；
3. 用户主动加了 `--free-only` 时，校对稿=原稿属预期，一句话带过即可。

## 登录凭证失效怎么办（本地扫码补号）

`--check` 看到某号「在线校验=失败」说明 cookie 过期了。补号必须**用户本人手机扫码**：

```bash
python -m bili_tools.credit_farm --login-one <号名>
```

1. 命令出码走双通道：终端直接打印**字符二维码**（白底黑码，手机 B 站 App 对着屏幕扫），同时把**图片二维码**存到 `.data/qrcode_<号名>_<第几张>.png`（文件名带张序，每张码一个独立文件、换码不覆盖旧图，以命令输出里打印的图片路径为准；每张约 3 分钟有效，超时自动换码，最多 3 张，每张新码都走这两个通道）。用户在终端前就扫屏幕；Agent 界面（能看图）就把 PNG 图片展示给用户，让他用手机 B 站 App 扫码并在手机上确认；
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
