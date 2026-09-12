---
name: bili-danmaku
description: 拉取 B 站视频弹幕（XML 接口，JSON 数据 + 时间轴 txt 双产物）。当用户说「B站弹幕」「这个视频的弹幕」「弹幕时间轴」「弹幕分析素材」「bili-danmaku」，或甩来 BV 号/视频链接要弹幕内容时使用。全部走 B 站免费 API，零 LLM、零付费。
---

# B站弹幕拉取（bili-danmaku）

## 这个 skill 干什么

给若干 BV 号 / 视频 URL（位置参数或 `--batch` 清单文件），逐视频拉取弹幕，按视频内时间升序。产物双格式：结构化 JSON（含时间秒数/文本/颜色/模式）+ 可直接读的时间轴 txt（每行 `[mm:ss] 文本`）。

**费用：全程免费。** 走的是 `bilibili_adapter` 零件副本（v0.15.0）的 `get_danmaku`（先经 view API 取 cid，再拉 `comment.bilibili.com/{cid}.xml` 弹幕 XML），纯 B 站免费 API，零 LLM 调用、零付费出口。

**匿名通常可用**：弹幕 XML 接口对匿名会话最宽松，是三个成员里对 cookie 依赖最低的一个；但脚本仍会按「--cookie-file > 凭证池 > 环境变量」取号以降低风控概率。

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

**单视频**：

```bash
ssh $REMOTE "$RARGS danmaku --out .tmp/skill-out/$RUN_ID BV1xx411c7mD"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

**批量清单**：先把本地清单文件传上去，再跑，再拉回：

```bash
scp list.txt "$REMOTE:$RDIR/.tmp/skill-list-$RUN_ID.txt"
ssh $REMOTE "$RARGS danmaku --out .tmp/skill-out/$RUN_ID --batch .tmp/skill-list-$RUN_ID.txt"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

产物拉回后清理服务器临时目录：`ssh $REMOTE "rm -rf $RDIR/.tmp/skill-out/$RUN_ID $RDIR/.tmp/skill-list-$RUN_ID.txt"`。

常用附加参数（加在 `danmaku` 子命令后）：

| 参数 | 作用 |
| --- | --- |
| `--out DIR` | 产物目录，默认仓内 `out/bili-data`（skill 场景务必显式给 `.tmp/skill-out/$RUN_ID`） |
| `--cookie-file FILE` | 显式指定凭证池文件 |
| `-v` | DEBUG 日志 |

## 产物

- `{BV}.danmaku.json`：结构化数据，`danmaku` 数组每条含 `time`（秒）、`text`、`color`、`mode`（1=滚动 4=底部 5=顶部 6=逆向）。
- `{BV}.danmaku.txt`：时间轴文本，每行 `[mm:ss] 文本`（超一小时为 `[h:mm:ss]`），适合直接阅读或喂给后续分析。
- `summary.json`：本次运行汇总（命令、凭证来源、成功数、每视频弹幕条数与产物路径）。
- stdout 末尾有汇总行：每视频状态/条目数/是否付费/路径；有失败时退出码为 1。

## 凭证失效怎么办

同 bili-stats / bili-transcript：`--check` 见「在线校验=失败」就走服务器侧扫码补号流程，见 bili-transcript skill 的「凭证失效怎么办」一节。不要在本地登录这些账号，不要绕过风控。

## 常见坑

- **B 站 XML 弹幕有上限**：弹幕接口单次返回约上限 3000 条，现象级大视频拿不到全量历史弹幕——这是 B 站接口本身的限制，不是脚本 bug。给用户时如实说明条数口径。
- **空列表语义模糊**：零件对「视频不存在 / 无弹幕 / 拉取失败」都返回空列表，脚本会如实记 `completed` + 0 条；用户反馈「不该是 0 条」时先核对 BV 是否存在、是否付费/专属视频。
- **多 P 视频只拿第一 P**：cid 取的是视频默认分 P 的，需要逐 P 弹幕属后续能力，一期不做。
- **量大的批量逐视频串行**：几十条视频的批量要几分钟，属正常（零件内置限速），大批量建议分批。
- **b23 短链不支持**；**SSH 先探活**（`ssh $REMOTE "echo ok"`）；**别打印 cookie 明文**——同工具箱其他成员。
