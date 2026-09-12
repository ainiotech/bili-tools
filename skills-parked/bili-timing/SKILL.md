---
name: bili-timing
description: 用 B 站视频清单里的发布时间，统计这批账号实际的最佳发布时段（星期×小时 Top3 及与均值的相对差异），回答「什么时候发视频合适」。当用户说「什么时段发最好」「对标账号都几点发」「发布时机分析」「帮我看看这批视频的发布时间规律」，或拿着 bili-search 清单/对标候选要继续看节奏时使用。
---

# B站发布时段分析（bili-timing）

## 这个 skill 干什么

输入一份带发布时间的视频清单，按「星期 × 小时」统计分布，产出最佳发布时段 Top3（含样本数、权重、与平均值的相对差异 `vs_avg_pct`），另附星期分布和热门小时排行。

**纯本地计算，免费**：不发起任何网络请求，不需要登录凭证。

## 吃什么输入

`bili-search` 的产物 JSON（含 `videos` 键）可以直接喂给它，也接受 VideoMeta 对象数组或任何含 `published_at` 字段的 dict 列表。典型接力：一份清单同时跑 `bili-filter`（选谁对标）和本工具（几点发），两条线互不依赖。

**样本量要求**：少于 10 条会明确报「样本不足」（`insufficient: true`），不给建议——这时候回去用 `bili-search` 加大 `--max-results` 多采一批再来。

## 怎么调

清单在服务器上（bili-search 产物本来就在）：

```bash
ssh -o BatchMode=yes your-bili-server "bash -s" <<'EOF'
cd /opt/bili-tools
export PYTHONPATH=src PYTHONIOENCODING=utf-8
.venv/bin/python -m bili_tools.timing_analyze \
  --input .tmp/toolbox-probe/<RUN_ID>/search.json
EOF
```

结果 JSON 打印到终端，需要存档时重定向进 `.tmp/toolbox-probe/` 下文件再 scp 拉回。

## 产物

输出 JSON 关键字段：

| 字段 | 含义 |
| --- | --- |
| `insufficient` / `sample_count` / `min_samples` | 样本是否够用（门槛 10 条） |
| `top_slots` | 最佳时段 Top3：`weekday` + `hour` + `count` + `weight` + `vs_avg_pct` |
| `vs_avg_pct` | 该时段与均值的相对差异，**小数比率**：`0.329` 即高出均值约 33%，`-0.2` 即低于均值约 20%；小池子里该值可能很大（比率放大），解读时以占比为准 |
| `weekday_distribution` / `top_hours` | 星期分布与热门小时 |

结论表述建议：给出 Top 时段和「高出均值多少」，同时提醒这是**对标账号的发布习惯**，不等于流量最优时段，样本小更要留余地。

`--demo` 参数跑内置示例数据，仅供了解输出形态，禁止把演示结果当用户任务结论。

## 成本

**免费**：纯本地统计计算，无任何外部调用。

## 常见坑

- **样本 <10 条不给建议是设计行为**：如实转达「样本不足」，别硬解读两三条数据的 Top1。
- **清单缺 `published_at` 就没法算**：手工拼的清单常缺这个字段，优先用 `bili-search` 产物。
- **单条视频的时间点噪声大**：Top1 时段只有 1 条样本时（`count: 1`），要在结论里明说置信度低。
- **SSH 不通**：`ssh -o BatchMode=yes your-bili-server "echo ok"` 探活；不通如实报告。
