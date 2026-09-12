---
name: bili-filter
description: 从 B 站视频清单里筛出值得对标的候选账号，分「同阶段可执行 / 升级路径 / 风格标杆」三档，含反营销过滤和可复制性评分。当用户说「从这些视频里选对标」「哪个值得学」「筛候选账号」「帮我挑对标」，或已经有一份 bili-search 视频清单想继续挑学习对象时使用。
---

# B站对标候选筛选（bili-filter）

## 这个 skill 干什么

输入一份视频清单，输出一份「三档对标候选」：现阶段粉丝量级能直接学的（同阶段可执行）、跳一跳够得着的（升级路径）、天花板参照（风格标杆），每条带可复制性评分；被反营销规则（营销号特征等）剔除的视频会列明原因。

**纯本地计算，免费**：默认不发起任何网络请求，不需要登录凭证。

## 与 bili-search 的组合链

典型链路：**bili-search 搜出清单 → bili-filter 筛对标**。`bili-search` 的产物 JSON（含 `videos` 键）能被本工具直接读取，不需要任何格式转换；一份清单也可以先 filter 再 timing（看这些号几点发）。用户只有关键词时，先走一遍 bili-search 再回到这里。

## 怎么调

清单在服务器上（bili-search 的产物本来就在），同样 SSH 执行：

```bash
ssh -o BatchMode=yes your-bili-server "bash -s" <<'EOF'
cd /opt/bili-tools
export PYTHONPATH=src PYTHONIOENCODING=utf-8
.venv/bin/python -m bili_tools.candidate_filter \
  --input .tmp/toolbox-probe/<RUN_ID>/search.json --my-fans 5000
EOF
```

要 JSON 产物存档时加 `--json`（打印到终端，重定向进 `.tmp/toolbox-probe/` 下文件再 scp 拉回）。

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--input` | 视频清单 JSON 路径（`bili-search` 产物，或 VideoMeta 对象数组） |
| `--my-fans` | 用户当前粉丝量级（如 5000），决定三档怎么分 |
| `--preferred-forms` | 形式偏好粗筛，逗号分隔（如 `talking_head,mashup`）；不传不筛 |
| `--max-age-days` | 池级保质期：发布超过该天数且播放未达 50 万的不进候选（教程类约 90，知识类可到 730；不传不过滤） |
| `--max-age-days-map` | 逐视频保质期，格式 `BV号=天数,BV号=天数`；与池级同传时逐视频优先 |

不带 `--input` 会跑内置示例数据演示，正式任务禁止依赖演示输出当结果。

## 产物

人类可读输出依次为：过滤统计（反营销/形式偏好/保质期各剔了几条）→ 三档候选列表（每条带评分、标题、UP 主、粉丝数）→ 被剔除清单及原因。`--json` 输出同构的结构化数据。

## 成本

**免费**：纯本地计算。唯一可能的网络行为是环境变量里恰好配了 B 站凭证时顺带补齐真实粉丝数——也走公开接口，依然免费。

## 常见坑

- **池子太小三档就稀疏**：只有几条视频时可能三档全空或只有一两条，这是规则的真实结论；建议输入池至少十几条（不够就回去 `bili-search` 加大 `--max-results`）。
- **「配额硬终检…移除 N 条超额」提示行是正常行为**：每档有名额上限，超额的按评分淘汰，不是报错。
- **手工拼的清单缺字段**：缺 `published_at` 保质期过滤失效、缺 `fans_count` 分档会退化——优先用 `bili-search` 的产物。
- **`--my-fans` 别瞎填**：量级直接决定「同阶段」的定义，拿不准就先问用户当前账号粉丝数。
- **SSH 不通**：`ssh -o BatchMode=yes your-bili-server "echo ok"` 探活；不通如实报告。
