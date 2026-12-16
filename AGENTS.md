# pi SRE RSI 工程约定

所有实验在登记过的 VM 项目目录运行。使用 [README](README.md) 和 [运行手册](VM-SMOKE.md) 中的命令。只发布源码、方案和脱敏汇总。不得提交认证文件、个人目录、真实题单、答案、会话、环境清单或测试输出。实验数据位于 `evo_runs/`，部署配置位于 `.offline/`，启动材料位于 `launch/<id>/`，均不跟踪。真实模型、集群、GitHub 写入按实际授权范围执行。

## 验证

环境为 Python 3.12 和 `uv sync --frozen`，使用已安装的 Humanize 0.4.0 和 `sh tools/install_pi.sh` 核验过的项目级 pi 1.5.0。在 VM 根目录执行以下命令，均须退出 0。

```sh
export PATH="$PWD/.offline/pi/bin:$PWD/.venv/bin:$PATH"
ruff check . .hmz
ruff format --check . .hmz
python -B -m pytest -q -rs
for f in runtime/*.mjs benchmarks/*.cjs; do node --check "$f"; done
sh launch/run.sh --check
```

外部源不全时须报告跳过项。需要自检真实双槽时先准备专用环境，执行 `python -B -m tools.check_vm "$id"`。离线冒烟按 README 运行，检查 `tools.verify_campaign` 的结果。协议样例不得作为原生案例或统计晋级证据。

## 职责

- `.hmz/flows/sre_evolve` 只传实验 ID。`sre_evo/campaign.py` 负责锁、授权、轮次、发布状态与合并后复验。`panels.py` 固定题单、并发派题、收齐和封存。每次启动使用新 ID，写入不确定时先对账。
- `benchmarks/base.py` 选择适配器，`episode.py` 约束工具，`native/runner.py` 仅运行两道已登记的原生检测任务。`pi.py` 为唯一现场执行入口，`runtime/` 提供必需的 pi 扩展。
- `evaluator.py` 在独立进程复核轨迹和原生评分。`scout.py` 生成可回查的扫描结果。`gates.py` 计算统计与多目标准入。不得为候选降低门槛或修改确认题。
- `smoke_evolve.py` 通过 GEPA 生成补丁，`assets.py` 校验登记资产。正式提案限定为一个诊断技能文件，`revisions.py` 校验完整 Git 树。`github.py` 仅针对指定公开仓库的受保护主干。仅在确认门禁和合并后复验都通过时使用新版本。
