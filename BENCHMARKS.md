# 用 pi 跑 SRE 评测

以下命令仅用于在 VM 上独立验证适配器，不发布 PR。正式实验入口见 [运行手册](VM-SMOKE.md)。在项目根目录运行。Python 3.12、pi 1.5.0 和锁定依赖的安装方法见 [README](README.md)。下面的试验默认使用 pi 内的脚本模型，不请求模型服务。实验名须为未使用过的新名字。

## 先跑一次跨题集比较

这两条命令只用工程内的四个协议样例。第一条让 GEPA 在检测、定位、缓解三个阶段各跑一道题。第二条把同一对快照带到一个独立的 Lite 样例上，依次验证诊断和修复。

```sh
uv run --frozen python -m sre_evo evolve first_pair --benchmark aiopslab \
  --mode contract --rounds 1 --holdout examples/holdout-lite.json
uv run --frozen python -m sre_evo confirm first_pair --benchmark sregym-lite \
  --mode contract --parent gen_001 --holdout examples/holdout-lite.json
cat evo_runs/first_pair/lineage.jsonl
```

历史离线测试 中，种子和候选都通过了三个开发样例，GEPA 没有接纳打平的提案。为了验证留出流程，显式指定该候选，与种子重新配对。两版各通过一个 Lite 样例，结论为 `inconclusive`。这个例子演示流程和回执，脚本不会因手册措辞变化而提高诊断能力。

[留出计划](examples/holdout-lite.json) 在首次 `run` 或 `evolve` 时登记。计划含 `benchmark`、`mode` 和非空 `cases` 列表。确认阶段重读计划、题目来源和快照，核对哈希、同模式、无重复 ID 或故障族。确认只允许一次，结果不会回流到提案器。跨题集确认比较的是同一批留出题上的父子表现。两套开发题的通过率不能直接相减。

## 选择数据源和模式

| 入口 | 模式 | 本次核对的范围 | 当前能证明什么 |
| --- | --- | --- | --- |
| `local-route` | 默认 `local` | 2 个本地状态机 | 端口检查、变更、HTTP 探测、回执重放和本地准入流程 |
| `aiopslab` | `contract` | 3 个独立模拟样例 | 检测、定位和缓解的提交参数与状态变化 |
| `aiopslab` | `worker` | 原 provider 的 `synthetic-detection` | 真实 worker、MCP、pi、合成判分与清理。无集群 |
| `aiopslab` | `native` | 清单 89，KIND 入口可选 87，排除 2 个 Flower 环境 | 已接原生入口，尚无真实故障回执。可选数不代表都能修复 |
| `sregym-lite` | `contract` | 1 个独立模拟样例 | 诊断后切换阶段，修正 Service selector，再查状态 |
| `sregym-lite` | `native` | 清单 17，执行配置允许 16 | 原生 CSV 和阶段解析已测，DinD 尚未实跑。原清单排除项保持禁用 |
| `cloud-opsbench` | `replay` | 754 组元数据、缓存和里程碑，运行了 1 组 | 只读工具回放，官方过程匹配，未判最终诊断正确性 |
| `pulse` | `simulation` | core 6 题、errors 5 题均有 fixture，运行了 11 题 | 官方 SimCluster、动作记录、状态变化和规则评分 |

`list` 输出 JSON，包括 `total`、`eligible` 和逐题排除原因。列题不启动集群。`sregym` 是带提示的 Lite 别名。全量 SREGym、Lite-IA 和 Incident Arena 暂无运行入口。

```sh
uv run --frozen python -m sre_evo list --benchmark aiopslab
uv run --frozen python -m sre_evo list --benchmark sregym-lite
uv run --frozen python -m sre_evo list --benchmark pulse
uv run --frozen python -m sre_evo list --benchmark cloud-opsbench
```

执行外部评测时须明确传入 `--mode`。除协议样例和单题合成 worker 外，须用一个或多个 `--case` 选题，或用 `--all` 明确选择整个可用集。建议先选一题，核对输出目录与成本。任一接口报错都不会自动切换模式。

## 复用外部仓库

外部目录是受信代码，按本机已核对的版本使用。首次运行前确认源码和评测环境的权限。显式 `--source` 绝对路径优先，其次读取下表变量，最后使用 [默认路径](benchmarks/base.py)。外部留出题的来源由环境变量或默认路径决定，确认阶段不能换源。

| 环境变量 | 指向的目录 |
| --- | --- |
| `SRE_AIOPSLAB_SOURCE` | `aiopslab-full-suite/benchmarks/aiopslab`，需保留上级仓库、已有虚拟环境、vendor 和 provider |
| `SRE_SREGYM_SOURCE` | `sregym-lite-evals/benchmarks/sregym-lite`，需保留相邻的 aiopslab 适配文件 |
| `SRE_CLOUDOPS_SOURCE` | [Cloud-OpsBench](https://github.com/LLM4Ops/Cloud-OpsBench) 根目录，含 benchmark、process-label 和 cloudops_agent |
| `SRE_PULSE_SOURCE` | [Pulse SRE-Bench 固定版本](https://github.com/PulseSRE/sre-bench/tree/2b2fc27aa92ab859a00481feab0262ec8110198b) 根目录。按实际部署指定目录 |

外部仓库不随压缩包分发。仅运行 `contract` 不需要这些仓库。若需在另一台实验机复现 Pulse，可以在受信的工作目录中取得同一版本。

```sh
git clone https://github.com/PulseSRE/sre-bench.git /absolute/path/to/pulse-sre-bench
git -C /absolute/path/to/pulse-sre-bench checkout --detach 2b2fc27aa92ab859a00481feab0262ec8110198b
export SRE_PULSE_SOURCE=/absolute/path/to/pulse-sre-bench
```

## 在隔离评测机运行原生任务

以下命令会创建真实评测环境并访问指定模型，可能产生费用。只在获授权的专用评测机运行。禁用脚本模型，按 README 配置执行模型。原生工具使用独立回环 MCP 会话。启动前确认 Docker 可用且指向预期的本机环境。真实环境发生错误时保留原生清理记录和失败现场。

**AIOpsLab** 使用 Docker、KIND、kubectl、原工程准备好的 Python 环境及运行时锁。默认读取源目录的 `runtime/runtime-lock.json` 和 `kind-arm64.yaml`。其他架构按原评测工程准备对应镜像及 KIND 配置，分别通过 `SRE_AIOPSLAB_RUNTIME_LOCK`、`SRE_AIOPSLAB_KIND_CONFIG` 指向绝对路径。`SRE_AIOPSLAB_LOAD_IMAGES` 接受本机镜像名的 JSON 数组。默认 worker 为每题 12 步、600 秒，可用 `SRE_AIOPSLAB_MAX_STEPS` 和 `SRE_AIOPSLAB_TIMEOUT_MS` 设置。

```sh
uv run --frozen python -m sre_evo run lab_native --benchmark aiopslab --mode native \
  --case noop_detection_social_network-1 --model provider/model
```

原生 worker 执行部署、故障注入、判分和清理。通用 shell 不会注册给 pi。受控查询限任务公开的应用命名空间，修复工具只覆盖已检查的 Service 第一项 targetPort。其他故障可能无法用当前动作集合修复。检测、定位、分析和缓解按原生阶段分别汇总，独立业务恢复未核实时 `verified` 为 null。

**SREGym-Lite** 需要 Linux amd64、特权 DinD、私有 cgroup 和匹配固定 revision 的镜像。原运行器为每题分配 8 CPU、16 GiB 内存。先在隔离机按原工程的 `run.py build` 与 `validate` 核实镜像和题目生命周期。原判分器需要 `SRE_SREGYM_JUDGE_MODEL` 和已配置的 `OPENAI_API_KEY`，使用原工程的 YiCloud 端点。确认该凭据仅适用于此端点。可用 `SRE_SREGYM_TIMEOUT` 设定容器总时限，默认 7200 秒。

```sh
uv run --frozen python -m sre_evo run gym_native --benchmark sregym-lite --mode native \
  --case service_wrong_pod_selection_hotel_reservation --model provider/model
```

原运行器使用 dsh 作为注册表别名。两套适配器均将执行回调替换为 pi，不启动 DSH。Lite 只在原生开放的阶段提交，修复阶段允许回滚 Deployment 和变更 Service selector。独立判分进程核对提交顺序、原生阶段记录、CSV、节点就绪和环境清理。诊断和缓解保留各自分数。

## 代码和回执在哪里

1. [base.py](benchmarks/base.py) 负责题单、筛选、来源指纹与分发。[local_route.py](benchmarks/local_route.py) 保留原端口状态机接口。其他适配器用 `run(task, directory, model, play)` 持有一次尝试的完整生命周期，让原工程负责启动、评分和清理，避免重复管理集群。
2. [episode.py](benchmarks/episode.py) 实现 `play`。pi 扩展只拿公开问题、阶段、工具定义和门控配置。Python 通过继承的本地套接字接收工具请求，校验参数、阶段、写前观测和写后复查。最多 16 次尝试，脚本单题最多 30 秒，外部模型单次 pi 执行最多 900 秒，受更短的上游时限约束。判分器私有 ID、令牌和参考答案不作为提示输入。
3. [MCP 客户端](benchmarks/mcp.py) 只访问 127.0.0.1 上的指定路径。回环会话密钥保留在控制侧。Cloud-OpsBench 和 Pulse 在进程内调用受信的离线库。所有交互都逐项核对 pi 与控制侧的工具 ID、参数和成功结果。
4. 每题的 `tool_receipts.jsonl` 保存调用、完整返回、是否被拦截。`benchmark_receipt.json` 保存来源、阶段分数和清理状态。`ledger.json` 串联工具证据。`score.json` 与 `scout.json` 区分任务失败和过程告警。原始回执和私有题单留在评测机，未经审查不得外发。
5. GEPA 在外部任务中只提议修改 [调度指令](prompts/benchmark.md)、[诊断手册](skills/incident/SKILL.md) 和 [门控参数](hooks/rules.json)。受信执行层的作用域限制与写后复查不可由候选关闭。所有资产仍执行静态差异审计。

**统计边界**　跨题集样例和当前外部来源均用于开发与接入验证。配对和 Pareto 计算保留，未验证的故障族独立性、业务恢复和统计功效不支持正式晋级。单独汇报可判断的 Top-1、模拟器复验、原生得分和里程碑覆盖率。没有完整证据标注的任务将闭环率留空，缺失维度不参与 Pareto 比较。执行失败、回执冲突和清理未知会中止该代并记录 `incomplete`。
