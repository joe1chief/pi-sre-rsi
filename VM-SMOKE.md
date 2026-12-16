# 在专用 VM 运行一场 RSI 实验

从 VM 项目根目录执行。模型调用、工具、题目、判分、提案、Git 候选、PR 发布器和原始证据全部在 VM 内。启动时清空继承的环境变量，使用临时 HOME。无需桌面端 pi、Python 中继或 SSH 套接字。`plan/` 为公开版设计，历史原件单独封存。仓库中的配置不含运行授权。

## 环境准备

已部署的机器直接复用 `.venv`、`.offline/pi` 和项目同级的 `hmz-env`。首次部署使用 Linux x86_64、Python 3.12、uv、Git 和已锁定的 Python 依赖。Humanize 使用独立的 Python 3.13 环境。仅首次安装需要执行下列步骤。

```sh
uv sync --frozen
uv venv --python 3.13 ../hmz-env
uv pip install --python ../hmz-env/bin/python hmz==0.4.0
sh tools/install_pi.sh
```

`tools/install_pi.sh` 在 `.offline/pi/cache` 查找 Node 26.7.0 的 Linux x64 发行包和已准备的 pi 1.5.0 离线包。文件名、SHA-256 与解压布局见[安装脚本](tools/install_pi.sh)。仓库不分发二进制包。运行前为这台实验机登记一次实际目录和主机名，文件仅在 VM 留存。

```sh
umask 077
export PATH="$PWD/.offline/pi/bin:$PWD/.venv/bin:$PATH"
python -B - <<'PY'
import json, socket
from pathlib import Path
p = Path(".offline/site.json")
with p.open("x") as fp:
    json.dump({"root":str(Path.cwd()),"hostname":socket.gethostname()},fp)
PY
sh launch/run.sh --check
sh launch/run.sh --probe-pass
```

已有登记时不要覆盖。预检应显示 `flow_valid`，成功探针返回 0，`--probe-fail` 故意返回 17。真实启动还会核对 Git 跟踪状态，拒绝未提交变更和未登记源码。

## 运行和复核

用 [README 的离线命令](README.md#先跑两轮离线验证) 验证两轮。一个实验 ID 只能启动一次。Humanize 0.4.0 为单次 Flow 设置 30 分钟预算，工作进程最多 1,740 秒。控制器加独占锁，任何超时或缺失证据都不会触发自动重试。正式大面板需先核实耗时能否落在预算内。

| 模式 | 同一轮执行顺序 | 允许发布 |
| --- | --- | --- |
| `dry-run` | 真实 pi 和脚本模型跑开发题。生成补丁后，父版与候选各重跑开发题 | 否 |
| `smoke` | 使用 VM 的真实模型跑原生开发题，再做同题配对回测 | 否 |
| `formal` | 原生开发题，单份提案，独立确认集配对回测，自动 PR，合并后开发集复验 | 仅经授权并通过保护检查 |

[原生示例](examples/vm-native.json) 选择酒店正常检测和社交网络端口异常检测，需要两个已就绪、各自独立的 KIND 环境。每题最多 12 步，最后一步留给提交。两题一轮包含 6 次答题和 1 次提案，超出仅跑开发批次的预算。每侧两题必须出现 pi 会话重叠。旧的双题成绩无法代替候选回测。

### 正式题单

在原生配置中将 `mode` 设为 `formal`，增加 `confirmations` 数组与 `final` 对象。每个元素的格式同 `development`。数组长度与 `rounds` 相同，1 至 10 轮，`workers` 为 1 或 2。每轮只跑一个候选，父版与候选先后重置环境。每个确认面板须有至少 10 个不同故障族，每族一题。开发、各次确认及最终保留题之间均不得复用故障族。最终题只锁定，不进入提案或此次晋级。`panel-usage.json` 登记正式场次预留的题族，失败后保留占用。

AIOpsLab 未指定 `source` 时使用双槽原生适配器，只有两道题。显式指定 `source` 时使用完整适配器，校验外部仓库锁和环境，要求空闲的专用 Docker 主机。两个环境不能在同一 Docker 主机混用。SREGym-Lite 需要匹配的源、镜像及独立判分配置。默认的干净启动环境不注入该判分密钥。未核验隔离的原生适配器单题独占运行。详见[适配器指南](BENCHMARKS.md)。

### 真实模型和发布前置条件

1. VM 运行账号的 `~/.pi/agent` 为仅所有者可访问的可信目录，由 VM 独立配置 `yicloud/DeepSeek-V4.1-Flash`。模型和提案器均使用该配置。不得上传个人机器的密钥。
2. 在获准的实验目录下执行 `python -B -m tools.check_vm "$id"`。该命令创建 `launch/$id`，运行 Ruff、测试、原生接口检查和 Humanize 自检，写入与源码绑定的 `tests.json`。将经过核对的配置保存为该目录下的 `campaign.json`。
3. 在该目录的 `approval.json` 记录真实授权。`approved` 必须为 true，`approval_ref` 指向授权记录。`campaign_id`、`manifest_sha256`、`config_sha256`、`base_sha`、`model`、`episode_limit`、`proposal_limit` 与启动参数一致。`publish` 仅在获准执行正式发布时为 true。方案用文件 SHA-256，配置用 `assets.digest(config)`，预算用 `campaign.freeze(config)` 的同名字段。授权文件只记录已有许可，不能代替账号和主机权限。
4. 正式发布时，VM 必须能访问 GitHub HTTPS 和 API。运行账号的 `~/.config/pi-sre-rsi/github.token` 须为该账号所有的普通文件，权限 0600，授权范围限定为本实验仓库。发布器需要读取仓库和保护规则、推送候选分支、维护 PR 与评论、写提交状态以及合并。凭据不能进入命令行、实验配置或轨迹。
5. 执行 `sh launch/run.sh "$id"`。`main` 必须受保护并严格要求 `rsi/paired-gate`。只有经过验证的实验分支进入自动发布。PR 只含技能差异和汇总指标、版本与摘要。拒绝或证据不足时自动关闭。主干前移、身份异常或写入超时均停止。发现 `evo_runs/publication.pending` 时按分支名和 SHA 对账，禁止重发不确定的写操作。

### 核验文件

`launch/receipts/<id>/status.json` 记录 Humanize 终态。`evo_runs/<id>/` 存放以下文件，路径均以该目录为起点。

| 证据 | 可核对的事实 |
| --- | --- |
| `campaign.json`、`panels.lock.json`、`lineage.jsonl` | 版本、题单、预算、实际加载和父子提交 |
| `round_001/development/` | 逐题原始会话、HTML、工具回执、Scout、封存清单、独立评估与唯一一次提案 |
| `development/revisions/<摘要>/` | `mutation.patch`、`audit.json`、`git.json`，均在对应轮次内 |
| `round_001/comparison/` | 两组独立回执、配对差值、成本、Bootstrap、精确检验和 Pareto 决策 |
| `round_001/outcome.json`、`result.json` | 本轮使用的候选和下一轮基线，整场的回测与合并次数 |
| `pr.json`、`pr-result.json`、`post_merge/`、`rollback-*.json` | 只在对应操作发生时产生，保留 PR、合并及恢复结果 |

`python -B -m tools.verify_campaign "$id"` 只读检查完整轮次，复原补丁、核对文件和事件顺序，复算准入。无变化或重复候选会提前正常停机，核验器会将其视为未完成全部回测。原始双题历史只用 `tools.verify_smoke` 配合独立归档复核。正式流程未实现 R01、R02 的复盘方法迁移实验，不能据此声称已观察到递归收益。
