# pi SRE RSI

这是一个用 Python 控制 SRE Agent 迭代的实验工程。Humanize 负责启动，pi 在实验 VM 内执行工具，Inspect Scout 扫描轨迹。每轮只有一个开发版本和一次 GEPA 提案。独立评估器收齐同一批题目的回执后才打分。

[设计方案](plan/pi-sre-harness-evolution.md) · [离线 HTML 与 Mermaid 图](plan/pi-sre-harness-evolution.html) · [执行清单](plan/pi-sre-execution-checklist.md) · [VM 操作手册](VM-SMOKE.md)

设计文件保留 RSI-1.0-rc.1 的研究范围，公开版隐去了个人和部署信息。文档中“待实现”描述的是设计时点。当前可运行的范围及配置见操作手册。原始评测、会话、模型认证、集群配置与真实题单留在专用 VM，仓库只收录工程、方案、空白验收模板及示例。

## 先跑两轮离线验证

在已配置的实验 VM 项目根目录执行。首次安装见[环境准备](VM-SMOKE.md#环境准备)。以下命令使用真实 pi 进程和内置脚本模型，不创建集群、不调用付费模型、不写 GitHub。

```sh
export PATH="$PWD/.offline/pi/bin:$PWD/.venv/bin:$PATH"
id="dry_$(date +%Y%m%d_%H%M%S)"
mkdir -m 700 "launch/$id"
cp examples/vm-dry.json "launch/$id/campaign.json"
sh launch/run.sh "$id"
python -B -m tools.verify_campaign "$id"
python -B -m sre_evo.track "$id"
```

每轮先并行跑两道 AIOpsLab 协议样例，齐套后评估一次，提一份补丁。随后重新跑父版和候选，分别用同一批两道题。两轮一共执行 12 个 pi 会话。缺任一回执就停止。离线成绩没有正式准入资格，下一轮沿用上次已验证的基线。

## 正式运行如何更新版本

1. [控制器](sre_evo/campaign.py) 绑定代码提交、设计摘要、题单、预算和当前主干。开发题、各轮独立确认题、最终保留题按故障族隔离。只把开发反馈交给提案器。
2. [调度器](sre_evo/panels.py) 只并行派题。每题单独记录工具调用、会话、原生回执和 Scout 结果。[外部评估器](sre_evo/evaluator.py) 在独立进程核对文件摘要和事件，复算指标。
3. [提案器](sre_evo/smoke_evolve.py) 一次只允许修改 [诊断技能](skills/incident/SKILL.md)。[Git 版本管理](sre_evo/revisions.py) 在临时索引还原补丁，校验整棵树，按提交读取资产。工作区保持不变。
4. 每个确认面板至少覆盖 10 个独立故障族，每族一对。[准入规则](sre_evo/gates.py) 做 20,000 次配对 Bootstrap、精确 McNemar 检验和 Pareto 比较。显著性水平按预登记确认次数 K 调整到 0.05/K。缺少必要成本、闭环证据或样本就不晋级。
5. [发布器](sre_evo/github.py) 绑定公开仓库、PR、候选提交、主干和检查结果。通过才合并。下一轮从合并后复验通过的提交加载。未通过就关单，复验失败提交恢复 PR，远端状态不明就停止。

正式流程需要独立原生题单、受保护的 GitHub 分支、VM 上的专用认证及对应预算。两道原生检测题仅能用于冒烟。离线通过、模拟 PR、统计准入和跨任务递归收益是四种不同的证据。

[适配器说明](BENCHMARKS.md)中的单独命令用于调试和复现旧实验。正式发布只走 `launch/run.sh`。
