---
name: bili-stats
description: 批量采集 B 站视频统计数据（播放/点赞/评论/投币/收藏/转发/弹幕数）。当用户说「B站视频数据」「批量看这几个 BV 的数据」「这批视频播放点赞收藏」「视频热度统计」「bili-stats」，或甩来一批 BV 号/视频链接要统计口径时使用。全部走 B 站免费 API，零 LLM、零付费。
---

# B站视频统计（bili-stats）

## 这个 skill 干什么

给若干 BV 号 / 视频 URL（位置参数或 `--batch` 清单文件），批量拉取每个视频的完整统计：播放、点赞、评论数、投币、收藏、转发、弹幕数、aid。产物为每视频一个 JSON + 一份 `summary.json` 汇总。

**费用：全程免费。** 走的是 `bilibili_adapter` 零件副本（v0.15.0）的 `get_videos_stat_batch`，纯 B 站免费 API，零 LLM 调用、零付费出口。批量接口内部去重、串行限速、单条失败只降级跳过该条，不拖垮整批。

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

**若干视频**：

```bash
ssh $REMOTE "$RARGS stats --out .tmp/skill-out/$RUN_ID BV1xx411c7mD BV1yy411c7mF"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

**批量清单**：先把本地清单文件传上去，再跑，再拉回：

```bash
scp list.txt "$REMOTE:$RDIR/.tmp/skill-list-$RUN_ID.txt"
ssh $REMOTE "$RARGS stats --out .tmp/skill-out/$RUN_ID --batch .tmp/skill-list-$RUN_ID.txt"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

产物拉回后清理服务器临时目录：`ssh $REMOTE "rm -rf $RDIR/.tmp/skill-out/$RUN_ID $RDIR/.tmp/skill-list-$RUN_ID.txt"`。

常用附加参数（加在 `stats` 子命令后）：

| 参数 | 作用 |
| --- | --- |
| `--out DIR` | 产物目录，默认仓内 `out/bili-data`（skill 场景务必显式给 `.tmp/skill-out/$RUN_ID`） |
| `--cookie-file FILE` | 显式指定凭证池文件（默认仓根 `.data/bili_cookies.json`） |
| `-v` | DEBUG 日志 |

## 产物

- `{BV}.stats.json`：每视频一个，含 `status` 与 `stat` 对象（`views/likes/comments/coins/favorites/shares/danmaku/aid`）。
- `summary.json`：本次运行汇总（命令、凭证来源、成功数、每视频条目数与产物路径）。
- stdout 末尾有汇总行：每视频状态/条目数/是否付费/路径；有失败时退出码为 1。

## 凭证失效怎么办

`--check` 看到「在线校验=失败」说明号过期了。补号流程与 bili-transcript skill 相同（服务器侧 `credit_farm --login-one` 扫码，二维码拉回本地给用户扫），见该 skill 的「凭证失效怎么办」一节。不要在本地对这些账号跑扫码登录，不要试图绕过风控或伪造 cookie。

## 常见坑

- **b23 短链不支持**：脚本会拒绝 `https://b23.tv/xxx`，让用户点开短链复制完整 URL 或 BV 号。
- **无 cookie 也能跑但易被挡**：统计接口匿名请求大概率触发 -352/-412 风控；脚本取不到凭证时会打印警告并继续匿名跑，失败了先补号再重试。
- **单条失败不炸整批**：某个 BV 被零件跳过（视频删除/鉴权视频等）时，`summary.json` 里该条 `status=failed`，其余照常产出；把失败名单如实报给用户。
- **SSH 不通**：`ssh $REMOTE "echo ok"` 先探活；不通就如实告诉用户服务器连不上，不要改道在本地跑账号。
- **别把 cookie 打印出来**：脚本和凭证池自己管理凭证，agent 不需要（也不应该）读 cookie 内容。
