---
name: bili-comments
description: 采集 B 站视频热评/最新评论（WBI 评论接口，支持条数与翻页限量）。当用户说「B站评论」「拉这个视频的评论」「这批视频的热评」「视频评论区」「bili-comments」，或甩来 BV 号/视频链接要评论内容时使用。全部走 B 站免费 API，零 LLM、零付费。
---

# B站热评采集（bili-comments）

## 这个 skill 干什么

给若干 BV 号 / 视频 URL（位置参数或 `--batch` 清单文件），逐视频采集评论（默认按热度排序的热评，可切按时间），每条含作者、内容、点赞数、发布时间。产物为每视频一个 JSON + 一份 `summary.json` 汇总。限量参数控制规模：`--max-results`（每视频最多条数，默认 20）与 `--pages`（每视频最大翻页数，默认 5）。

**费用：全程免费。** 走的是 `bilibili_adapter` 零件副本（v0.15.0）的 `get_hot_comments`（WBI 签名 `/x/v2/reply/wbi/main` 游标分页），纯 B 站免费 API，零 LLM 调用、零付费出口。

**执行位置：全部在服务器（你的服务器）上跑。** 用户的 B 站账号只登录在服务器凭证农场里（有保活机制一直养着），禁止在本地登录这些账号（会互相顶号）。本 skill 的所有命令都是「SSH 到服务器执行 → 把产物拉回本地」。真正的实现是仓内脚本 `scripts/bili_data.py`（bili-tools 仓），本 skill 只是薄封装。

## 怎么调

约定（Git Bash 下）：

```bash
REMOTE="your-bili-server"                                                # SSH 别名，已配好
RDIR="/opt/bili-tools"                                     # 服务器上的代码目录
RUN=".venv/bin/python"                                         # 服务器上的 Python
RUN_ID=$(date +%Y%m%d-%H%M%S)                                  # 本次运行的产物目录名
RARGS="cd $RDIR && PYTHONPATH=src PYTHONIOENCODING=utf-8 $RUN scripts/bili_data.py"
```

**第一步永远是自检**（免费，确认凭证池活着、adapter 三方法在位）：

```bash
ssh $REMOTE "$RARGS --check"
```

**单视频热评**（限量示例：最多 50 条、最多翻 3 页）：

```bash
ssh $REMOTE "$RARGS comments --out .tmp/skill-out/$RUN_ID --max-results 50 --pages 3 BV1xx411c7mD"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

**按时间排序**：

```bash
ssh $REMOTE "$RARGS comments --out .tmp/skill-out/$RUN_ID --order time BV1xx411c7mD"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

**批量清单**：先把本地清单文件传上去，再跑，再拉回：

```bash
scp list.txt "$REMOTE:$RDIR/.tmp/skill-list-$RUN_ID.txt"
ssh $REMOTE "$RARGS comments --out .tmp/skill-out/$RUN_ID --batch .tmp/skill-list-$RUN_ID.txt"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

产物拉回后清理服务器临时目录：`ssh $REMOTE "rm -rf $RDIR/.tmp/skill-out/$RUN_ID $RDIR/.tmp/skill-list-$RUN_ID.txt"`。

常用附加参数（加在 `comments` 子命令后）：

| 参数 | 作用 |
| --- | --- |
| `--max-results N` | 每视频最多采集条数，默认 20 |
| `--pages N` | 每视频最大翻页数，默认 5 |
| `--order hot\|time` | 排序：hot=热评（默认）；time=最新 |
| `--out DIR` | 产物目录（skill 场景务必显式给 `.tmp/skill-out/$RUN_ID`） |
| `--cookie-file FILE` | 显式指定凭证池文件 |
| `-v` | DEBUG 日志 |

## 产物

- `{BV}.comments.json`：每视频一个，含 `status`、`count` 与 `comments` 数组（`author_name/content/likes/published_at` 等）。
- `summary.json`：本次运行汇总（命令、凭证来源、成功数、每视频条数与产物路径）。
- stdout 末尾有汇总行：每视频状态/条目数/是否付费/路径；有失败时退出码为 1。

## 凭证失效怎么办

同 bili-stats / bili-transcript：`--check` 见「在线校验=失败」就走服务器侧扫码补号流程，见 bili-transcript skill 的「凭证失效怎么办」一节。不要在本地登录这些账号，不要绕过风控。

## 常见坑

- **评论量大的视频很耗时**：零件内部翻页间强制限速（每页间隔不低于 1 秒），逐视频串行。热门大视频要 200 条评论意味着 10+ 页、几十秒起步——默认 20 条/5 页就是刻意保守；用户要全量时提醒耗时与风控风险，建议分批跑。
- **限量参数必须 >= 1**：`--max-results 0` 或 `--pages 0` 会被脚本以参数错误拒绝（退出码 2）。
- **热评≠全部主评论**：`--order hot` 走热度排序游标，第一页会带上置顶评论；楼层回复不在本能力范围（只采主评论层）。
- **无 cookie 大概率被 -352 挡**：评论接口对匿名会话风控最严，取不到凭证时脚本会警告并匿名试跑，失败先补号。
- **单视频失败不拖垮整批**：某 BV 缺 aid/被风控时该条 `status=failed`，其余照常产出，失败名单如实上报。
- **b23 短链不支持**；**SSH 先探活**（`ssh $REMOTE "echo ok"`）；**别打印 cookie 明文**——同工具箱其他成员。
