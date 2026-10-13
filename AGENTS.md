# bili-tools Agent 指南

## 项目定位

bili-tools 是一个**独立的 B 站 skill 合集**（公开仓库 `github.com/ainiotech/bili-tools`）：一组围绕「搜索 → 下载 → 转写获取逐字稿」核心三步流的 agent 技能（每个成员一篇自包含 SKILL.md），目标是拿给其他用户或其他电脑的 Agent 就能直接用。

**独立性红线（最高优先级）**：本项目不依赖任何外部私有仓库的代码。需要的底层能力（B 站接口访问、凭证池、转写链）在本项目内自包含实现。

## 目录结构

```
bili-tools/
├── skills/            # skill 真源（当前成员：bili-tools 主入口 / bili-search / bili-download / bili-transcript）
├── skills-parked/     # 已开发但未启用的成员草稿，上架须项目主人明确许可
├── src/bili_tools/    # 引擎包（纯本地自包含）：bili_api / config / credit_farm / parser / search / download / transcript
├── tests/             # 测试 259 项（全 mock，零网络零付费）
├── docs/              # SETUP.md（逐项配置引导）
├── pyproject.toml     # 包与依赖定义（pip install -e . 即装齐）
├── .env.example       # 环境变量模板（复制为仓根 .env 再按需填）
└── HANDOVER.md        # 批次交接（本文件不发布，见 .gitignore）
```

## 当前状态（接手必读）

- 引擎已重建完成：仓内 Python 包 `src/bili_tools`，**纯本地自包含**——新用户扫码把自己的 B 站号入本地凭证池（仓库根目录 `.data/bili_cookies.json`），不绑任何服务器。
- skill 成员 = `bili-tools` 主入口 + `bili-search` + `bili-download` + `bili-transcript` 四篇，说明书命令已落到真实 CLI（`python -m bili_tools.*`）；配置与新手引导见主入口 skill、`README.md` 与 `docs/SETUP.md`。
- 测试 259 项（`tests/`，全 mock、零网络零付费）。
- 参考实现材料保留在项目维护者的本地（`archive/`，不进公开仓）：一套完整可用的转写链装配/凭证轮询/自检/成本闸门逻辑，可移植不可引用。

## 产品规矩（项目主人明令，延续执行）

- 核心只围绕三步流：搜索、下载、转写；其他能力未经许可不做、不上架。
- **降级必报**：大模型没参与的环节（校对跳过=纠错稿原稿、智能选词跳过、付费兜底没走）必须如实告知用户及质量影响，禁止悄悄交付低质量结果。
- **付费先确认**：有官方字幕（CC）的转写免费；无字幕走大模型识别约几分钱/条；任何烧钱档（GPU 租用）默认禁。
- **凭证与门禁**：能驱动他人服务器凭证池的能力默认关闭；凭证文件永不入仓、永不进对话。
- 输出说人话；commit 信息用中文；文件读写 UTF-8。

## 公开仓安全纪律（防泄密硬规则）

- 提交前必查：任何文件不得包含真实服务器 IP/域名/主机别名、真实账号 ID 或昵称、内部绝对路径、任何密钥或 Cookie 材料；
- `.gitignore` 已挡住 `.env`、凭证文件、数据目录、HANDOVER.md、archive/ 等——新增敏感文件类型时先补 ignore 再提交；
- 命令模板一律用占位符，不写真实基础设施信息。
