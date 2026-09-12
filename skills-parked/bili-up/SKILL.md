---
name: bili-up
description: 查 B 站 UP 主的账号数据：粉丝数、是否百大、量级分层，以及 TA 的投稿视频列表（每条含播放量、发布时间）。当用户说「查这个 UP 主」「这个 B 站号什么数据」「mid/UID XXX 是什么号」「看看这个 UP 发过哪些视频」，或给出 UP 主昵称/mid 要采集账号数据时使用。
---

# B站 UP 主数据采集（bili-up）

## 这个 skill 干什么

输入一个 UP 主的 mid（UID 数字）或昵称，产出这个账号的基本盘（名称、粉丝数、是否百大、量级分层）加投稿视频列表。昵称查询会先给出候选账号让人确认，mid 查询直接采集。

**执行位置：全部在服务器（你的服务器）上跑。** 本工具原生支持直接指向服务器上的账号凭证文件，无需手工传凭证，命令里不出现任何 cookie 明文。

## 怎么调

```bash
ssh -o BatchMode=yes your-bili-server "bash -s" <<'EOF'
cd /opt/bili-tools
export PYTHONPATH=src PYTHONIOENCODING=utf-8
RUN_ID=$(date +%Y%m%d-%H%M%S)
OUT=".tmp/toolbox-probe/$RUN_ID"
mkdir -p "$OUT"
.venv/bin/python -m bili_tools.up_collect 317135 --max 30 \
  --cookie-file .data/bili_cookies.json -o "$OUT/up.json"
echo "RUN_ID=$RUN_ID"
EOF
```

拉回产物并清理：

```bash
scp -r "your-bili-server:/opt/bili-tools/.tmp/toolbox-probe/<RUN_ID>" ./
ssh -o BatchMode=yes your-bili-server "rm -rf /opt/bili-tools/.tmp/toolbox-probe/<RUN_ID>"
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `查询词`（位置参数） | 必填，UP 主 mid（纯数字）或昵称 |
| `--max N` | 最多采集投稿条数，默认 30 |
| `--auto` | 昵称查询时自动取首选候选；不加则先列候选让人工确认 |
| `--cookie-file` | 账号凭证 JSON 文件路径，固定用服务器上的 `.data/bili_cookies.json`（工具自己取用，不打印内容） |
| `-o/--output` | 产物 JSON 路径（不指定则打印到终端） |

## 产物

JSON 结构：`status`（ok / candidates / no_match / error）、`query_type`（mid / nickname）、`author`（UP 主详细信息）、`fans_count`、`is_baida`（是否百大）、`tier`（量级分层）、`count` 与 `videos`（投稿列表，每条含标题、BV 号、播放量、发布时间、点赞等）。

昵称查询且未加 `--auto` 时，`status` 为 `candidates`，产物是候选账号列表——把候选拿给用户确认是哪个，再用确认的 mid 重跑。

## 成本

**免费**：全部走 B 站公开接口，无模型调用、无 GPU。

## 凭证失效怎么办

`status` 为 `error` 且日志显示风控/登录问题时，按 `bili-farm` 查账号状态并引导补号。不要在本地登录账号或读取 cookie。

## 常见坑

- **昵称重名很常见**：不加 `--auto` 拿候选是对的默认；确需自动时，用 `--auto` 后必须核对产物 `author.name` 与用户预期一致再用结论。
- **小账号 `tier` 可能为空**：粉丝量级太低时分层为空值，属正常输出，如实汇报。
- **投稿列表为空**：账号可能清空过投稿、仅自己可见或从未投稿；看 `count` 字段判断，别当成功能故障。
- **mid 与 UID 是一回事**：用户空间链接 `space.bilibili.com/数字` 里的数字就是 mid。
- **SSH 不通**：`ssh -o BatchMode=yes your-bili-server "echo ok"` 探活；不通如实报告。
