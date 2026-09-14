---
name: bili-search
description: bili-tools（B站工具箱）成员之一。按关键词在 B 站（bilibili）站内搜索视频，在本地产出一份视频清单 JSON（标题、BV 号、UP 主及粉丝数、播放量、点赞、发布时间），自带拉黑词预检、短视频与陈旧低播放过滤。当用户说「B站搜视频」「在 B 站找 XX 内容」「按关键词收集 B 站视频」「搜一批 XX 对标视频」，或后续要选标/看时段需要先拿一份清单时使用。
---

# B站关键词搜索（bili-search）

## 这个 skill 干什么

输入一个关键词，在本地输出一份视频清单 JSON。搜索链路内置：拉黑词预检 → 样本搜索 → （可选）大模型判断要不要换更准的词 → 正式搜索 → 过滤排序 → 批量补齐 UP 主粉丝数。

**全部在你自己的电脑上跑**：命令是本地 `python -m bili_tools.search ...`，没有服务器、没有远程执行。

大模型选词是可选环节：仓根 `.env` 里配了 `NEWAPI_KEY` + `NEWAPI_BASE` **两个都有**才启用（只配 key 不配地址也会跳过）；未配置或调用失败时**沿用用户原词继续搜索**，不会阻断任务，产物里 `stats.probe_skipped`/`stats.probe_error` 字段如实记录，stderr 会打「[降级必报]」行。**这一步没有大模型参与时必须告诉用户**：用的是他给的原词，没做智能换词，不许当成正常结果悄悄交付。

## 前提

- 引擎已安装：`pip install -e .` 装好后命令在**任何目录**可跑；未安装时须在**仓库根目录**临时指定代码位置——Git Bash / macOS / Linux：`PYTHONPATH=src python -m bili_tools.search ...`；Windows PowerShell：`$env:PYTHONPATH="src"; python -m ...`；Windows CMD：`set PYTHONPATH=src&& python -m ...`。装没装好可用 `python -m bili_tools.search --help` 验证（能打印参数表即在）。缺依赖会退出码 3 并给中文提示。
- 凭证：工具自己按真实优先级取——**进程环境变量** `BILI_COOKIE` > `--credentials-file` > **进程环境变量** `BILI_CREDENTIALS_FILE` > 命令**运行目录**下的 `.data/bili_cookies.json`（存在即优先）> **仓库根目录** `.data/bili_cookies.json`（`--login-one` 扫码默认写这份）。⚠️ **`BILI_COOKIE` / `BILI_CREDENTIALS_FILE` 只认终端导出的进程环境变量，写进仓根 `.env` 对本命令无效**（search 不把 `.env` 注入这些凭证项）；`BILIBILI_COOKIE` 这个旧名 search 也不认。要跨目录始终用同一个池：显式 `--credentials-file <仓根>/.data/bili_cookies.json`，别指望 `.env`。取不到就以未登录状态搜索（结果可能更少、更易被 B 站拦截）。**命令与日志里永远不出现 cookie 明文。**

## 怎么调

```bash
python -m bili_tools.search "职场干货" --max-results 20 --auto -o out/search.json
```

关键词含空格直接用双引号包裹；不加 `-o` 时产物打印到终端。

## 参数

| 参数 | 作用 |
| --- | --- |
| `关键词`（位置参数） | 必填，搜索关键词 |
| `--max-results N` | 最大结果数，默认 20 |
| `--auto` | 出现候选改写词时自动采用首选并经模型判定后正式换词搜索；**不加也照常完成搜索**（用原关键词），候选词只记录在产物 `stats.candidates` 里供人工参考 |
| `--min-duration S` | 最低视频时长（秒），低于被过滤，默认 30 |
| `--stale-days N` | 陈旧判定天数阈值，默认 90 |
| `--stale-min-views N` | 陈旧视频最低播放量阈值，默认 100（发布超过 stale-days 天且播放低于此值的视频被过滤） |
| `--no-enrich-fans` | 关闭 UP 主粉丝数补齐（默认开启，走 B 站公开接口，免费） |
| `-o/--output PATH` | 产物 JSON 路径（不指定则打印到终端） |
| `--credentials-file PATH` | 本地凭证池文件路径。不指定该参数时按 进程环境变量 `BILI_CREDENTIALS_FILE` > 运行目录 `.data/bili_cookies.json`（存在即用）> 仓根 `.data/bili_cookies.json` 依次取池；`BILI_CREDENTIALS_FILE` **只认终端导出的进程值，写 `.env` 无效** |
| `--sample-size N` | 喂给大模型看样的样本条数，默认 20 |
| `--max-candidates N` | 最多采纳的候选改写词数，默认 5 |
| `--no-cookie` | 不使用任何凭证（公开接口匿名搜索，结果可能更少） |

## 产物

JSON 结构为 `{"stats": {...}, "videos": [...]}`。每条视频含 `video_id`（BV 号）、`title`、`author_name`、`author_id`、`views`、`likes`、`comments`、`fans_count`、`duration`、`published_at` 等字段。`stats` 里记录搜索过程：样本数/原始条数/过滤后条数/最终条数，以及选词环节的如实标记（`probe_skipped`、`probe_error`、`candidates` 等）。stderr 末尾有统计摘要与「降级必报」「候选词」提示行。

## 成本

搜索与粉丝补齐全走 B 站公开接口，**免费**。选词环节未配置大模型 key 时跳过（一分钱不花，但要用你的原词）；配置了也只有一笔小额判定调用（几分钱级）。不涉及任何 GPU 或付费识别。

## 登录凭证失效怎么办

返回条数全空、stderr 出现风控或登录相关报错（-352/-412）时：

1. 先跑免费自检：`python -m bili_tools.transcript --check`，确认凭证池里哪个账号「在线校验=失败」；
2. 号过期由用户本人手机扫码更新：`python -m bili_tools.credit_farm --login-one <原号名>`。命令同时打印终端可扫的字符二维码并保存图片（`.data/qrcode_<号名>_<第几张>.png`，文件名带张序，以命令输出里打印的图片路径为准）——用户在终端前就扫屏幕字符码；Agent 界面（能看图）就把 PNG 图片展示给用户扫；
3. 不要试图伪造或读取 cookie 内容，不要在别人的机器上登自己的号。

## 常见坑

- **结果比 `--max-results` 少是正常现象**：短视频和陈旧低播放视频会被过滤，按实际条数如实汇报，别当成搜索失败。
- **`--auto` 不改变「搜不搜」**：不加 `--auto` 也会用原关键词照常完成搜索并出产物，不存在「停在候选词等人选」；想参考换词建议时看产物 `stats.candidates`（仅模型选词启用且产出候选时有），觉得合适可加 `--auto` 重跑或换词再搜。
- **看到「[降级必报]」就要转述，但转述不是复读**：stderr 出现「智能选词这一步没有大模型参与，用的是你的原词」类提示时，交付时用一句人话告诉用户（如「这次没做智能换词，按你原话搜的」），命令输出原文是给你的原料，别整段贴给用户。
- **关键词含拉黑词**：预检会直接拦截并说明原因，这是保护机制，不要改字绕过。
- **验证链路请用小量**：测试用 `--max-results 3` 这档即可，不要随手大池子反复打接口。
