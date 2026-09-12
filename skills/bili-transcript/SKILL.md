---
name: bili-transcript
description: 把 B 站视频单个/批量/按关键词转成逐字稿（原文 + 纠错稿 + 句级时间轴）。当用户说「B站逐字稿」「把这个 B 站视频转成文字」「B站转写」「字幕提取」「批量逐字稿」「关键词转写」「bilibili 视频文字稿」，或甩来 BV 号 / bilibili.com 视频链接要文字稿时使用。也用于先按关键词在 B 站搜一批视频再统一转写。
---

# B站逐字稿（bili-transcript）

## 这个 skill 干什么

把 B 站视频转成逐字稿，三种取稿方式：**单视频**（BV 号或完整 URL）、**批量**（清单文件每行一个）、**关键词**（先搜一批再全部转写）。每个视频产出三个文件：原始稿、纠错稿、句级时间轴 JSON。

**执行位置：全部在服务器（你的服务器）上跑。** 用户的 你的 B 站账号只登录在服务器凭证农场里（有保活机制一直养着），禁止在本地登录这些账号（会互相顶号）。本 skill 的所有命令都是「SSH 到服务器执行 → 把产物拉回本地」。真正的实现是仓内脚本 `scripts/bili_transcript.py`（bili-tools 仓，CC→Gemini→硅基 兜底链），本 skill 只是薄封装。

## 怎么调

约定（Git Bash 下）：

```bash
REMOTE="your-bili-server"                                                # SSH 别名，已配好
RDIR="/opt/bili-tools"                                     # 服务器上的代码目录
RUN=".venv/bin/python"                                         # 服务器上的 Python
RUN_ID=$(date +%Y%m%d-%H%M%S)                                  # 本次运行的产物目录名
RARGS="cd $RDIR && PYTHONPATH=src PYTHONIOENCODING=utf-8 $RUN scripts/bili_transcript.py"
```

**第一步永远是自检**（免费，确认凭证池活着、各级可用）：

```bash
ssh $REMOTE "$RARGS --check"
```

**单视频**：

```bash
ssh $REMOTE "$RARGS --out .tmp/skill-out/$RUN_ID BV1xx411c7mD"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

**关键词**（先搜后转，搜索免费；注意关键词用英文双引号包在 ssh 命令串里）：

```bash
ssh $REMOTE "$RARGS --out .tmp/skill-out/$RUN_ID --keyword \"北欧风 装修\" --max-results 5"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

**批量**：先把本地清单文件传上去，再跑，再拉回：

```bash
scp list.txt "$REMOTE:$RDIR/.tmp/skill-list-$RUN_ID.txt"
ssh $REMOTE "$RARGS --out .tmp/skill-out/$RUN_ID --batch .tmp/skill-list-$RUN_ID.txt"
scp -r "$REMOTE:$RDIR/.tmp/skill-out/$RUN_ID" ./
```

产物拉回后清理服务器临时目录：`ssh $REMOTE "rm -rf $RDIR/.tmp/skill-out/$RUN_ID $RDIR/.tmp/skill-list-$RUN_ID.txt"`。

常用附加参数（加在脚本参数里）：

| 参数 | 作用 |
| --- | --- |
| `--channel auto\|cc\|siliconflow\|autodl` | 转写通道，默认 `auto`（CC→Gemini→硅基） |
| `--free-only` | 零费用硬闸门：只走 CC 字幕，不装配任何付费出口 |
| `--concurrency N` | 批量并发，默认 12 |
| `-v` | DEBUG 日志 |

## 成本：哪些要钱，哪些不要

| 通道 | 触发条件 | 费用 |
| --- | --- | --- |
| CC 字幕 | 视频有字幕轨时优先 | **免费** |
| Gemini 转写 | 无 CC 时的第二级 | **付费**，约几分钱/视频 |
| 硅基 ASR | Gemini 不可用时的兜底 | **免费**（额度内） |
| AutoDL GPU | 仅服务器 env 设 `VL_TRANSCRIBE_AUTODL=on` 才装配 | **付费**，默认关闭 |
| LLM 纠错 | 服务器有 `NEWAPI_KEY` 时对稿子纠错 | **付费**（小额） |

- 默认链 `auto` 在没有 CC 时会自动走到 Gemini，**这就是要花钱的那一步**；每个视频 stdout 会明写 `付费=是（…）`。
- 用户没明确同意花钱时，一律加 `--free-only`（拿不到字幕轨就如实失败，不会偷偷升到付费级）。
- AutoDL 是 GPU 烧钱档，除非用户明确要求并同意费用，否则不要开启。

## 产物

服务器上落在 `.tmp/skill-out/<RUN_ID>/`，每个视频三个文件（`{BV}_raw.txt` / `{BV}_corrected.txt` / `{BV}.segments.json`），用 scp 拉回本地后交给用户。stdout 末尾有汇总：每视频状态/通道/是否付费/路径；有失败时退出码为 1。

## 凭证失效怎么办（服务器侧，用户扫码）

`--check` 看到「在线校验=失败」说明号过期了。补号必须用户本人手机扫码：

1. `ssh $REMOTE "cd $RDIR && PYTHONPATH=src .venv/bin/python -m bili_tools.credit_farm --file .data/bili_cookies.json --state-file .data/farm_state.json --keeper-state-file .data/keeper_state.json --manual-flag-file .data/manual_action_needed.json --qr-output-dir .data --login-one <号名>"`（号名用 `--check` 输出里的，如 `cookie2`；该进程会等扫码，约 3 分钟时效、自动重发 3 张码）；
2. 立即把二维码拉回本地给用户扫：`scp "$REMOTE:$RDIR/.data/qrcode_<号名>.png" ./`；
3. 用户扫完，再跑一次 `--check` 确认「在线校验=通过」。

不要试图绕过风控或伪造 cookie。**不要在本地对这些账号跑扫码登录**（与服务器的登录态冲突）。

## 常见坑

- **b23 短链不支持**：脚本会拒绝 `https://b23.tv/xxx`，让用户点开短链复制完整 URL 或 BV 号。
- **SSH 不通**：`ssh $REMOTE "echo ok"` 先探活；不通就如实告诉用户服务器连不上，不要改道在本地跑账号。
- **关键词含空格**：在 ssh 双层引号里用 `\"词\"` 包裹。
- **降级必报**：出现以下任一情况，交付时必须向用户明说「这一步没有大模型参与」及质量影响，不许当正常结果悄悄交付——①默认 `auto` 通道下纠错稿与原稿内容相同（纠错环节没跑）；②无字幕视频本该走付费兜底、实际没有走（key 缺失或失败）。用户主动加 `--free-only` 时纠错稿等于原稿属预期，一句话带过即可。
- **别把 cookie 打印出来**：脚本和凭证池自己管理凭证，agent 不需要（也不应该）读 cookie 内容。
