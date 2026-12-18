# 附录　源码与原始实验文件溯源索引

工作树为 C:/Users/24294/Projects/aao-value，分支 codex/decision-guided。父版本 1ab730a0e4cffd1619d2b6ff37c830fe2a611225。开发协议 dd4c2ac2。源证据 ../paired-evidence-960/SHA256SUMS 下 2593 项逐一复核。历史压缩档 ../DeepSeek-960-local.zip 的 SHA256 为 11f665e315ec50b881691a9ae7625fff7ec343390be74000c71f88979f690a4f。历史逐轮提示与回复、开发选择记录及全部失败保留原位，索引见 ../paired/findings.md 与 ../paired/framework.md（相对本文件）。本次数据根目录 ../decision-evidence（相对仓库根）。

- behavior.py 的 capture、signature、analyze、trajectories 对应 behavior-states.npz、behavior-pool.json、behavior-audit.json、behavior-features.json。loop.py 的 DecisionSearch 是显式选择的模型搜索变体，离线核查见 loop-rounds.csv 与 loop-lanes.csv。接入者须使用独立账本，不可恢复到历史目录。
- create.py 的 structures 与 build、design.py 的 train 与 select、solver.py 的 Control、vehicle.py 的 _finish 对应各题 bank、signals、fixed、train、select 文件。逐项保存完整方案、解证书、计时和启用次数。先导试算见 vehicle.txt、vehicle-pilot.jsonl。curves.py 逐解复核后生成 design.csv。fixed 表示固定轮数，计时仅作诊断。
- lock.json SHA256 为 505e74f518c9cde6b5b496c7d2ab6ec4009f7504ff1833eb3bac58ced5679a2a。冻结了 71835391 和相邻整数两个确认种子、完整方案、执行代码与选择证据摘要。data.py 按清单校验每个历史 winner，确认时 linux.py 只适用于此次实际胜出的两个全程静态方案，复用 paired/linux.py 和 paired/box.py。开发期全程策略由控制器转发，确认省去转发，保留评分函数与结构。直接生成程序只在隔离环境执行。使用 Ubuntu、bubblewrap、/home/gjd/aao-paired-lib，单进程单线程，四任务并行，进程地址空间上限 3 GiB，预热不计入单例时间。每个产品文件按题名及 classic、guided1–3、direct1–3、new 命名。子进程记录在 jobs/final。编号按种子升序。未产生成品的运行不调度。
- statistics_final.py 的 checked 调用 finalbench/data.py 的 check，核对独立证书及计时，输出 confirm-raw.csv、confirm-coverage.csv、confirm-pairs.csv。重抽样种子 681203。原始解本地保管。仅复算可在已有证据的副本上运行下面末两行。

在独立同名目录树重建，保留原始历史证据，创建空 decision-evidence。以下命令均在科研工作树执行。每次并行调度须待全部子任务成功结束才进入下一步。限时求解受负载影响，重建选优可能改变结果。若需复核原成品，使用原锁和原部署库的副本，保持相对目录名和文件字节一致，跳过重新选优及制锁，新的输出目录不得含已有确认结果。原锁还要求选择文件与源文件匹配。

~~~powershell
$env:PYTHONPATH='C:/Users/24294/Projects/aao-venv311/Lib/site-packages'
$env:PYTHONIOENCODING='utf8'
$env:OPENBLAS_NUM_THREADS=$env:OMP_NUM_THREADS=$env:MKL_NUM_THREADS=$env:NUMBA_NUM_THREADS='1'
py -3.11 -B -m decision.behavior
py -3.11 -B -m decision.behavior --audit
py -3.11 -B -m decision.behavior --features
py -3.11 -B -m decision.loop
py -3.11 -B -m decision.mux probes fixed
py -3.11 -B -m decision.mux timed train
py -3.11 -B -m decision.mux selection select
py -3.11 -B -m decision.linux lock
py -3.11 -B -m decision.mux final confirm
py -3.11 -B -m decision.curves
py -3.11 -B -m decision.statistics_final
~~~

固定历史实验无需联网或模型密钥。验证范围为新增模块编译、预算与冷却及强结构一致性相关 11 项测试、技能校验和 20261209-bilevel-prior-kb-v3 版本校验。未运行其余测试。