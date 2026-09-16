# bili-tools

**bili-tools（B 站工具箱）**：围绕「搜索 → 下载 → 转写逐字稿」三步流的 agent 技能包 + 自包含本地引擎。**没有服务器**——所有能力都装在你自己的电脑上运行，用你自己的 B 站账号和你自己的大模型 key，拿给其他用户或其他电脑的 Agent 就能直接用。

公开仓库：**https://github.com/ainiotech/bili-tools**（克隆地址见下文）。

## 成员

| 技能 | 作用 |
| --- | --- |
| `bili-tools` | 工具箱**主入口**：安装配置引导 + 新手教程 + 任务路由（判断用哪个成员、要不要组合） |
| `bili-search` | 按关键词在 B 站搜视频，产出清单 JSON（标题/UP主/播放/发布时间等） |
| `bili-download` | 下载 B 站视频到本地：默认整视频，可只抽音频 |
| `bili-transcript` | 把 B 站视频转成逐字稿（原文 + 校对稿 + 句级时间轴），支持单个/批量/关键词 |

四个技能合起来就是 bili-tools：`bili-tools` 是总入口（入口 skill 与工具箱同名，它和 `bili-search` 不是两个工具箱），成员各管一步，说明书各在 `skills/<名字>/SKILL.md`。

`skills-parked/` 里是已起草但未启用的扩展成员草稿（评论、弹幕、UP 主数据等），默认不上架。

## 安装（三步）

要求 Python 3.10+：克隆仓库 → 建虚拟环境 → 安装依赖。按你的终端选对应的一段，**整段复制**执行（注意 Windows 与 macOS/Linux 的激活脚本路径不同）：

Windows Git Bash：

```bash
git clone https://github.com/ainiotech/bili-tools.git
cd bili-tools
python -m venv .venv
source .venv/Scripts/activate
pip install -e .
cp .env.example .env
```

macOS / Linux：

```bash
git clone https://github.com/ainiotech/bili-tools.git
cd bili-tools
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
```

Windows PowerShell：

```powershell
git clone https://github.com/ainiotech/bili-tools.git
cd bili-tools
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
Copy-Item .env.example .env
```

Windows CMD：

```bat
git clone https://github.com/ainiotech/bili-tools.git
cd bili-tools
python -m venv .venv
.venv\Scripts\activate.bat
pip install -e .
copy .env.example .env
```

装好后 `python -m bili_tools.*` 命令在**任何目录**都能跑。不想安装也行，未安装时命令前需要临时指定代码位置，且**必须在仓库根目录**：Git Bash / macOS / Linux 用 `PYTHONPATH=src python -m bili_tools.search --help`；Windows PowerShell 用 `$env:PYTHONPATH="src"; python -m bili_tools.search --help`；Windows CMD 用 `set PYTHONPATH=src&& python -m bili_tools.search --help`。

验证装没装好：`python -m bili_tools.search --help` 能打印参数表即成功。

## 扫码登录（把自己的 B 站号存进本地凭证池）

搜索、字幕、下载都需要一个登录态。跑一条命令、用手机 B 站 App 扫一次码，并在**手机上点确认**，号就存进本地凭证池（**仓库根目录** `.data/bili_cookies.json`，已被 .gitignore 挡住，永不入仓）：

```bash
python -m bili_tools.credit_farm --login-one mybili   # 出码 → 手机扫码 → 手机确认
python -m bili_tools.credit_farm --check              # 逐号在线校验（免费），看到「在线校验=通过」即完成
```

二维码双通道出码：**字符二维码**直接打印在终端里，手机对着屏幕扫（Git Bash / Windows Terminal / 常见 Unix 终端，深色浅色主题都行）；**图片二维码**存为 `.data/qrcode_mybili_<第几张>.png`（文件名带张序，每张码一个独立文件，以命令输出里打印的路径为准），任何能看图的界面都能扫——在 Agent 聊天界面里跑的，让 Agent 把这张图展示给你扫。每张码约 3 分钟有效，超时自动换新码，最多 3 张；三张都没成就重跑同一条命令。

号名（`mybili`）随便起；以后号过期，重复第一条命令同名扫码即可更新。完整小白版步骤（为什么扫、扫哪个、在哪确认、失败怎么办）见 [docs/SETUP.md](docs/SETUP.md) 第 1 节。

> 取号路径逐命令不同（与代码对齐）：扫码（credit_farm）`--file` > **仓根** `.data/bili_cookies.json`（扫码默认写这份）；转写（transcript）`--cookie-file` > 仓根池（固定仓根）> 进程 `BILI_COOKIE` > 进程 `BILIBILI_COOKIE`；搜索/下载 进程 `BILI_COOKIE` > `--credentials-file` > 进程 `BILI_CREDENTIALS_FILE` > **运行目录 `.data/bili_cookies.json`（存在即优先）** > 仓根池。跨目录跑又要求同一号池时：统一在仓库根目录执行，或显式传参——**写进 `.env` 对这些凭证项无效**（详见 SETUP 第 1 节）。

## 快速上手（三条命令）

下文 `BV1DEMO0000x` 是**示例占位 BV 号**（假号），换成你自己的视频：

```bash
# 1. 搜索：按关键词出一份视频清单
python -m bili_tools.search "职场干货" --max-results 20 -o out/search.json

# 2. 下载：把视频文件拿到本地（加 --audio-only 只要音频）
python -m bili_tools.download BV1DEMO0000x -o downloads

# 3. 转写：把视频转成逐字稿（先自检；没字幕的视频走大模型识别要花钱，加 --free-only 则只认免费字幕）
python -m bili_tools.transcript --check
python -m bili_tools.transcript BV1DEMO0000x
```

## 配置（重要：不配也能用，但只有免费档）

复制仓根 `.env.example` 为 `.env`，按需填 key。**`.env` 的完整路径看 `--check` 输出**：`python -m bili_tools.transcript --check` 会在输出靠前位置打印「配置文件 .env：<完整绝对路径>（存在/不存在）」（路径由包自行定位、与凭证池同源，不依赖运行目录，**以它打印的为准**），文件不存在时同一处还给出三终端复制模板命令。**不配大模型 key 的后果必须知道**：逐字稿只有视频自带 CC 字幕的能免费转，没字幕的视频转不了，校对稿也不会经过大模型校对（校对稿=原稿）；搜索、下载不受影响，照常免费。**配了 `NEWAPI_KEY` 就必须同时配 `NEWAPI_BASE`**（网关地址通常以 `/v1` 结尾）：只配 key 时付费级照样装配发起调用——识别打到代码默认的本机地址（几乎必然连不上），校对打到 OpenAI 官方地址（key 若恰在那边有效会**真实计费**）；`--check` 的红灯只是提示不拦运行，确认零费用要靠 `--free-only`。另注意：文本环节（校对/选词）任意 OpenAI 兼容网关都行，**听音识别有额外音频兼容要求且公开网关未经本项目验证**，别把「配好网关」当成「没字幕一定能转」。**逐项说明与新手引导步骤见 [docs/SETUP.md](docs/SETUP.md) 第 2 节**；把工具箱装给别人的 Agent 时，让它读主入口 skill `skills/bili-tools/SKILL.md` 的「安装与自检」「第一次使用先做配置检查」两节，它会带着用户补。

关键变量一览（都可选，留空 = 对应能力如实降级）：

- `NEWAPI_KEY` / `NEWAPI_BASE`：大模型网关（没字幕视频的识别、逐字稿校对、搜索智能选词共用；**两个要一起配**）
- `SILICONFLOW_API_KEY`：备用识别方案（免费额度）
- B 站 cookie / 池文件路径**不是 `.env` 变量**：正常用法扫码入池（`.env` 里一行都不用填）；应急 cookie（进程环境变量 `BILI_COOKIE`）与自定义池路径（`--credentials-file`/`--cookie-file`/`--file` 参数）的生效方式与逐命令优先级见 [docs/SETUP.md](docs/SETUP.md) 第 1 节——把这些写进 `.env` 不会被凭证逻辑读到
- `BILI_TRANSCRIBE_FFMPEG`：ffmpeg 路径（没字幕的长音频切片用；留空自动找 PATH）

## 产品规矩

- **免费优先、付费先确认**：有字幕的转写免费；没字幕走大模型识别约几分钱/条，动手前一定问你。唯一保证零费用的档是 `--free-only`（`--channel cc` 只保证字幕获取免费，配了 key 时校对照常收费）。
- **没参与必须报**：任何环节没有大模型参与（校对跳过、识别改走替代方案），产物和输出里都如实标注，Agent 必须转述给你，禁止悄悄交付低质量结果。
- **凭证安全**：cookie 和 key 只存本地文件，永不入仓、永不进对话；命令和日志不打印凭证明文。
- GPU 租用档本项目不提供。

## 给 Agent 的安装检查清单

1. 检查引擎是否已装：`python -m bili_tools.search --help` 能否打印参数表；不能就按上面「安装（三步）」带用户克隆仓库、建 venv、`pip install -e .`；
2. `cp .env.example .env`，引导用户按需填 key（讲清不配的后果与 `NEWAPI_KEY`+`NEWAPI_BASE` 成对配置，见 docs/SETUP.md）；
3. 引导用户 `python -m bili_tools.credit_farm --login-one <号名>` 扫码入池（命令同时打印终端字符二维码并保存 PNG 图片：用户在终端前就扫屏幕，你在能看图的界面就把 PNG 展示给用户扫；扫完提醒在手机上点确认）；
4. 跑 `python -m bili_tools.transcript --check` 确认可用范围（该命令还会免费探测一次你配的网关是否可达，红绿以它的输出为准）；
5. 以后用户说「把这段 B 站视频转成文字」，从 `skills/bili-tools/SKILL.md` 路由到成员执行；给用户汇报的是结论与费用预估，不是命令输出复读。
