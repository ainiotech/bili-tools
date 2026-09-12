---
name: bili-search
description: 按关键词在 B 站（bilibili）站内搜索视频，产出一份视频清单 JSON（标题、BV 号、UP 主及粉丝数、播放量、点赞、发布时间），自带拉黑词预检、短视频与陈旧低播放过滤。当用户说「B站搜视频」「在 B 站找 XX 内容」「按关键词收集 B 站视频」「搜一批 XX 对标视频」，或后续要选标/看时段需要先拿一份清单时使用。
---

# B站关键词搜索（bili-search）

## 这个 skill 干什么

输入一个关键词，输出一个视频清单 JSON。搜索链路内置：拉黑词预检 → 样本搜索 → （可选）大模型判断要不要换更准的词 → 正式搜索 → 过滤排序 → 批量补齐 UP 主粉丝数。

大模型定词是可选环节：服务器配了模型 key 才启用；未配置或调用失败时**沿用用户原词继续搜索（fail-open）**，不会阻断任务，产物里 `probe_skipped`/`probe_error` 字段如实记录。**降级必报**：只要产物显示定词环节没跑（`probe_skipped` 为真或有 `probe_error`），交付时必须向用户明说「智能定词这一步没有大模型参与，用的是你的原词」，不许当成正常结果悄悄交付。

**执行位置：全部在服务器（你的服务器）上跑。** 账号凭证由服务器统一管理，命令里不出现任何 cookie 明文。

## 怎么调

账号要「领一个再用药」：搜索需要 B 站登录凭证，本工具在服务器侧从账号凭证池轮转取一个可用账号（轮转与冷却记录照常保存），只在远程 shell 内临时持有，不回传本地。整段用 heredoc 一次执行：

```bash
ssh -o BatchMode=yes your-bili-server "bash -s" <<'EOF'
cd /opt/bili-tools
export PYTHONPATH=src PYTHONIOENCODING=utf-8
RUN_ID=$(date +%Y%m%d-%H%M%S)
OUT=".tmp/toolbox-probe/$RUN_ID"
mkdir -p "$OUT"
# 服务器侧领取一个可用账号（只进远程变量，不打印内容）
CK=$(.venv/bin/python -c "from bili_tools.credit_farm.farm import CredentialFarm as F; f=F.from_file('.data/bili_cookies.json', state_file='.data/farm_state.json'); e=f.get_next(); print(e.value if e else '')")
if [ -z "$CK" ]; then echo "凭证池无可用账号，需扫码补号（流程见 bili-transcript 的「凭证失效怎么办」一节）"; exit 1; fi
BILI_COOKIE="$CK" .venv/bin/python -m bili_tools.keyword_search "职场干货" --max-results 20 --auto -o "$OUT/search.json"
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
| `关键词`（位置参数） | 必填，搜索关键词 |
| `--max-results N` | 最大结果数，默认 20 |
| `--auto` | 出现候选词时自动采用首选并经模型判定后换词正式搜索；**不加也照常完成搜索**（用原关键词），候选词只记录在产物 `stats.candidates` 里供人工参考 |
| `--min-duration S` | 最低视频时长（秒），低于被过滤，默认 30 |
| `--stale-days N` / `--stale-min-views N` | 陈旧判定：发布超过 N 天（默认 90）且播放低于 N（默认 100）的视频被过滤 |
| `--no-enrich-fans` | 关闭 UP 主粉丝数补齐（默认开启，走 B 站公开接口，免费） |
| `-o/--output` | 产物 JSON 路径（不指定则打印到终端） |

## 产物

JSON 结构为 `{"stats": {...}, "videos": [...]}`。每条视频含 `video_id`（BV 号）、`title`、`author_name`、`author_id`、`views`、`likes`、`comments`、`fans_count`、`duration`、`published_at` 等字段。stderr 末尾有统计摘要（原始/过滤后/最终条数、粉丝补齐数）。

这份产物可以直接喂给 `bili-filter`（筛对标候选）和 `bili-timing`（发布时段分析），格式天然兼容，不需要任何转换。

## 成本

搜索与粉丝补齐全走 B 站公开接口，**免费**。定词环节未配置模型 key 时跳过；配置了也只有一笔小额判定调用（几分钱级）。不涉及任何 GPU / 付费转写通道。

## 凭证失效怎么办

返回条数全空、日志出现风控或登录相关报错时：

1. 先跑 `bili-transcript` 的 `--check` 自检（免费），确认凭证池里哪个账号不在线；
2. 账号过期必须由用户本人手机扫码补号，完整流程写在 `bili-transcript` 的「凭证失效怎么办」一节；
3. 不要试图在本地登录这些账号，也不要伪造或读取 cookie。

## 常见坑

- **结果比 `--max-results` 少是正常现象**：短视频和陈旧低播放视频会被过滤，按实际条数如实汇报，别当成搜索失败。
- **`--auto` 不改变「搜不搜」**：不加 `--auto` 也会用原关键词照常完成搜索并出产物，不存在「停在候选词等人选」；想参考换词建议时看产物 `stats.candidates`（仅模型定词启用且产出候选时有），觉得合适可加 `--auto` 重跑或换词再搜。
- **关键词含空格**：照抄上面的 heredoc 形式，远程命令里正常用双引号包裹即可，不要改回 `ssh "…"` 双层引号写法。
- **SSH 不通**：`ssh -o BatchMode=yes your-bili-server "echo ok"` 探活；不通如实报告，禁止改道本地跑。
- **测试请用小量**：验证链路用 `--max-results 3` 这档即可，不要随手大池子反复打接口。
