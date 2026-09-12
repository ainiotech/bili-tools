---
name: bili-farm
description: 查询服务器上 B 站账号登录凭证与代理 IP 池的状态（管理类成员）：每个账号是否在线、最近核验时间、是否进入冷却/禁用，代理池使用说明。当用户问「B 站账号还能不能用」「搜索是不是被风控了」「看下登录状态」「凭证/账号维护」，或任何 B站工具箱成员因登录态失效而报错时使用；也用于引导用户手机扫码补号。
---

# B站登录凭证与代理池管理（bili-farm）

## 这个 skill 是什么

**管理类成员**：不产出业务结果，负责「账号还能不能用」。用户的 你的 B 站账号只登录在服务器（你的服务器）上，有一套保活机制定时核验续期；本 skill 提供状态查询（只读）和补号引导。所有状态输出都不包含任何凭证内容——这是设计使然，不是缺数据。

其他成员（如 `bili-search`、`bili-up`）出现「返回全空、风控报错、登录失效」类症状时，第一步都是来这里查状态。

## 状态查询（免费、只读）

账号保活状态一览（每个账号在线与否、最近核验/续期时间、连续失败次数）：

```bash
ssh -o BatchMode=yes your-bili-server 'cd /opt/bili-tools && PYTHONPATH=src PYTHONIOENCODING=utf-8 \
  .venv/bin/python -m bili_tools.credit_farm \
  --file .data/bili_cookies.json --state-file .data/farm_state.json \
  --keeper-state-file .data/keeper_state.json --keeper-status'
```

凭证池轮转状态一览（在线/冷却/禁用、冷却截止时间）：

```bash
ssh -o BatchMode=yes your-bili-server 'cd /opt/bili-tools && PYTHONPATH=src PYTHONIOENCODING=utf-8 \
  .venv/bin/python -m bili_tools.credit_farm \
  --file .data/bili_cookies.json --state-file .data/farm_state.json --show'
```

读法（两个视图的状态词表不同）：`--show`（凭证池视图）的 `status` 取值为 `ready`（可用）/ `cooldown`（冷却中，冷却截止后自动恢复）/ `invalid`（连续失败被禁用，需人工恢复或补号）；`--keeper-status`（保活视图）取值为 `ready`（在线）/ `needs_login`（需扫码补号）/ `needs_manual_login`（扫码也连续失败达阈值，转人工处理）。巡检会发起一次在线核验，走 B 站公开接口，免费。

## 代理池检查（只读项）

```bash
ssh -o BatchMode=yes your-bili-server 'cd /opt/bili-tools && PYTHONPATH=src PYTHONIOENCODING=utf-8 \
  .venv/bin/python -m bili_tools.proxy_pool'
```

不带参数只打印代理池接口说明，**不发起任何网络请求、零费用**。⚠️ 加 `--once` 会真实调用代理商取号，**按次计费**且打印完整代理地址——默认禁用，仅在用户明确要求并同意费用后才可执行。

## 账号失效时扫码补号（用户本人手机扫码）

状态查询发现某账号不是 `ready`（通常是掉线过期），补号必须用户本人扫码，流程与 `bili-transcript` 同款、全在服务器侧：

1. 发起补号（号名用状态输出里的 `name`，如 `cookie2`）；该进程会等待扫码，二维码约 3 分钟时效、自动重发 3 张码：

   ```bash
   ssh -o BatchMode=yes your-bili-server 'cd /opt/bili-tools && PYTHONPATH=src PYTHONIOENCODING=utf-8 \
     .venv/bin/python -m bili_tools.credit_farm \
     --file .data/bili_cookies.json --state-file .data/farm_state.json \
     --keeper-state-file .data/keeper_state.json \
     --manual-flag-file .data/manual_action_needed.json \
     --qr-output-dir .data --login-one <号名>'
   ```

   （此命令会挂起等扫码，建议放后台执行。）
2. 立即把二维码拉回本地给用户扫：

   ```bash
   scp "your-bili-server:/opt/bili-tools/.data/qrcode_<号名>.png" ./
   ```

3. 用户扫完，再跑一次上面的 `--keeper-status` 确认该账号回到 `ready`。

也可以先跑 `--check`（把 `--keeper-status` 换成 `--check`）让保活机制自己巡检一轮：能自动续期的自动续，需要补号的会生成二维码，处理方式同上。

## 成本

状态查询、保活巡检、扫码补号**全部免费**。本 skill 唯一的付费项是代理池真实取号（`--once`），默认禁用，需用户明确同意。

## 常见坑

- **别把「查不到凭证内容」当故障**：状态输出永远不含 cookie 内容，能看到的只有账号名/状态/时间。
- **`--check`/`--login-one` 会联网做在线核验**：等扫码的进程未扫完不会自己退出，超时后重新发起即可。
- **禁止本地顶号**：不要在本地浏览器或脚本登录这几个账号，会把服务器登录态顶掉；也不要试图伪造 cookie 或绕过风控。
- **SSH 不通**：`ssh -o BatchMode=yes your-bili-server "echo ok"` 探活；不通如实告诉用户服务器连不上，不要改道。
