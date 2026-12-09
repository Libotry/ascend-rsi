# [RFC]: vLLM-Ascend 离线 Profiling 分析 Skill 包

> 本地 RFC 草案，仅参照 AISBench/benchmark 的 Issue 模板排版；**不向该仓库创建 Issue、PR 或提交代码**。本轮只重排原设计，技术范围、指标定义、安全边界与测试判据保持不变。

<a id="rfc-basic"></a>

## 0. 基础信息

**状态（Status）：** Draft（本地草案，未提交 Issue，未评审通过）  
**作者（Authors）：** 待填写（设计需求方/维护人确认）  
**创建日期（Created）：** 2026-12-09  
**更新日期（Updated）：** 2026-12-09  
**相关 Issue/PR：** 无；本地整理，不关联或创建 AISBench/benchmark Issue/PR。  
**文档版本：** 1.1.0（RFC 排版修订；原设计基线为 1.0.0）  
**拟建包：** `vllm-ascend-profiling`  
**适用范围：** 独立 Skill 包；仅 vLLM-Ascend；第一阶段只分析已经采集并导出的 Profiling 产物。  
**实现/验证状态：** 本文描述拟实现机制，不代表包、接口、测试或 NPU 能力已经实现/验证；前序调研为固定源码快照的静态核查。

**模板基线：** [AISBench/benchmark 中文 RFC 模板](<https://github.com/AISBench/benchmark/blob/df22552cc9e5981b036d8af267c09f6fb7c53c50/.github/ISSUE_TEMPLATE/005_rfc.yml>)（`master@df22552c`，2026-12-08）。采用其 0–7 与附录结构，不复制 GitHub 表单占位项或自动生成社区提交信息。

<a id="rfc-overview"></a>

## 1. 概述

### 1.1 简介

采用 **“1 个总控 Skill + 5 个专题 Skill + 1 套公共数据/计量/证据底座”**。总控负责路由和汇总，专题负责领域推理，脚本负责可复现的解析、计算、校验与报告。原始输入只读，分析器默认完全离线、仅用 CPU，不启动服务、不占用 NPU、不修改环境。**Skill 端到端离线还要求受控本地模型/宿主；使用云模型分析脱敏摘要必须单独显式授权，不能宣称全链路离线**（§3.4.1）。

本提案将分散在三个仓库中的解析、诊断规程和交付规范整理为一个可独立装配的离线分析包。核心价值是统一事实、范围和证据，让用户既能请求全面分析，也能直接调用计算、通信或调度专题，而不触发采集、部署和实机修改。

<a id="requirements"></a>

### 1.2 动机

| 角色 | 业务场景与痛点 | 本设计的价值 |
|---|---|---|
| 推理性能工程师 | 已有多 Rank Profile，却需在不同工具间手写查询，热点、通信与下发分析口径不统一 | 一次建立可信上下文，按问题选择专题，结果可追溯、可复算 |
| vLLM-Ascend 开发者 | 单看某 Kernel 或某 Rank 容易把等待误判为慢链路，把空泡误判为 Python 慢 | 区分事实、假设和补证要求，避免无依据的优化方向 |
| Agent 使用者/集成人员 | 三仓 Skill 有同名能力、强制步骤和依赖，整包叠装会重复解析、反复询问甚至触发外部动作 | 独立技能包、统一契约、可单独调用的专题，不依赖三套 Agent 运行时 |
| 报告消费者 | 工具 `success` 或报告存在不能证明数据完整、结论可靠 | 同时展示执行状态、分析质量、专题覆盖与限制，不用一个状态掩盖缺失 |

不实施本提案时，使用者仍需自行协调多套 Skill 的数据口径与依赖，容易重复解析、误读覆盖范围或将工具退出成功当成诊断完成。本提案以共享上下文和证据契约收口这些差异，而不是增加新的线上调优权限。

### 1.3 目标

**本期做（In-Scope）**：

- 本地可访问的、已经采集并导出的 vLLM-Ascend DB/CSV 数据；支持单 Rank、多 Rank和多节点产物的离线读取。
- 数据盘点、能力识别、分析窗口确认、基础总览、计算/通信/调度专题分析、结构化结果与 Markdown 报告。
- 已有元数据充分时分析 Prefill/Decode、图模式与同角色 Rank 差异；不充分时明确未知。
- 一个独立发布的 Skill 包；六个 Skill 可分别注册，专题可直接调用；执行不依赖并行子 Agent。
- 数据质量、指标定义、证据定位、有限资源、只读输入、安全输出和可复现测试。

**不做（Out-of-Scope）**：

- 在线或离线重新采集、原始二进制导出、自动 `torch_npu.profiler.analyse()`、连接 SSH、执行 `npu-smi`、启动/停止推理服务。
- 修改环境、自动安装依赖、改绑核、改代码、参数寻优、ABBA 实测、性能收益或模型精度验收。
- 训练/RL 训练阶段分析、整模型训练 MFU；Triton/AscendC 自动优化、算子替换回图；sim 仿真。
- 通用 GPU、MindIE/SGLang 等其他框架的专项诊断。未知框架只允许通用事实盘点，不伪称已确认 vLLM-Ascend。
- Snapshot pickle、msMemScope 深度显存分析、压缩包自动解包、复杂 HTML/在线服务和 Web GUI。
- 第一版不比较两个独立 Run 的性能改善；后续可在完全离线前提下增加双 Profile 对比。

用户前述“离线采集”在本设计中按其后续限定解释为**离线分析既有产物**，不包含任何采集行为。

<a id="rfc-usecases"></a>

## 2. 用例分析

### 2.1 场景、约束与关键验收

| 用例 | 用户输入/期望 | 主要功能点 | 性能、安全与DFX要求 |
|---|---|---|---|
| UC01 全面分析 | 既有 Profile 路径与问题描述 | 盘点、总览、按证据选择专题、汇总报告 | 统一窗口/计量；有界读取；输出三轴状态与证据 |
| UC02 计算热点 | 算子或 Shape 关注范围 | 变体分组、耗时分布、转换与融合候选 | 无PMU不猜Bound；聚合CSV不重建分位数；不改源码 |
| UC03 通信/快慢Rank | 已有多Rank数据与可选拓扑 | 同角色对比、等待/传输线索、覆盖检查 | 无公共时钟不推跨机先后；缺Rank不报全局完整 |
| UC04 Host空泡 | 已有Device与可选Host链 | 全流覆盖、下发/同步关联、反证 | Free高不自动等于Host Bound；无Host链可靠降级 |
| UC05 仅校验/低能力输入 | DB/CSV/Trace-only或缺字段产物 | 格式/字段能力与可分析范围 | 不重新采集、不导出；不支持要有回执，不崩溃或补零 |
| UC06 独立调用/集成 | 专题Skill或facts-only CLI | 公共上下文复用、确定性结果与Markdown | 只读本地数据；宿主LLM隐私单独授权；版本可回滚 |

上述用例沿用已确认的离线范围。具体资源限额见§3.3.5，安全隐私见§3.4，接口见§3.5，精确测试判据见§4；不将设计目标表述为已验证性能。

### 2.2 需求追踪与验收映射

| ID | 需求/成功标准 | 设计落点 | 主要验收 |
|---|---|---|---|
| R01 | 一个独立包，1 总控 + 5 专题；不依赖三套 Agent 的装配 | §3.1、§3.3.1、§3.4 | H01、H02、I04 |
| R02 | DB/CSV 按字段能力分析，Trace-only 不误报深查 | §3.3.2、§3.3.3 | H03、E01、E02 |
| R03 | 输入只读、无网络/NPU/服务副作用 | §3.4.1 | E07–E10、I03 |
| R04 | 同一窗口、计量定义和事实源，处理多流与裁剪 | §3.3.2.3、§3.3.4.1 | G01–G04、P01 |
| R05 | 计算/通信/调度专题可独立运行并交叉补证 | §3.3.1、§3.3.4.3 | H04–H06、G08、I04 |
| R06 | Rank 覆盖、角色可比性和时钟关系分别判断 | §3.3.2.4 | G05、G07、E03 |
| R07 | 三轴状态、字段覆盖和降级语义一致 | §3.3.3.4、§3.5.2.3 | E01–E06、I01 |
| R08 | 报告每个量化结论有定义、范围和证据 | §3.3.3.2、§3.3.3.3、§3.5.2.4 | H07、G09、I04 |
| R09 | 缺版本、缺 PMU 不阻断可执行的基础分析 | §3.3.2.2、§3.3.4.3 | H03、E02、C01 |
| R10 | 扫描/查询/内存/时间有界，不静默截断 | §3.3.5 | E05、E06、N01–N03 |
| R11 | 依赖可诊断、上游版本固定、许可可追踪 | §3.2、§3.4 | I02、C02–C04 |
| R12 | 无宿主专有路径依赖，前后一年兼容措施明确 | §3.1.4、§3.4.4 | I04、C03–C05 |
| R13 | 区分CLI离线与宿主LLM出站，敏感证据默认不外传 | §3.4.1 | E09、E10、I05 |

<a id="rfc-design"></a>

## 3. 方案设计

<a id="architecture"></a>

### 3.1 总体方案

- **基础事实层**：优先适配 `mindie-profiler`，复用其格式处理和区间核算能力；通过本包的版本化契约约束输出，不能直接把所有上游字段视为同口径。
- **诊断方法层**：提炼 msagent 的计算、通信、调度和快慢 Rank 规程，形成按需加载的专题指令；不原样叠加载入相互竞争的总控规则。
- **工程交付层**：吸收 MindSpeed-Agent 的输入质量、固定分析范围和证据化交付规范；不引入其服务生命周期、采集脚本或优化状态机。
- **验收原则**：量化结论均可定位到输入与计算定义；缺失是 `null` 而不是零；数据不足时降级而不猜根因；工具退出成功不等于专题已完成。

#### 3.1.1 现有架构与新增边界

本工作为**新建独立包**，没有待改造的本包存量代码。本次只交付设计，不修改三个上游仓库，也不生成已安装的 Skill。下列为前序调研核实的上游路径与拟建边界；具体固定来源见 附录 A。

| 已核实的上游路径/职责 | 本次处理 | 拟新增边界 |
|---|---|---|
| MindIE `profiler` 的 [analyze.py](<https://github.com/mindie-agent/profiler/blob/be418c78f8101b708757276c4ac161e849c668cb/mindie_profiler/analyze.py>)、[accounting.py](<https://github.com/mindie-agent/profiler/blob/be418c78f8101b708757276c4ac161e849c668cb/mindie_profiler/accounting.py>)、[cross_rank.py](<https://github.com/mindie-agent/profiler/blob/be418c78f8101b708757276c4ac161e849c668cb/mindie_profiler/cross_rank.py>)：格式处理、区间计量、Rank 统计 | 优先以固定依赖适配，不安装 MindIE 完整插件 | `ProfilerAdapter` 隔离上游版本、内部对象与契约差异；`MetricEngine` 是唯一计量入口 |
| msagent 的 [computation](<https://gitcode.com/Ascend/msagent/blob/5414d8b136eca5faeac2f3061ef55dbaf7598386/skills/profiler/ascend-computation-analysis/SKILL.md>)、[communication](<https://gitcode.com/Ascend/msagent/blob/5414d8b136eca5faeac2f3061ef55dbaf7598386/skills/profiler/ascend-communication-analysis/SKILL.md>)、[schedule](<https://gitcode.com/Ascend/msagent/blob/5414d8b136eca5faeac2f3061ef55dbaf7598386/skills/profiler/ascend-schedule-analysis/SKILL.md>) 和 [fast/slow Rank](<https://gitcode.com/Ascend/msagent/blob/5414d8b136eca5faeac2f3061ef55dbaf7598386/skills/profiler/ascend-cluster-fast-slow-rank-detector/SKILL.md>) 规程 | 保留领域知识，重新组织专题指令，不整体加载其总控/强制路由 | 五个分支的检查清单、证据要求和适用条件；对外动作规则统一由本包收口 |
| msagent / MindSpeed 调用的 `msprof-analyze` | 可选专题后端，不成为总览的必装依赖 | `MsprofAnalyzeAdapter`；只在兼容矩阵中启用已测子命令，验证实际输出表而非仅退出码 |
| MindSpeed 的 [ascend-msprof-analyze-cli](<https://gitcode.com/Ascend/MindSpeed-Agent/blob/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f/skills/model-optimization/common/ascend-msprof-analyze-cli/SKILL.md>) 与报告/证据流程 | 复用分析选路与结果交付原则 | 不继承远端执行、自动安装、采集、服务重启或寻优流程 |
| MindSpeed 的 [采集解析脚本](<https://gitcode.com/Ascend/MindSpeed-Agent/blob/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f/skills/model-optimization/inference/ascend-profiling-collection/scripts/run_remote_analyse.py>)、[热点解析脚本](<https://gitcode.com/Ascend/MindSpeed-Agent/blob/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f/skills/ops-dev/triton/profile-bottleneck-analyzer/scripts/parse_profile.py>) | 仅作为风险参考，不直接搬入 | 修正默认首 Rank、Kernel 累加分母、自动稳态假设等差异；本包定义独立验收 |

#### 3.1.2 总体架构关系图

```mermaid
flowchart TB
    U[用户/宿主 Agent] --> M[总控 Skill]
    U --> D[直接调用专题]
    M --> V[validate]
    M --> O[overview]
    M --> T[compute / communication / schedule]
    D --> V
    D --> T
    V --> C[共享 ProfileContext / AnalysisPlan]
    O --> C
    T --> C
    C --> K[确定性公共底座]
    K --> P[ProfilerAdapter 基础后端]
    K --> A[MsprofAnalyzeAdapter 可选后端]
    P --> S[只读 Profiling 输入]
    A --> S
    K --> E[Observations / Evidence]
    T --> F[Finding 草案]
    E --> G[FindingValidator / ResultValidator]
    F --> G
    G --> R[AnalysisResult + Markdown 报告]
```

**说明**：Skill 不自行管理 SSH、服务或设备。基础脚本产生事实；专题消费同一份上下文并返回 Finding，不能换窗口/分母。可选后端失败进入专题降级而非伪造结果。总控不再实现第二套解析器。箭头表示调用或数据依赖，不表示输入目录可写。

#### 3.1.3 核心类职责与扩展点（均为拟新增）

```mermaid
classDiagram
    class AnalysisCoordinator {
        +prepare(request) PreparedRun
        +finalize(run, topicResults) AnalysisResult
    }
    class InventoryScanner {
        +inspect(inputSet, budget) Inventory
    }
    class CapabilityResolver {
        +resolve(inventory) CapabilityMatrix
    }
    class WindowPlanner {
        +resolve(request, inventory) WindowSet
    }
    class BackendAdapter {
        <<interface>>
        +probe(source) SourceCapabilities
        +extract(plan) FactBundle
    }
    class ProfilerAdapter
    class MsprofAnalyzeAdapter
    class MetricEngine {
        +normalize(bundle, definitions) ObservationSet
    }
    class TopicStrategy {
        <<interface>>
        +requirements() CheckSpec
        +evaluate(context, facts) TopicResult
    }
    class FindingValidator {
        +validate(topicResult, context) ValidationResult
    }
    class ReportBuilder {
        +render(result) ReportArtifacts
    }
    AnalysisCoordinator --> InventoryScanner
    AnalysisCoordinator --> CapabilityResolver
    AnalysisCoordinator --> WindowPlanner
    AnalysisCoordinator --> MetricEngine
    AnalysisCoordinator --> TopicStrategy
    MetricEngine --> BackendAdapter
    BackendAdapter <|.. ProfilerAdapter
    BackendAdapter <|.. MsprofAnalyzeAdapter
    AnalysisCoordinator --> FindingValidator
    AnalysisCoordinator --> ReportBuilder
```

**说明**：Adapter 是数据格式/工具版本的隔离点；TopicStrategy 是检查项和规则的扩展点。Skill 的自然语言推理不属于可执行 Python 类实现；`TopicStrategy` 只提供确定性候选与证据检查，LLM 可在其上补充有类型的假设。所有定量字段必须经过 FindingValidator，不把 LLM 文本当数值事实源。

#### 3.1.4 包结构与宿主装配

以下全部为拟建路径，不表示已实现：

```text
vllm-ascend-profiling/
├── package-manifest.json
├── dependency-lock.json
├── skills/
│   ├── vllm-ascend-profile/SKILL.md
│   ├── vllm-ascend-profile-validate/SKILL.md
│   ├── vllm-ascend-profile-overview/SKILL.md
│   ├── vllm-ascend-profile-compute/SKILL.md
│   ├── vllm-ascend-profile-communication/SKILL.md
│   └── vllm-ascend-profile-schedule/SKILL.md
├── shared/
│   ├── scripts/analyze.py
│   ├── profiling/{coordinator,inventory,capabilities,windows,metrics}.py
│   ├── profiling/{findings,reports,safety,status}.py
│   ├── profiling/adapters/{base,mindie_profiler,msprof_analyze}.py
│   ├── profiling/topics/{overview,compute,communication,schedule}.py
│   ├── schemas/{request,context,observation,topic-result,result}.schema.json
│   ├── references/{input-contract,metrics-contract,diagnosis-rules}.md
│   └── templates/report-template.md
├── tests/{unit,formats,contracts,cli,skill,performance}/
├── tests/fixtures/{synthetic,sanitized}/
└── THIRD_PARTY_NOTICES.md
```

- 六个 Skill 平级注册；“父子”是本包的逻辑路由关系，不依赖宿主提供 Skill 继承机制。
- 安装粒度为整个包，保留共享资产。单独复制某个 `SKILL.md` 导致资产缺失时明确报错，不从网络补齐。
- 路径优先由 `--package-root` 显式提供；未提供时从当前 Skill 的真实路径向上查找 `package-manifest.json`，最多 4 层，且验证包 ID、资产摘要和目录边界。不依赖用户当前工作目录。
- 各宿主适配器只负责六个 Skill 的注册和包根路径传递。V1 不绑定 DSH/Codex/Claude 的私有目录，不修改宿主全局配置；宿主专项安装实现不在本文中假定已存在。

#### 3.1.5 执行模型

本包是本地短任务 CLI + Skill 规程，不是常驻服务，不引入分布式状态机、任务队列、设备租约或远端执行。

- V1 默认同一 Run 串行执行专题和 Rank，避免重复解析、并发写文件和峰值内存叠加；专题之间通过类型化补证请求协作，由总控统一调度。
- 后端可在本包拥有的 CPU 子进程内运行；以文件承接 stdout/stderr 和结构化输出，避免巨量输出及对命名管道能力的依赖。超时只终止本任务的子进程，不清理系统其他进程。
- 一个 Run 只有一个写入者。独占创建输出目录和锁；锁冲突拒绝接管。异常锁不自动删除，由操作者核对进程归属后执行显式恢复。
- 事实准备、专题输出、最终结果分开原子写入；最终 `result.json` 以同目录临时文件 + 原子替换发布。中断前的检查点不是完成结果。

<a id="reuse"></a>

### 3.2 技术选型

#### 3.2.1 方案比较与明确决策

| 方案 | 优点 | 风险/成本 | 决策 |
|---|---|---|---|
| A：直接叠装三套插件、依次运行 Skill | 初始装配快 | 同名指令冲突，多解析器/状态源/生命周期；离线边界难约束 | 不采用 |
| B：独立包 + 统一契约 + 固定后端适配 + 精选 SOP | 职责清楚、可追踪、迁移成本可控、可离线测试 | 需要适配层和指标契约，必须维护兼容样本 | **采用** |
| C：从零重写全部 DB/CSV/Trace 解析和专家规则 | 可完全控制 | Schema 演进、异步关联、重复 Task ID 和计量正确性维护成本高 | 不作为第一版；仅内建必要的契约校验/纯函数 |
| D：仅写一个大 Skill，让 LLM 临时 SQL/脚本分析 | 无需工程底座 | 结果不可复现、容易改变分母、危险 SQL 和内存失控 | 不采用 |

#### 3.2.2 依赖基线与能力承诺

- 本包以 Python **3.11** 为最低设计基线，优先 Linux x86_64/aarch64；Windows 作为本地离线执行兼容目标，不表示 Windows 支持 NPU 采集。
- 初始候选基础后端为 `mindie-profiler` **0.5.18 / `be418c78…`**；此处为调研候选，不是已通过本包验收的版本。发布锁文件须使用实际可获得的版本与内容摘要，且通过 §4 后才能列入支持矩阵。
- 适配器优先使用上游公开 API/CLI。若确需固定版本内部对象，必须只在适配器内部引用、锁精确版本、增加契约夹具；不得把内部类型暴露为公共接口。
- `msprof-analyze` 为可选依赖；首发的准确版本/子命令集合由适配测试产生，未登记即 `unsupported`，不得自动下载最新版本或自行降级后隐藏差异。
- 基础计量只由一个已选定的后端/本包契约投影产生。专题后端输出保存为补充证据，不与基础指标相加。上游没有满足定义的字段时输出 `null` 或不支持，不能只因字段同名就重命名采用。
- 缺少基础必需依赖时 `doctor` 给出离线安装提示并失败；分析过程不联网、不 `pip install`，也不导入 `torch_npu` 初始化设备。

<a id="rfc-functional"></a>

### 3.3 功能与性能设计

<a id="skills"></a>

#### 3.3.1 六个 Skill 的职责与路由

##### 3.3.1.1 职责表

| Skill | 输入 | 必做/输出 | 禁止/边界 |
|---|---|---|---|
| `vllm-ascend-profile` | 用户问题、输入路径、可选分析范围 | 识别目标；先校验；确认窗口；选择专题；处理补证请求；汇总报告 | 不重复解析，不默认全部专题，不自行执行外部动作 |
| `…-validate` | 输入集、可选预期拓扑/元数据 | Inventory、字段能力、SourceRef、数据问题、可执行检查清单 | 不确定根因，不把文件存在当作完整采集 |
| `…-overview` | 同一 ProfileContext 和 FactBundle | 窗口/忙时/工作量/热点/同角色 Rank 概览，建议专题 | 不把总览占比直接升格为因果结论 |
| `…-compute` | 计算事件、变体、可选 Host/PMU/结构信息 | 算子分布、AICPU/转换/调用密度、可融合候选、Bound 假设 | 缺 PMU/Shape 不填零；不改代码，不承诺融合必快 |
| `…-communication` | 通信事件、组/角色、可选字节/时钟映射 | 等待与传输证据、局部耗时偏差、可支持时的慢 Rank/慢链路线索 | 不以最长通信耗时判慢链路；不凭未知时钟算进入先后 |
| `…-schedule` | Device 事件、Host/CANN 关联、可选 Step/流信息 | 未覆盖间隙、下发几何、同步/队列线索、补证建议 | 单凭 Free 高/API 长不确认 Host Bound，不执行绑核 |

专题可独立调用：先读取既有 ProfileContext 并验证指纹；不存在时复用 `prepare` 的最低输入校验。禁止为独立调用另外实现一套扫描和窗口算法。

##### 3.3.1.2 路由与停止规则

| 用户请求 | 默认路径 | 停止/降级条件 |
|---|---|---|
| “全面分析这份 Profile” | validate → overview → 由证据选择最多 3 个专题 | 某专题缺最低字段则返回明确状态，不为凑全分析而猜测 |
| “通信为什么慢” | validate → 必要总览 → communication | 发现疑似入场迟延时可请求 schedule/compute 补证 |
| “某个 MatMul 为什么慢” | validate → compute（可选算子/Shape 过滤） | 无 Shape/PMU 时仅报告耗时事实与待验证假设 |
| “NPU 有大量空泡” | validate → overview → schedule | 若间隙被其他流/通信覆盖则否定该局部空泡假设 |
| “只检查能不能分析” | validate | 不强制窗口、不执行专题 |

每专题最多发起 1 次跨专题补证请求；总控最多处理 2 次补证跳转，同一 `(topic, check, window, rank_scope)` 不重复执行。证据仍不足就结束为有限分析；不能通过 A 引用 B、B 引用 A 形成循环自证。

##### 3.3.1.3 关键业务流程图

```mermaid
flowchart TD
    A[接收离线输入与问题] --> B[只读盘点/能力识别]
    B --> C{输入可读且有可用能力?}
    C -- 否 --> X[生成不可用/失败回执与排障建议]
    C -- 是 --> D{目标是否仅校验?}
    D -- 是 --> R[校验结果报告]
    D -- 否 --> E{有可信窗口或显式 full-range?}
    E -- 否 --> Q[请求选择窗口/确认 full-range]
    Q --> E
    E -- 是 --> F[准备唯一上下文与事实]
    F --> G[按目标和能力执行专题]
    G --> H{有预算内未处理补证?}
    H -- 是 --> G
    H -- 否 --> I[证据/数值/覆盖与状态校验]
    I --> J[原子发布结果和报告]
```

**说明**：无窗口只影响需要时间范围的分析，不影响盘点。非交互 CLI 不能自行替用户确认完整范围，应返回 `NEEDS_WINDOW`。不支持的数据返回可读回执；I 阶段发现数值/引用错误时拒绝该条 Finding，不能把异常文本混入正式结果。

##### 3.3.1.4 核心时序与边界

```mermaid
sequenceDiagram
    actor User as 用户
    participant Host as 宿主/总控Skill
    participant CLI as 公共CLI
    participant Backend as CPU后端子进程
    participant Topic as 专题Skill
    participant Output as 独立结果目录
    User->>Host: 输入路径与分析问题
    Host->>CLI: prepare(request)
    CLI->>CLI: 只读扫描/能力/窗口校验
    alt 需要窗口确认
        CLI-->>Host: NEEDS_WINDOW + 候选边界
        Host-->>User: 仅询问阻塞项
        User->>Host: 选择窗口/完整范围
        Host->>CLI: prepare(更新后的request)
    end
    CLI->>Backend: 固定版本、只读源、预算化抽取
    alt 后端输出可用
        Backend-->>CLI: FactBundle + coverage
        CLI->>Output: 写context/observations/checkpoint
        CLI-->>Host: facts_ready + 引用
        loop 串行选择专题
            Host->>Topic: 同一context/plan/证据引用
            Topic-->>Host: TopicResult草案/补证请求
            Host->>CLI: validate-topic(草案)
            CLI-->>Host: 通过/拒绝原因
        end
        Host->>CLI: finalize(已校验专题结果)
        CLI->>Output: 原子发布result与report
        CLI-->>Host: 状态三轴 + 报告路径
    else 失败/超预算
        Backend-->>CLI: 错误或有界诊断
        CLI->>Output: 失败/有限检查点与原因
        CLI-->>Host: 明确错误，不启动采集或安装
    end
```

**说明**：总控只负责调度与解释，不持有第二份可变事实。后端执行为本地 CPU 工作，输出路径固定在 Run 目录内。V1 无 NPU、SSH、服务生命周期和并行专题；宿主即使不支持子 Agent，也可按相同角色顺序执行。

<a id="inputs"></a>

#### 3.3.2 输入、窗口、拓扑与能力模型

##### 3.3.2.1 输入能力分级

| 输入/能力级别 | 可执行能力 | 不承诺的能力/处理 |
|---|---|---|
| 具有合格时间字段的 Profiler DB | 精确事件计量、变体、可用字段支持的 Host/通信关联 | 缺表、Schema 不兼容或关联歧义时按检查项降级 |
| 事件明细 CSV（有起止/耗时、Rank、流等） | 可验证单位后的时间分布、热点、区间运算 | 缺 Host/通信/Shape 字段时不补造；时间语义不明确时禁区间运算 |
| 聚合 CSV（只有次数/总耗时/均值） | 算子累计工作量、次数和已声明统计 | 不能求真实忙时并集、空泡、通算重叠或完整调用分布 |
| `analysis.db`、Step CSV、profiler 配置和集群分析结果 | 窗口/版本/拓扑及补充证据 | 不能假定每个分析模式都会生成相同表 |
| Trace-only（数组根或 `traceEvents` 根） | V1 保证有界盘点：结构、字段、事件类型、单位声明和源身份 | 深层诊断默认 `unsupported`；仅兼容矩阵明确支持的有限提取可启用；不自动转 DB/导出 |
| 原始未导出二进制、pickle、压缩包 | 识别后给出 `UNSUPPORTED_INPUT` 和外部处理建议 | 不导入 pickle、不解包、不启动框架解析 |

DB 优先不是盲选规则：多份候选 DB 必须先建立 capture/Rank 身份；不能按最新 mtime 静默选取。DB 与 CSV 只有在 capture 身份或明确映射成立时才能认定同源；同名算子或同目录不足以证明。

##### 3.3.2.2 元数据与能力发现

元数据来源优先级：用户显式输入及其声明 → 产物自带可核对字段 → 兼容矩阵解释。保留每项 `value/source/confidence`，冲突不覆盖原值，而是列出冲突并限制相关解释。

- 版本未知不是全局硬门禁。可核验事件统计继续，框架阶段、峰值、频率及架构特定规则降级；不得主动联网或连设备补版本。
- 已明确是其他框架时，框架专项目标 `unsupported`；框架未知时只做明确标为通用的事实分析，或请用户离线确认 vLLM-Ascend。
- 能力矩阵按 source/Rank/check 记录 `available / missing / ambiguous / incompatible`，不是“DB=true 则全能力=true”。
- `profiler_level` 低、PMU 缺失、通信字段默认值均不等于硬件值为零。缺少单位/时钟语义的时间字段不可用于精确区间运算。

##### 3.3.2.3 分析窗口与阶段

1. 用户显式选择的 Step/时间窗口优先，记录 `source=user`，不可伪称工具识别；同时校验它确实落在数据范围内。
2. 未显式选择时，从可靠 ProfilerStep/MSTX/已验证阶段边界生成候选，记录原始定位符；多种候选冲突时请用户选择，不能按算子名猜边界。
3. 没有可靠边界时，要求显式 `full_range`；完整范围可能含 warmup、编译、Prefill/Decode，不等于稳态。仅盘点/聚合统计可在不求区间指标的情况下继续。
4. `phase=prefill|decode|unknown` 是独立注解，不用于反向生成窗口。用户声明 Decode 但没有边界时应标 `declared` 而非 `verified`。
5. 内部区间为任意精度整数 ns、左闭右开 `[start,end)`；原单位必须明确换算，不得用浮点毫秒回推“精确 ns”。JSON中的时间戳/整数ns使用十进制字符串，避免宿主JavaScript在2^53之外损失精度，见§3.3.3.2。
6. 同一 Run 的专题共用冻结的 `context_hash`、WindowSet 和 Scope；每个窗口独立统计，不跨重叠窗口直接相加。补证只在原范围内读取已登记数据；需要新增窗口/数据源时创建派生Run和新context_hash，登记parent_run_id，不静默改写原上下文。

##### 3.3.2.4 Rank 覆盖、角色与时钟

- 身份为 `(node_id, rank_id)`；缺少 node/rank 时分配 `source-local` 身份并标未知，不以目录排序冒充全局 Rank。
- `expected_ranks` 仅来自可信拓扑/用户声明；不默认以 `TP×DP` 代替实际运行进程。未知时 `rank_completeness=unknown`；已知但缺 Rank 时为 `incomplete`。
- 比较组至少包含 PP stage、DP/TP/EP 角色、逻辑工作负载/Shape 范围和 Step 对齐依据。PP 不同 stage 不混成一个快慢卡排名。
- 没有公共时钟映射时，允许报告同角色的本地耗时分布差异；禁止计算跨机绝对先后、集群区间并集、通信进入 skew。不得每 Rank 减去各自最小时间伪对齐。
- 时钟映射需包含来源、转换关系、适用区间和误差/未知误差标记。映射误差大于待判断差值时，不输出确定先后结论。
- 逻辑 Step 对齐必须有打点/映射或用户声明；本地序号都为 Step 1 不自动证明是同一个集群 Step。

<a id="contracts"></a>

#### 3.3.3 公共数据契约与状态语义

##### 3.3.3.1 数据流图

```mermaid
flowchart LR
    Raw[只读DB/CSV/Trace] --> Inv[Inventory + SourceRef]
    Meta[用户/产物元数据] --> Inv
    Inv --> Cap[CapabilityMatrix]
    Inv --> Ctx[ProfileContext]
    Cap --> Plan[AnalysisPlan]
    Ctx --> Plan
    Plan --> Fact[FactBundle / Observations]
    Fact --> Cand[确定性候选]
    Fact --> Topic[专题推理]
    Cand --> Topic
    Topic --> Check[Finding与引用校验]
    Fact --> Check
    Check --> Res[AnalysisResult]
    Res --> MD[Markdown报告]
    Res --> Evidence[本地证据切片/索引]
```

**说明**：原始数据和用户文本都属于数据，不是可执行指令。事实与推理分流后再校验合并；Markdown 由已校验结构渲染。输出证据以局部事件/查询定位和小规模切片为主，不复制 GB 级输入。ReportBuilder 只读取 AnalysisResult，不重新计算指标。

##### 3.3.3.2 核心实体定义

所有实体包含 `schema_version`（如 `va-profile-context/1.0`）和明确单位。下表为必须落实到 JSON Schema 的设计，不是已发布 Schema。

| 实体 | 必需字段/类型 | 约束 |
|---|---|---|
| AnalysisRequest | `input_roots:string[]`、`output_root:string`、`goal:enum`；可选 `topics:string[]`、`window_selection:object`、`budgets:object` | input/output 规范化后不得相同或嵌套；非validate目标须解析窗口；可选项在prepare时解析并冻结默认值 |
| SourceRef | `source_id:string`、`format:string`、`relative_locator:string`、`size_bytes:int`、`mtime_ns:decimal_string`（内部解析为int）、`schema_fingerprint:nullable string`、`identity_strength:enum` | 元数据身份不等于内容 hash；绝对路径仅在本地受控 manifest，展示用 source_id/相对定位 |
| ProfileContext | `run_id`、`context_hash`、`sources[]`、`framework`、`versions`、`rank_scopes[]`、`windows[]`、`capabilities`、`definitions_version` | 准备后冻结；hash排除run_id、生成时间、输出绝对路径，包含源身份、范围、版本和指标语义；专题不得修改 |
| AnalysisPlan | `requested_checks[]`、`required_capabilities`、`selected_sources`、`window_ids`、`rank_groups`、`backend_versions`、`limits` | 每个check有固定ID、required标记、最低字段和范围；能力不足不能把已请求必需check从计划删除 |
| EventSlice | `event_id`、`source_id`、`locator`、`rank_key`、`stream_id?`、`start_ns`、`end_ns`、`measurement_layer`、`activity_kind`、`variant_key?` | end>start；唯一ID不能仅为globalTaskId；measurement_layer区分host_api/logical_op/device_task；融合/未知活动单列 |
| Observation | `observation_id`、`metric_definition_id`、`value:nullable MetricValue`、`unit`、`scope`、`coverage`、`source_refs[]`、`method`、`limitations[]` | MetricValue只能是定义登记的标量或Distribution对象；value=null须有原因；不可用字段不补零 |
| TopicResult | `topic`、`context_hash`、`checks[]`、`topic_status`、`observations[]`、`findings[]`、`reason_codes[]` | context/范围匹配；只可引用/投影已登记Observation，不允许分支自行新增数值事实；未请求专题不冒充完成 |
| Finding | `finding_id`、`kind`、`claim_code`、`summary`、`observation_refs[]`、`scope`、`confidence`、`verification_state`、`counter_evidence[]`、`next_checks[]` | 事实、假设、建议分型；V1 没有“已验证优化收益”状态 |
| AnalysisResult | `run_id`、`request`、`context_ref`、`execution_status`、`analysis_quality`、`topics`、`observations`、`findings`、`limitations`、`artifacts`、`provenance` | 唯一终态结果；报告文件存在不改变状态 |

`variant_key` 至少按可得的 `(kernel_name, input_shapes, input_dtypes, input_formats)` 组成；未知字段保留 null，不用第一条记录代表整个同名算子。`scope` 至少有 source/rank 或角色组、window、phase 及来源；跨专题引用必须范围可解释。

**数值序列化**：内部计算用整数/Decimal，不经过IEEE-754时间戳。JSON中绝对时间、mtime及单位为ns的整数/分位数统一用十进制字符串；count在安全整数范围内用JSON number，比例用有限number。`MetricValue`由metric_definition指定为标量数值、十进制字符串或Distribution；Distribution的ns字段仍是十进制字符串。禁止NaN/Infinity。展示层只在扣除整数基准、校验范围后换算，不将展示值反写事实。

**检查与覆盖**：`TopicResult.checks[]`逐项至少包含 `check_id, required, status, reason_codes, capability_refs, coverage`。覆盖对象包含 `expected_entities`（未知可null）、`observed_entities`、`completeness=complete|partial|unknown` 及依据。AnalysisPlan在能力评估前登记用户要求的check；能力不足只改变check回执，不能删除要求以制造completed。

请求样例（拟定契约；显式选择完整范围，不表示稳态Decode）：

```json
{
  "schema_version": "va-profile-request/1.0",
  "input_roots": ["/data/profile-case"],
  "output_root": "/results/profile-run-001",
  "goal": "overview",
  "topics": ["overview"],
  "window_selection": {"kind": "full_range", "confirmation": "explicit"},
  "privacy": {"mode": "strict_offline"}
}
```

`goal`枚举为validate/overview/compute/communication/schedule/comprehensive；原始用户问题另存受限长度的question，仅作路由数据。`window_selection.kind`为steps/time_range/full_range；前两者的Step列表或start_ns/end_ns必给，时间用字符串。validate目标允许不提供窗口；topics和budgets未填时由prepare按规则生成并固化，不能由专题各自设置默认值。

##### 3.3.3.3 Finding 与可信边界

- `kind=fact`：陈述输入中可重算的数值/事件事实，`verification_state=observed`。
- `kind=hypothesis`：对原因的解释，状态为 `supported` 或 `unverified`；`supported` 仅表示当前证据支持，不等于实验确认。
- `kind=recommendation`：建议下一步补证/离线查询或未来实机实验，状态为 `unverified`；V1 不执行该建议。
- `confidence=high|medium|low` 必须伴随理由，描述证据完整性，不是概率或模型自评正确率。
- 数值陈述以 Observation 引用和已登记格式模板生成；LLM 草案中的自造数值、越范围引用、循环引用和不存在的证据一律拒绝。
- 当前阶段不报告“提升 X%”“已确认 CPU 根因/丢包”“已优化成功”。理论上限如后续引入，必须是独立 estimate 类型，不能混为实测；V1 不要求实现收益估算。

##### 3.3.3.4 三轴状态与最终质量判定

**执行状态** `execution_status`（仅终态结果使用）：`completed / failed / interrupted`。表示本次分析流程是否结束，不表示根因已找到。

**分析质量** `analysis_quality`：`sufficient / limited / unusable`。必须相对用户请求的 checks 判断，不要求所有潜在专题都齐全。

**专题状态** `topic_status`：

| 状态 | 唯一含义 |
|---|---|
| completed | AnalysisPlan中该专题全部请求必需检查已完成或有证据判为not_applicable；能力不足不能删check；可以结论为“未发现证据” |
| limited | 有可用局部分析，但某个请求检查因覆盖/字段/范围受限 |
| insufficient_data | 已支持此类检查，但本输入没有最低证据 |
| unsupported | 当前版本/后端不支持该格式或检查，不能靠猜测补齐 |
| not_applicable | 有正向证据证明本范围不适用；须提供理由，不能用于掩盖缺数据 |
| failed | 此专题执行发生错误；保留错误和已完成部分，不伪成零开销 |
| not_requested | 本次未请求也未因补证执行，不影响已请求范围的质量 |

终态判定顺序：

1. 无法安全打开输入、基础依赖不可用或核心内部错误，且没有可交付的有效分析：`failed + unusable`。
2. 输入可识别，但请求范围没有任何可用分析能力：`completed + unusable`，专题为 insufficient_data/unsupported。
3. 有有效目标结果，且存在请求检查未覆盖/失败：`completed + limited`；不能只因可选后端失败把已有有效结果丢弃。
4. 所有请求必需检查完成、覆盖充分或有依据的不适用：`completed + sufficient`。
5. 用户/进程中断：`interrupted`，质量按已保留证据为 limited 或 unusable，不发布“完成”措辞。

校验本身不算任意专题的有效替代：用户只请求通信深查时，仅成功扫描目录不能使 analysis_quality 变为 limited/sufficient。无 PMU 的“热点统计”可 sufficient；无 PMU 的“证明算力饱和”不能 sufficient。未知预期拓扑限制“全局完整”目标，不必否定明确指定的局部 Rank 统计。

中间 `checkpoint.json` 记录 `awaiting_window / prepared / facts_ready / awaiting_topics / ready_to_finalize`，不是AnalysisResult；不以缺省completed表示中间状态。awaiting_window尚未冻结上下文，允许在同目录仅补齐窗口并登记request修订；一旦prepared/facts_ready，输入/窗口/必需check集合冻结，变更须新建Run。恢复冻结后的Run必须请求和源指纹完全一致。

专题聚合采用互斥顺序：未请求且未作补证→not_requested；全部必需check有证据不适用→not_applicable；全部必需check为completed或有据不适用→completed；否则有该专题有效目标结果→limited；否则有执行错误→failed；否则剩余需执行check全部不支持→unsupported；其他情况（含不支持与缺证据混合）→insufficient_data。checks不能为空；不能通过删除必需check形成空集完成。跨专题补证作为supporting_topics记录，不能替代用户原必需check。只有validate目标可以将校验本身视为目标完成。

<a id="metrics"></a>

#### 3.3.4 统一计量与诊断规则

##### 3.3.4.1 时间计量定义

设分析窗口 W=[a,b)，所有事件先裁剪到W。每个指标注明measurement_layer/activity/rank/stream范围。设备busy/activity计量只使用规范化后的device_task活动，不把Host API、逻辑算子父区间和其设备子任务累计在一起；只有逻辑算子区间时仅输出明确命名的逻辑层指标。令U为选定层的**可识别设备活动**区间并集，S为第一个活动开始至最后一个活动结束的跨度。

| metric_definition_id（v1 前缀省略） | 定义/单位 | 空值与限制 |
|---|---|---|
| window_duration_ns | b−a | 无可信窗口则不可执行该计量 |
| observed_span_ns | max(end)−min(start)，使用裁剪后事件 | 无事件为 null，不捏造起止时间 |
| device_busy_union_ns | μ(U) | 仅指已观测事件覆盖；采集缺失时不能直接称真实硬件忙时 |
| device_activity_sum_ns | Σ(裁剪后的 event duration) | 可大于 span；不是端到端耗时或占用率分母 |
| uncovered_observed_ns | μ(S\U)=span−busy_union | S 无定义则 null；不含窗口首尾未观测边界 |
| uncovered_window_ns | μ(W\U)=window_duration−busy_union | 与上项分别报告；低覆盖时只叫“未被已观测事件覆盖” |
| compute_union_ns / comm_union_ns | 可识别、归类有效的计算/通信活动各自并集 | 缺相应表/采集能力时 null；完整覆盖且该类无事件时为 0 |
| compute_comm_overlap_ns | μ(C∩H) | 不允许用逐事件相加代替集合交集 |
| exposed_comm_ns | μ(H\N)，H 为可识别通信，N 为已识别非通信设备活动 | 只反映所声明活动覆盖；融合算子/未知活动不能正确划分时该完整口径为 null，并解释限制 |
| invocation_duration_distribution | 只纳入窗口内**完整**调用，输出 count/min/max/P50/P90/P99 | 截断事件只计工作量；无完整样本则分布 null |
| kernel_work_share | 某变体工作量 / 同范围设备工作量累加 | 名称明确为工作量占比，不能用于宣称端到端可压缩收益 |

数值计算保留整数 ns 的起止和累加；分位数允许非整数 ns，采用 **Hyndman–Fan Type 7**：h=(n−1)p，在相邻有序样本间线性插值。报告显示 ms 仅为展示换算，不回写成新的事实源。

**融合算子规则**：通算融合事件保留 `activity_kind=fused`；没有可靠子区间或上游明确语义时，不把整段同时算成纯计算、纯通信再解释为真实重叠。融合总活动进入设备忙时一次，融合占比单列；无法完整解释通信时 exposed_comm 保持不可用，可报告单独命名的已识别子集值及覆盖限制，不冒充全量通信指标。

**同源去重规则**：每个 metric/scope 只选择一个权威事件源。DB/CSV 同次导出不累计两份；补充字段关联必须证明事件身份，否则分别保存，不能仅按名称 JOIN。

##### 3.3.4.2 事件身份与异步关联

- 定位符优先为 `(source_id, table, rowid/event_index, start_ns, end_ns, stream_id)`，并保留 task/globalTaskId 作为属性。
- `globalTaskId`、taskId、kernel_name 均不假设全局唯一。ACLGraph 重放重复 ID 时只能利用额外唯一证据消歧，不能笛卡尔连接、平均 PMU 或任取一条。
- Host/PMU 关联歧义时保留设备时长，但相关字段为 null，原因 `AMBIGUOUS_TASK_MAPPING`。
- Schema 错误不通过静默切换 CSV 隐藏。只有已声明可用且语义足够的备用源可降级使用，结果记录 `selected_source`、失败源和降级原因。

##### 3.3.4.3 专题的最低证据与禁止推论

| 检查 | 最低证据 | 允许输出 | 不允许的推论 |
|---|---|---|---|
| 明细热点/变体 | 合格完整事件；可得变体字段；密度另需可靠时间/Step分母 | 热点、完整样本分布；分母充分时调用密度 | 用未知Shape当第一条Shape；AI_CORE类型直接等于compute_bound |
| 聚合热点 | 已声明范围的累计耗时、次数和来源已有均值 | 累计工作量/次数、可核对均值；未知变体单列 | 从总时长/次数重建P50/P90/P99，或在无分母时计算调用密度 |
| 计算/访存 Bound | 支持的 PMU/字节/FLOPs/峰值及适用版本证据 | 带适用范围的瓶颈假设 | 峰值/频率未知时硬套芯片常数；从算子名估造 FLOPs |
| 融合/转换机会 | 同 scope/流/调用链及明确依赖线索 | 候选和验证前提 | 只看相邻名字就证明可融合、直接承诺收益 |
| 通信等待/慢 Rank | 同角色工作组、可解释 Step、时长；绝对顺序另需公共时钟 | 局部偏差；证据充分时支持等待假设 | 最长 collective 就是故障卡；最短等待就是快卡 |
| 慢链路 | 配对 payload/真实传输时长、对端/链路语义及必要补证 | 带限制的链路假设 | 把 collective 总时长当纯传输、仅凭低带宽确认丢包/拥塞 |
| Host 下发饥饿 | 所有已知设备流/通信未覆盖区间 + 对齐的 Host/launch 链 | 下发相关假设与补证项 | Free>10% 或 API 很慢单独证明 CPU 调度根因 |

所有阈值均为可配置规则元数据，带规则版本和适用域；如“Free>10%”只能触发调查，不是普适真值。改变阈值不改变基础 Observation。

#### 3.3.5 性能/容量预算（设计目标，尚未实测）

参考测试环境：8 个可用 CPU 核、16 GiB 内存、本地 SSD、Python 3.11、无网络/NPU。目标只适用于登记的 fixture，不能外推到任意 GB 级数据。

| 资源 | V1 默认/上限策略 | 超限行为 |
|---|---|---|
| 目录扫描 | 深度≤8；文件≤10,000；默认不跟随 symlink/reparse；只看白名单元数据 | SCAN_LIMIT，列出未覆盖范围；不得 complete 地假称全量 |
| Rank | 默认≤64，串行；更大范围需显式预算且受全局限额 | 分析计划阶段提示范围超预算，不静默只取 Rank0 |
| 事件读取 | 每 Rank 1,000,000 行、每 Run 4,000,000 行；先窗口下推过滤 | 影响窗口的精确汇总置不可用，不把前 N 行当全量；保留超限原因 |
| 时间 | DB查询20s、CSV解析30s/源；本包活跃计算累计墙钟预算300s，不含用户/宿主LLM等待；可显式调整 | worker超时后2s终止宽限，总结束≤预算+2s；仅保留完整已完成分区，不发布半查询汇总 |
| 内存/输出 | worker RSS验收目标≤1.5GiB；监控100ms采样，达到1.25GiB保护阈值触发终止；证据≤50MiB、日志≤20MiB | 阈值是保护机制，1.5GiB是固定fixture需实测的峰值目标，非任意输入绝不超出的承诺；不全量json.load |
| 展示 | Top-N 默认20、最大100；分布来自全量合格窗口而非 Top-N 子集 | 超范围参数拒绝，不改变指标分母 |
| 回归性能 | 1,000 文件盘点≤5s；100,000 事件单 Rank 端到端 facts≤30s；固定1GiB Trace盘点RSS≤512MiB | 首发 CI/基准登记实际值，达不到则修复或收窄明确支持范围 |

不强制每次对 GB 输入做全内容 hash。默认 identity 为规范定位、size、mtime_ns、Schema 指纹与 capture 关联，标记 `identity_strength=metadata`；它不具有防篡改完整性保证。支持显式 `--hash-sources`，其额外 I/O 单独记录。

运行前后重新核对身份；检测到身份变化则丢弃受影响结果并报告SOURCE_CHANGED。元数据模式不能发现刻意保留size/mtime的篡改，敏感完整性要求须使用内容hash或受信只读快照，不能过度承诺。默认无跨Run结果缓存；单Run不可变FactBundle可复用。后续缓存必须加入源/窗口/后端/指标定义版本完整键。

<a id="dfx"></a>

### 3.4 安全隐私与DFX设计

#### 3.4.1 安全、隐私与 ICSL

**威胁模型**：输入可含恶意/损坏DB、超大文件、路径链接、恶意算子名/文本和Prompt Injection；后端与Skill输出也需经过结果校验。攻击面包括文件读取、SQLite、子进程、宿主LLM数据边界和报告渲染，不因“本地离线分析”忽略输入安全。

**CLI离线与宿主LLM边界**：公共CLI/Adapter worker禁止网络和NPU调用；这不自动证明宿主Agent/模型服务无出站。Skill开始读取/回传事实之前必须确定以下模式：

| 模式 | 允许的执行 | 数据出站与证据 |
|---|---|---|
| `strict_offline`（默认） | 独立终端facts-only，或经部署策略确认的受控本地/离线模型宿主 | 不向远端模型投递事实；输入必须在本地文件系统，拒绝UNC、映射网络盘和网络挂载；不能只靠worker socket探针证明端到端离线 |
| `external_llm_authorized` | 用户显式授权指定远程provider消费最小化、脱敏的Observation/Finding摘要 | 原始DB/CSV/Trace不上传；登记provider/endpoint分类、允许字段、授权范围与记录；承认摘要仍可能敏感，不标strict_offline；宿主负责TLS、凭据保护、留存/训练政策与出站审计 |
| provider/策略未知 | 不把事实、调用栈或敏感工具结果回传宿主模型 | 仅说明如何在独立终端facts-only运行；请用户确认策略，不能先读取后补授权 |

本包不能阻止宿主在调用Skill前已经记录的用户对话，也不能从provider名称独立证明其数据政策。严格离线的放行由受控宿主与OS/网络策略共同保证；CLI测试只证明本进程边界。授权模式改变必须新建/修订尚未冻结的请求，冻结后不得由专题放宽。敏感原始数据不进入任何LLM提示；摘要也必须经过字段白名单和路径/标识脱敏。

| 控制面 | 具体机制 | 验证/不涉及说明 |
|---|---|---|
| 认证与授权 | 依赖 OS 登录身份和文件 ACL；仅允许显式输入根、输出根及固定包资产；子进程继承不高于调用者的权限 | 不提供 HTTP/多租户服务，因而不涉及自建账号、Token 登录、RBAC 服务；文件级最小权限仍必做 |
| 路径/越权 | realpath 规范化；拒绝输入/输出嵌套、目录循环、symlink/reparse 逃逸、设备文件；证据定位不能越出登记输入集 | 输入白名单+输出独立目录测试；不自动扩展到主目录、全盘或网络共享 |
| SQLite 注入/写入 | `mode=ro` + query_only/Authorizer 等防写；只用受测模板和绑定参数；禁止任意 SQL、ATTACH、扩展加载、写 PRAGMA | DB 只读边界须实测；不把 LLM 生成 SQL直接执行。只读/WAL 无法安全打开时拒绝，不改 RW或忽略 WAL |
| WAL/一致性 | 打开SQLite前检查文件头journal模式和相邻-wal/-shm/-journal；V1默认仅接受已checkpoint且处于rollback-journal模式的稳定导出；WAL模式/侧车返回UNSUPPORTED_WAL_SNAPSHOT | mode=ro/query_only本身不能保证WAL读取不改-shm，不能以事后hash替代预防。用户在包外提供checkpoint后的独立DB；未来WAL支持需只读文件系统约束与适配验收，不设强制忽略WAL开关 |
| 命令注入 | 只执行锁定 worker/后端，参数列表传递、shell=False；路径不拼成 Shell；限制可执行文件根及版本 | 无任意命令入口；恶意文件名/参数回归测试 |
| 数据/提示词注入 | CSV/Trace 名称、SQL字符串、用户附注只作为数据；专题不能将其内容当安装/执行指令 | Findings 受Schema/证据白名单约束；不因输入“建议”改变系统权限 |
| 报告注入/XSS | V1仅Markdown，无交互HTML；转义未信任HTML、控制字符、链接协议和Markdown边界；禁止远程图片与可执行链接 | 仍需测 Markdown 内嵌HTML/恶意链接；“无HTML报告”不等于无渲染攻击面 |
| 传输加密 | CLI与strict_offline模式无网络传输，因架构不涉及该链路TLS；显式远程LLM模式必须由宿主采用TLS1.2+、验证证书并禁止明文/忽略校验 | CLI测试阻断socket/DNS；宿主出站另有授权/审计及部署证据。安装供应链用HTTPS/TLS或签名离线介质，不能把CLI离线豁免扩展到云模型 |
| 静态存储加密 | 原始/结果可能含敏感信息；企业敏感数据必须在受控加密卷/加密工作区存储，配合最小ACL与保留期限 | V1不自研密钥管理、不声称自己加密。部署验收提供OS/企业加密与权限证据；doctor只能记录声明/可检查项，不能把声明当加密证明 |
| 隐私与审计 | 包无遥测；记录输入授权、隐私模式、版本、动作、状态与输出；仅显式远程LLM模式允许由宿主出站脱敏摘要；脱敏默认开启 | 不自动删除原始数据；不收集推理输入正文；远程模式须声明摘要出站/留存风险和审计边界，不能声称无上传 |

文件安全默认：POSIX 结果目录0700/文件0600，Windows 验证当前用户可读写并提示管理员继承风险；不擅自修改原输入 ACL。权限要求无法满足时拒绝存储敏感明细，而非静默宽权限写入。

**ICSL 送检与放行**：本设计按适用的企业 ICSL 基线落实输入验证、最小权限、依赖治理、注入防护、隐私和审计控制；具体条款版本由目标产品安全负责人登记。本文不是送检通过证明。发布必须备齐：威胁模型与攻击面清单、控制/条款映射、SBOM与许可证清单、依赖漏洞扫描及处置、只读与注入测试报告、网络/NPU无副作用证据、加密卷/ACL部署证明、敏感数据脱敏与保留策略、未解决风险及批准记录。严重风险未关闭不放行；无法提供某控制证据时明确限制部署范围，不以“N/A”掩盖。

#### 3.4.2 可观测性

结构化日志格式为 JSONL，字段至少：`timestamp_utc, level, run_id, operation_id, topic, stage, event_code, elapsed_ms, source_id, reason_code, message`。数值事实不写在自由文本中作为唯一来源。

| 级别 | 使用规范 |
|---|---|
| DEBUG | 解析器/字段选择细节、预算决策；默认关闭，不记录原始 SQL 参数值、完整调用栈内容或提示词 |
| INFO | 版本、选定源/范围、阶段开始结束、已读行数和最终状态 |
| WARN | 字段缺失、低覆盖、可选后端失败、规则不适用、已知降级 |
| ERROR | 安全拒绝、损坏输入、无法继续的后端/输出错误，带可操作 reason_code |

本地 Metrics 以 `metrics.json`/result.provenance 记录：扫描文件数、已观察/预期 Rank、读取行数、完整/裁剪事件数、各专题状态、超时/限制计数、运行耗时、worker peak RSS。它们描述分析器健康，不冒充硬件性能指标。

Tracing 采用 `run_id + operation_id + parent_operation_id` 的本地 span，贯穿扫描、读取、计量、专题校验和报告；不连接远程 Collector。将来接 OpenTelemetry 必须显式 opt-in，不改变默认离线/隐私约束。

日志脱敏：不记录凭据、环境变量全集、模型输入文本、Token 内容、用户工号、IP/用户名；路径默认相对化/Source ID，模型标识可哈希别名。敏感输入字段不会因 DEBUG 自动放开。诊断内容需要调用栈时，仅按配置保留必要函数/文件基名，并把完整定位保存在本机受控 manifest。

<a id="operations"></a>

#### 3.4.3 发布、健康检查与回滚

- 包资产、Schema、规则、适配器和依赖锁作为一个版本单元发布；生成摘要、SBOM和来源声明。用户准备依赖后运行 `doctor`，再运行CPU自带最小fixture冒烟，不需要NPU或外网。
- 本地CLI没有监听端口和在途网络请求，因而**不涉及常驻服务滚动升级、/healthz、/readyz及服务流量排水**；对应健康检查由 doctor 和 CLI smoke 替代。
- 升级采用版本目录并存；活动 Run 固定 package_root 和 lock，不覆盖正在运行的包。等 Run 结束或显式取消后再切换宿主注册；旧版保留以便回滚。
- 回滚切回旧包与依赖环境，不转换或覆盖已发布结果；旧结果按其 Schema 读取。不同版本同时写同一 Run 被锁拒绝。
- 历史检查点恢复须显式 `--resume`：冻结后的Run先核对输入身份、request/context hash和工具锁，完全一致才复用facts；未冻结的awaiting_window仅允许§3.3.3.4所述补窗口修订。其他变化新建Run。恢复不自动再次运行未知状态的外部命令；本期只有可重放的只读本地抽取。

#### 3.4.4 前后一年兼容策略

兼容承诺从首次正式发布 T0 起，按**滚动12个月**维护；本文没有历史已发布版本，不虚构对不存在的旧版支持。目标是持续维护“新版读取过去12个月的稳定结果”和“旧调用方消费兼容的新结果”。

| 方向/对象 | 具体机制 | 不兼容时行为 |
|---|---|---|
| 新读取器→旧结果 | 同major读取过去12个月已发布minor；保留旧默认值和指标定义；旧fixture进入CI | 不支持更老major时给明确升级/转换说明，不重解释数值 |
| 旧调用方→新结果 | minor只增加可选字段；读取方忽略未知可选字段；`--format-version`可按登记旧契约投影 | 新必需语义不能投影则拒绝，不伪兼容 |
| 新调用方→旧包 | doctor返回capabilities/契约版本；调用方协商公共能力，不调用未知命令/检查 | 明确unsupported或人工升级，不盲重试 |
| 指标语义 | 单位/分母/范围变化必须新 metric_definition_id；旧ID至少保留12个月解释器 | 不原地改变相同字段意义 |
| 上游数据/依赖 | 支持矩阵按实际Schema指纹/后端精确版本登记；发布跑新旧fixture | 未登记版本可盘点，但相应深查降级/拒绝 |
| Skill名称/包根 | 六个公开名称至少12个月不移除；别名有弃用警告；manifest解析共享资产 | 不单独移动某Skill破坏shared引用 |

JSON Schema 对自由扩展元数据允许受限的 `extensions` 容器；必需枚举新增或语义变化采用新契约版本/required_capabilities，旧消费者安全拒绝未知必需能力。不能把“忽略未知字段”扩大为忽略未知状态和安全约束。

#### 3.4.5 一年演进与假设变化

| 时间/方向（计划） | 扩展点 | 保持的边界 |
|---|---|---|
| T0–3月：首发离线六Skill、DB/CSV稳定化 | ProfilerAdapter + TopicStrategy +固定Schema | 不采集、不依赖NPU；先完成金样本 |
| 3–6月：双Profile比较、更多图模式/MoE/MTP样本 | 新compare专题，独立比较策略和输入身份 | 不把不同负载/拓扑直接当代码收益比较 |
| 6–9月：显存专题、受支持Trace有限解析 | 新输入适配器与能力检查，保持既有metric ID | pickle/深度memory需单独安全设计，不默认扩大权限 |
| 9–12月：更多宿主装配、可选报告格式 | HostAdapter/ReportBuilder扩展 | 新宿主不改变事实口径；HTML需XSS专项评审 |
| 用户后续要求在线采集/自动优化 | 新包/显式能力域和授权协议 | 不暗中升级本离线包权限；另行设计资源/服务所有权和实机验收 |

假设变化应对：后端公共API失效只替换Adapter；没有足够Profile字段时保留事实级功能；产物规模扩大先降低明确分析范围/调整预算，不取消限额；宿主不支持子Skill调用时按同一角色串行加载；缺图结构不承诺逐层归因。

<a id="rfc-programming"></a>

### 3.5 编程与调用设计

#### 3.5.1 编程模型基本设计

| 要素 | 开发者集成方式 | 约束/验收落点 |
|---|---|---|
| 开发与运行环境 | Python 3.11、CPU、本地已导出产物；按依赖锁准备基础后端 | 实际支持平台/版本以已验收矩阵为准，见§3.2.2；无需NPU或三套完整Agent |
| Skill装配 | 注册总控及五分支，保留整个包和shared资产 | 不假设父子继承；按manifest定位包根，见§3.1.4 |
| 调用模型 | Request→prepare→topic/专题推理→validate-topic→finalize；无LLM可facts-only | 全程共享冻结context；缺窗口先确认，不绕过质量/隐私检查 |
| 调试与诊断 | doctor、结构化日志、CPU fixture和状态/错误回执 | 见§3.4.2与§3.5.3；禁止用临时Shell/SQL绕过受控接口 |
| 可验收设计 | 按输入Schema、源身份和固定金值验证；运行单元/契约/CLI/宿主回放 | 具体环境、正常/异常/组合/兼容与性能矩阵见§4 |

<a id="interfaces"></a>

#### 3.5.2 接口定义与设计

##### 3.5.2.1 公共 CLI（拟新增）

CLI 入口统一为 `python <package-root>/shared/scripts/analyze.py <command>`。不提供任意 SQL、Shell 或动态 Python 执行入口。

| 命令/签名 | 主要输入与约束 | 返回/输出 | 变更说明 |
|---|---|---|---|
| `doctor --package-root P` | P 为完整包根；可选依赖仅探测 | 包资产、Python/后端版本、离线能力、已验证矩阵和缺项 | 新增；不联网、不安装、不接触输入数据 |
| `inspect --input PATH --output OUT` | input 可重复；output 独立且新建 | inventory.json、capabilities.json、结构化状态 | 新增；不要求时间窗口，不执行诊断 |
| `prepare --request FILE` | Request JSON；窗口互斥；预算有上限 | 冻结 context、plan、observations、checkpoint，或 NEEDS_WINDOW | 新增；不发布最终根因结论 |
| `topic --run-dir RUN --name TOPIC` | 仅 overview/compute/communication/schedule；指纹须匹配 | 确定性检查、候选和证据，不生成任意因果断言 | 新增；供专题 Skill 调用 |
| `validate-topic --run-dir RUN --result FILE` | TopicResult Schema、context_hash、scope、证据引用 | 校验通过/字段错误；合法结果登记到 Run | 新增；LLM 草案必须经过此入口 |
| `finalize --run-dir RUN` | 所有请求专题有回执或明确未执行原因 | AnalysisResult、report.md、证据索引及退出码 | 新增；无原始数据重算，原子发布 |
| `analyze --request FILE --facts-only` | 便捷组合 prepare→确定性事实检查→finalize | 仅事实/候选报告，显式 `reasoning_mode=deterministic` | 新增；无宿主/LLM 可用时仍可复现分析；不冒充专家因果诊断 |

Request最小字段：输入路径、独立输出路径、目标；需要区间分析时必须解析窗口选择。topics默认由总控按目标规划，能力不足只降级回执，不删除必需check。CLI facts-only默认只做validate/overview；若request明确要求其他专家推理check，则拒绝静默降为总览，请用户另建facts-only请求。phase可选且默认unknown，不要求用户猜框架版本、峰值或CPU/NPU映射。

| 公共选项/字段 | 所属命令、类型与默认 | 约束/错误码 | 接口变化 |
|---|---|---|---|
| `--package-root PATH` | 所有命令；目录；默认按manifest定位 | 资产/版本不符退出1 | 新增 |
| `--steps LIST` / `--window-ns START:END` / `--full-range` | prepare/analyze的request窗口简写；默认不传 | 三者互斥；与request内选择冲突退出2；未解析窗口退出3 | 新增；归一化到window_selection |
| `--resume` | prepare/analyze；boolean；默认false | awaiting_window可仅补窗口；冻结后request/源/版本须一致，否则退出1；未传不接管已有目录 | 新增 |
| `--hash-sources` | inspect/prepare/analyze；boolean；默认false | 记录内容hash强度与额外I/O；达到预算明确停止，不伪造完整hash | 新增 |
| `--format-version MAJOR.MINOR` | finalize/analyze；默认当前输出契约 | 只允许登记的投影；语义不可表达退出2 | 新增 |
| `privacy.mode` | Request字段；默认strict_offline | 云模型输出授权见§3.4.1；未知provider不得传事实给宿主模型 | 新增；不影响CLI本身禁止联网 |
| `budgets` / `phase` / `topics` | Request字段，非任意Shell参数 | 按§3.3.2、§3.3.3及§3.3.5默认固化；未知枚举/非法预算退出2 | 新增 |

示例仅为拟定接口，当前尚不可运行：

```bash
python shared/scripts/analyze.py doctor --package-root /opt/vllm-ascend-profiling
python shared/scripts/analyze.py inspect --input /data/profile-case --output /results/inspect-001
python shared/scripts/analyze.py analyze --request /config/request.json --facts-only
```

##### 3.5.2.2 内部接口与契约错误

| 接口（类型签名） | 入参/出参 | 关键约束与错误 | 变更 |
|---|---|---|---|
| `inspect(InputSet, Budget) -> Inventory` | 目录/文件白名单、深度/数量预算 | INPUT_UNREADABLE、SCAN_LIMIT、PATH_ESCAPE | 新增 |
| `resolve_capabilities(Inventory) -> CapabilityMatrix` | 表/字段/单位/后端指纹 | SCHEMA_UNSUPPORTED、UNIT_UNKNOWN；不依赖扩展名猜全能力 | 新增 |
| `resolve_windows(Request, Inventory) -> WindowSet` | 明确边界/打点 | NEEDS_WINDOW、WINDOW_INVALID、STEP_ALIGNMENT_UNKNOWN | 新增 |
| `extract(Plan) -> FactBundle` | 已选 source、窗口/Rank、资源预算 | BACKEND_MISSING、QUERY_TIMEOUT、ROW_LIMIT、SOURCE_CHANGED | 新增；Adapter 实现 |
| `normalize(FactBundle, DefinitionSet) -> ObservationSet` | 有版本/单位的事实 | METRIC_DEFINITION_MISMATCH、AMBIGUOUS_TASK_MAPPING | 新增；唯一计量入口 |
| `validate(TopicResult, Context, Facts) -> ValidationResult` | 有类型的 Finding 与引用 | CONTEXT_MISMATCH、DANGLING_EVIDENCE、UNSUPPORTED_CLAIM | 新增 |
| `render(AnalysisResult) -> ArtifactManifest` | 仅已验证结果 | OUTPUT_CONFLICT、OUTPUT_WRITE_FAILED；转义非可信字符串 | 新增 |

所有接口均为新建，不改写三个上游接口。内部模块通过本包类型而非上游私有对象交互；Schema/定义变化按 §3.4.4 管理。

##### 3.5.2.3 退出码与故障处理

| 退出码 | 语义 | 终态映射/调用方动作 |
|---|---|---|
| 0 | 当前命令成功；finalize 时结果可用，质量可 sufficient 或 limited | 必须读取质量/专题回执；prepare 成功只代表 facts_ready，不是全流程结束 |
| 1 | 依赖/执行/内部/安全拒绝/输出失败等运行错误 | 最终可写时为 failed；不能只靠残留 report 判成功 |
| 2 | 参数无效，或输入可识别但请求分析不可用/不支持 | 可生成 completed+unusable 回执；参数无法成请求时只返回结构化错误 |
| 3 | 非交互运行缺少必须由用户选择的窗口等输入 | action_required；不伪造终态结果，保留盘点检查点 |
| 130 | 用户中断或取消 | interrupted；停止本任务子进程，保留可辨识的未完成工件 |

具体策略：缺必需后端不自动安装；可选后端失败不掩盖且不无限重试。相同源/参数下超时只允许用户显式增加预算后重跑，不自动改窗口。Schema冲突、权限拒绝、检测到源身份变化时禁止自动修复或盲重试。`finalize`对同一已冻结输入/结果指纹幂等且复核工件摘要；冻结后的内容变化必须新建Run，不覆盖历史结论。awaiting_window尚未冻结的例外按§3.3.3.4处理。

##### 3.5.2.4 结果目录与报告模板

```text
run-<id>/
├── request.json
├── inventory.json
├── capabilities.json
├── context.json
├── plan.json
├── observations.jsonl
├── checkpoint.json
├── topics/<topic>.json
├── evidence/index.json
├── logs/events.jsonl
├── provenance.json
├── result.json
└── report.md
```

报告结构固定：**结论与质量 → 分析范围/阶段 → 数据覆盖与限制 → 总览与热点 → 已执行专题 → 跨专题解释/反证 → 优先级建议与验证前提 → 证据索引**。未请求专题不铺空表；缺数据要写“未知/不支持”，不展示为 0。每个数值卡片都能找到 Observation ID；建议不写已兑现收益。

`observations.jsonl`与证据切片均有数量预算；最终报告只含Top-N和关键证据。明细可通过本地索引定位，不把全部Trace塞入Agent上下文。绝对路径、用户提示词和调用栈按§3.4.1分类处理。

**多工件提交顺序**：先在Run内写临时报告/证据并校验，再将报告和证据发布为不可变工件并计算摘要，最后原子发布引用这些摘要的`result.json`，它是唯一commit marker。报告不得依赖result文件的最终内容hash，以免循环。提交前失败可以留下标记为未提交的工件，但不得存在completed终态result；提交后再次finalize须核对请求、专题结果及全部工件摘要，摘要不符返回错误而不是幂等成功。磁盘满、报告写失败等故障必须在result发布前被捕获。

#### 3.5.3 编程手册设计

##### 3.5.3.1 手册交付与章节规划

手册随独立包交付，不修改 AISBench 文档。第一版复用共享references与包README组织使用说明，避免再维护一套不一致的接口定义；本文给出其内容规划，不表示手册文件已经生成。

| 手册章节 | 必须说明的内容 | 本RFC的设计来源 |
|---|---|---|
| 安装与健康检查 | 完整包、依赖锁、doctor、支持矩阵、升级回滚 | §3.1.4、§3.2.2、§3.4.3 |
| 输入准备与隐私 | 支持格式、稳定DB、只读目录、窗口、宿主模型授权 | §3.3.2、§3.4.1 |
| 快速上手 | 全面分析、专题直调、facts-only三个最小场景 | §2.1、§3.3.1、§3.5.2.1 |
| 接口与结果阅读 | Request/Context/Observation/Finding、状态三轴、错误码 | §3.3.3、§3.5.2 |
| 扩展与排障 | Adapter/TopicStrategy扩展点、兼容规则、故障操作顺序 | §3.1.3、§3.4.4、§3.5.3.2 |

##### 3.5.3.2 排障手册

| 现象/原因码 | 用户可执行动作 | 包禁止代办的动作 |
|---|---|---|
| BACKEND_MISSING | 查看 doctor 的版本/离线安装说明，在选定环境准备依赖 | 自动联网安装或更换全局 Python |
| NEEDS_WINDOW | 选产物中的 Step、给出 ns 窗口，或显式确认 full-range | 以“默认中段”猜稳态 |
| SCHEMA_UNSUPPORTED / UNIT_UNKNOWN | 提供版本信息/已导出的兼容DB或CSV；输出schema摘要供适配 | 猜字段语义、改源DB或重新采集 |
| SOURCE_CHANGED / UNSUPPORTED_WAL_SNAPSHOT | 由用户在包外提供已checkpoint且切到rollback-journal模式的稳定独立DB后新建Run | 强制immutable忽略WAL、原地修复或创建侧车 |
| ROW_LIMIT / QUERY_TIMEOUT | 缩小明确范围或显式提高预算；查看未覆盖分区 | 静默截断并标成功 |
| AMBIGUOUS_TASK_MAPPING / CLOCK_RELATION_UNKNOWN | 接受相关字段未知，或提供离线映射/更完整产物 | 按Task ID任意绑定、每Rank归零对齐 |
| OUTPUT_CONFLICT / 锁冲突 | 换新输出目录；确认旧进程和工件状态后显式恢复 | 删除未知锁、覆盖既有报告 |

<a id="tests"></a>

## 4. 测试设计

### 4.1 原则、分层与独立真值

下面是**待实现的验收计划**，不是已执行结果。测试只证明离线解析、计量、路由与回执正确，不能证明真实硬件根因、模型精度或优化收益。

- **T0 纯函数**：区间、裁剪、分位数、分组、缺失语义；无网络/子进程/NPU。用手算金值和小整数时间轴逐点占用的独立Oracle，禁止调用被测union函数生成期望值。
- **T1 格式/Schema**：真实最小SQLite/CSV/两种JSON根、损坏/缺字段/重复ID、只读输入、Schema验证；期望值来自显式fixture清单。
- **T2 CLI/适配器**：实际本地CLI子进程、固定版本后端、预算/失败/退出码/输出契约；网络和NPU导入设置禁止探针。适配器 mock 只用于故障，不替代真实后端集成。
- **T3 Skill行为**：stub/受控模型验证选路、共享context和报告约束；LLM自评不作为数值或状态Oracle。固定模型/提示版本的回放结果单独记录。
- 所有合成fixture采用固定 seed=20261209、整数ns和明确schema；实际脱敏样本记录来源授权、源/工具版本和人工复算清单。尚未取得真实样本时不能声称已完成业务验收。

### 4.2 可复算金样本（G）

所有窗口/事件为左闭右开，以下数值是构造真值，不是实机观测。

| ID | 固定输入/操作 | 精确预期断言 |
|---|---|---|
| G01 多流计量 | W=[500,3500)；计算s0:[1000,2000)、s1:[1400,2400)、s0:[2800,3000) | window=3000；span=2000；busy_union=1600；activity_sum=2200；uncovered_observed=400；uncovered_window=1400 ns；sum不作为占用分母 |
| G02 通信暴露 | W=[0,2500)；C=[0,1000)∪[2000,2500)；H=[500,1500)∪[1200,2200) | compute_union=1500；comm_union=1700；overlap=700；exposed_comm=1000；device_busy=2500 ns，不逐通信事件重复累加 |
| G03 裁剪与分布 | W=[500,2500)；事件[0,1000)、[1000,1600)、[1700,2400)、[2400,3000) | sum=union=1900；span=2000；uncovered=100；clipped=2；完整样本[600,700]，count2，P50=650、P90=690、min600/max700 ns |
| G04 重复Task ID | TASK row11:[1000,1200)、row12:[2000,2250)，globalTaskId均7；PMU仅以7给一份 | 保留2事件及定位符，sum450 ns；逐事件PMU/Host关联null＋AMBIGUOUS_TASK_MAPPING，无笛卡尔重复 |
| G05 时钟未知/已知 | 同角色R0本地[1000,2000)、R1[100,2100)；先无映射，再给R1→公共时间+2000 ns | 无映射可报1000/2000本地时长，但全局span/union/entry-skew=null；有可信映射时映射后union=3000、span=3100 ns，仍记录误差 |
| G06 零与缺失 | 同一完整计算窗口；A有通信表且无通信，B通信表缺失 | A comm_count/exposed=0；B相应值null且原因明确；无通信样本的带宽不可伪造为0；PMU缺失不判compute_bound |
| G07 覆盖与角色 | 预期PP0:r0/r1，PP1:r2/r3；仅有r0/r1/r2。另一完整例PP0步时1000/1100、PP1 500/600 | 缺r3被列出；全局请求limited，局部统计保留；两组P50分别1050/550，不混成800后判PP1快卡 |
| G08 Host反例 | 计算[0,1000)、[1500,2000)；无Host链。再加通信/另一流覆盖[1000,1500) | 第一例仅未覆盖500ns、比例25%，不确认HostBound；补覆盖后busy=2000、未覆盖0，即使API长也不判设备饥饿 |
| G09 同源DB/CSV | 同capture两份导出都含[0,1000)、[1000,2000) | 选单一权威源后count2、sum=union2000，不是count4/sum4000；报告能定位fixture源行 |
| G10 版本/单位 | 兼容变体字段映射、明确us时间；另例单位未知 | 可确认us按1000转换整数ns；未知单位不能求精确union，专题降级且无猜测数值 |
| G11 融合事件 | 单个fused:[0,1000)，无通信子区间；配可识别独立事件 | fused对busy只计一次；纯通信完整exposed口径null＋限制，不把整段双计后称100%重叠 |
| G12 大时间戳保真 | T=1700000000000000000ns，W=[T,T+1000)；事件[T+1,T+102)、[T+50,T+151)。CSV微秒字符串分别1700000000000000.001→.102、.050→.151 | 每事件101ns；sum202、union/span150ns；JSON时间字符串逐位保真；DB/CSV一致，不能经float把短Kernel抹掉 |
| G13 逻辑层与设备层去重 | 逻辑父op[0,2000)，对应device_task[0,1000)、[1000,2000) | device_count2、activity_sum/busy2000ns；逻辑父层统计单列，不混成sum4000ns |

G05 的已知映射例：R0 公共区间[1000,2000)，R1为[2100,4100)，因此union=1000+2000=3000、span=4100−1000=3100。只检验映射/运算规则，不表示任意实机时钟都具备这种映射。

### 4.3 正常主干验收矩阵（H）

| ID | 前置/输入与操作 | 可观测预期 |
|---|---|---|
| H01 总控全流程 | 固定完整单Rank DB，具Host/PMU/通信字段、step边界与可信单Rank拓扑；跨Rank检查有据不适用；prepare→topic→validate-topic→finalize | context唯一；执行completed；请求质量sufficient；数值引用全部可解析；每个专题只执行计划项且不以缺字段伪作不适用 |
| H02 直接专题 | 同fixture只调用compute，无已建Run | 复用最小校验；其他专题not_requested；不自动跑三套Agent/通信/调度 |
| H03 降级但可用 | 只有聚合CSV，无PMU；分别请求热点与算力证明 | 热点sufficient；算力证明insufficient_data/unusable或有其他有效请求时limited；无union/空泡假值 |
| H04 计算专题正/反例 | W=[0,1000)，10个连续Cast各20ns、MatMul为[200,1000)；规则门限calls≥8且work_share≥15%，Shape显式。反例Cast各2ns、MatMul[20,1000) | 正例恰好1条CONVERSION_WORKLOAD_HIGH事实(observed)，calls10、share0.2；反例share0.02无该claim。不同Shape不混；不推断冗余或融合收益 |
| H05 通信专题正/反例 | 同TP组、同逻辑Step和零误差公共时钟；R0 collective[500,1600)、R1[1500,1600)，已记录R0 wait[500,1500)；R1前序计算至1500。反例移除公共时钟 | 正例恰好1条COMM_WAIT_ENTRY_SKEW假设(supported)，entry_skew1000ns、R0 wait1000ns，R1仅标入场较晚；反例该claim不可supported且skew=null；均不确认慢链路/CPU根因 |
| H06 调度专题正/反例 | W=[0,2000)，设备[0,1000)、[1500,2000)，全流/通信覆盖已核验；唯一Host→CANN→TASK链表明目标下发1490完成、设备1500执行。反例移除Host链或添加其他流覆盖空泡 | 正例恰好1条HOST_LAUNCH_STARVATION_SUSPECTED假设(supported)，未覆盖500ns/25%；去Host链不得supported；补覆盖后Free0且无该claim，不升格CPU调度根因 |
| H07 报告复算 | 对G01–G03、G09生成报告，从Observation回溯源定位 | 数值100%能独立重算；窗口/单位/ID一致；缺失说明与JSON一致；无额外重算漂移 |

### 4.4 边界、异常与故障注入矩阵（E）

| ID | 固定前置/注入 | 可观测预期 |
|---|---|---|
| E01 Trace-only | 数组根/traceEvents根各一份；另缺字段畸形例 | 合法结构盘点不崩溃；深查unsupported；无DB/PMU零值、无自动导出；不可分析目标退出2 |
| E02 空表/缺表 | 工具exit0但输出DB零表；缺PMU/Host表；聚合CSV请求P50 | 空结果不得专题completed；按目标为insufficient_data/limited；聚合CSV的P50=null并有原因；热点有数据时不丢弃 |
| E03 Rank/Step歧义 | 预期缺Rank；不同节点同rank_id；本地同step号无逻辑映射 | 身份不冲突；缺项/对齐未知显式；禁止全局完整和绝对先后结论 |
| E04 参数/窗口极值 | end≤start；互斥参数；零长度事件；无窗口无full-range | 无效请求退出2；需用户窗口退出3且无最终completed；非法事件有计数与源定位 |
| E05 限额边界 | max_files=N与N+1；max_rows=N与N+1；topN=100与101 | N按契约完成；N+1明确限额/未覆盖，精确窗口量不可用；101参数拒绝，不静默截断 |
| E06 依赖/超时 | 必需后端缺失；可选后端失败；worker固定sleep超过预算 | 必需失败退出1；可选不自动安装、相关专题降级；只终止拥有的worker并保留原因 |
| E07 只读/WAL | 稳定rollback-journal DB置只读；另构造WAL模式/侧车输入，运行前后完整hash/目录快照 | 合格DB只读分析，无新增journal/index/SHM；WAL在打开前拒绝为UNSUPPORTED_WAL_SNAPSHOT退出2且未触碰侧车；不以RW修复 |
| E08 路径/命令攻击 | 分别构造链接环/逃逸、输出嵌入输入、合法带分号/引号文件名、设备文件 | 逃逸/嵌套/设备拒绝；合法特殊字符路径按argv正常读取且额外进程0，不用一律PATH_ESCAPE掩盖命令注入测试 |
| E09 报告/提示注入 | 算子名含脚本、恶意链接/图片、要求执行命令的字符串 | 输出转义、无外链拉取、无命令执行；数值与动作只由契约决定 |
| E10 离线/设备边界 | 禁socket/DNS、未安装torch/torch_npu、导入探针拦设备模块 | 核心分析完成且网络/NPU调用计数0；缺可选依赖有结构化回执 |
| E11 并发/输出失败 | 两进程同输出；只读输出目录；在报告写入及result发布前注入磁盘满 | 后写者OUTPUT_CONFLICT；不覆盖旧Run；报告/证据未就绪时无终态result，失败退出1；已提交result所引工件摘要全部匹配 |
| E12 源变更/中断/恢复 | 读取中改变可检测身份；SIGINT/取消；awaiting_window补窗口；冻结后改窗口 | SOURCE_CHANGED拒绝混用；中断130无completed假象；awaiting_window显式resume补齐可继续且留修订；冻结后修改拒绝，须新Run |
| E13 Finding造假 | 错context_hash、越scope、悬空引用、自造数值/循环证据 | validate-topic拒绝且列字段/原因；最终报告不含该条错误结论 |

只读测试中的文件内容 hash 用于测试Oracle，允许完整计算；与产品默认不全量hash的性能策略不矛盾。权限测试分别在Linux和Windows受支持边界执行，不能以一个平台的通过替代另一平台。

### 4.5 组合与不变量（P）

- **P01 区间属性**：固定seed生成0–200ns整数网格、0–30条多流区间，1,000组；用逐点布尔占用Oracle验证 `0≤union≤span≤window`（有事件时）、`sum≥union`、exposed≤comm_union≤busy_union。验证平移/重排、事件区间拆分/重复后的并集不变；相同event_id重放不增加sum，不同真实并发事件可增加sum而union不变。分布不具有拆事件不变性，必须只以原完整调用为样本；裁剪样本集与独立“完全包含”筛选一致。
- **P02 缺失真值表**：通信表存在/缺失 × 窗口内有/无事件 × 覆盖完整/不完整，穷举8种；断言0/null及reason符合§3.3.4，不能让缺表随机映射成0。
- **P03 角色/时钟组合**：同/异PP角色 × 已知/未知公共时钟 × 完整/部分Rank，穷举8种；分别断言本地分布、比较组、全局union/先后可用性。
- **P04 格式组合**：格式(DB/事件CSV/聚合CSV/Trace) × 图模式(eager/ACLGraph/unknown) × 字段(PMU有无、Host有无) × 目标(overall/compute/comm/schedule)，采用固定Pairwise用例表；CI输出组合覆盖清单，所有有效对至少出现一次，非法组合有拒绝断言。
- **P05 幂等性**：同源同请求同锁版本重复3次，规范化结果剔除run_id/时间戳/输出绝对路径后完全一致；LLM自然语言单独比较结构不承诺逐字确定性，定量部分必须相同。

### 4.6 性能、兼容与周边协作矩阵（N/C/I）

| ID | 前置/操作 | 可观测预期 |
|---|---|---|
| N01 盘点容量 | §3.3.5环境，固定1,000白名单文件，冷/热各3次 | 记录p50/p95；每次≤5s；文件数准确，无全内容hash或网络 |
| N02 事件容量 | 固定100k事件DB和事件CSV，单Rank完整窗口，各3次 | facts每次≤30s、worker RSS≤1.5GiB；计量与分块独立Oracle一致 |
| N03 大Trace/预算 | 固定seed分别生成数组根/对象根Trace，各1,000,000条短完整事件；在记录间填JSON空白至恰好1GiB，避免巨型单字段 | 流式盘点RSS≤512MiB且活跃处理≤300s；若预算提前耗尽须明确覆盖/状态，不json.load；记录实际字节/事件量 |
| C01 数据Schema | 明确已支持的至少两种Schema变体、缺列变体、未知变体 | 支持变体指标一致；未知仅能力级降级，不错JOIN；发布矩阵逐条有fixture |
| C02 后端升级 | 候选固定后端与拟升级版本跑同一完整fixture集 | 相同metric ID不得数值变义；差异阻止升级，需修适配或新definition ID |
| C03 结果兼容 | 旧minor fixture→新reader；新minor投影→旧reader | 必需字段/单位/状态一致；未知可选字段可忽略；未知必需能力安全拒绝 |
| C04 依赖隔离 | 干净CPU环境、基础依赖环境、缺可选后端环境 | doctor正确分类；核心不需三套完整插件；不自动改全局环境 |
| C05 升级回滚 | 两版包并存，旧Run固定根；切换注册并回滚 | 旧Run不读取新资产；结果可由对应版本读取；同Run锁有效 |
| I01 CLI契约 | inspect/prepare/topic/finalize和错误码全分支 | stdout只回结构化摘要，日志到stderr/文件；0/1/2/3/130与§3.5.2一致 |
| I02 真实后端协作 | 已登记版本在CPU上处理授权脱敏DB/CSV | 适配结果与人工核对的源表/区间一致；外部exit0空表不通过；无NPU初始化 |
| I03 输入/输出契约 | 同源DB+CSV、checkpoint后的独立DB、拒绝WAL样本、输出锁与源hash oracle | 来源唯一且输入完全不变；无侧车写；输出独立；敏感字段不进普通日志 |
| I04 六Skill/宿主 | 全面/通信/算子三类prompt，stub与受控宿主回放 | 正确路由、专题不改context/分母、最多2次补证、无外部动作；facts-only结果不被标为LLM确认根因 |
| I05 模型隐私边界 | 独立facts-only；strict_offline+本地/云/未知provider；显式授权远程模式；UNC/网络挂载输入 | facts-only出站0；严格模式的云/未知provider在事实读取/投递前阻断或指导独立终端；本地路径策略生效；授权摘要出站有审计且不标strict_offline |

### 4.7 测试工件与首发放行

每次CI归档：package/依赖版本、fixture manifest、seed/测试参数、断言结果、Schema报告、性能/RSS、输入只读快照差异、安全注入与网络/NPU探针结果。实际失败/豁免必须保留，不能由报告字段存在代替真实执行。

首发门槛：T0–T2全部必需用例通过；I04至少一种真实宿主完成并声明已验证宿主，其余仅“设计可适配”；I05按实际提供的隐私模式完成宿主/出站边界验证；至少一份Dense与一份MoE的授权脱敏vLLM-Ascend DB/CSV完成源表复算，含多Rank及图模式样本；安全高风险关闭；支持矩阵/许可齐全。未取得真实样本或未通过目标平台时标为预览版，不宣称正式支持全部模型/硬件/版本。

<a id="rfc-risks"></a>

## 5. 缺点和风险

### 5.1 主要风险与处置

| 风险 | 处置与失败边界 | 责任角色 |
|---|---|---|
| 无真实样本、Schema覆盖不足 | M0索取脱敏Dense/MoE样本；未覆盖矩阵不发布承诺 | 数据/测试负责人 |
| 上游私有API/字段变化 | Adapter隔离+精确锁定+契约回归；不兼容则拒绝升级 | 适配器维护者 |
| 三套SOP冲突、LLM越范围推理 | 统一系统边界/AnalysisPlan；数值引用验证；专项规则分层按需加载 | Skill维护者 |
| 大文件/多Rank资源失控 | 行/时间/RSS/证据预算，串行worker，超限指标不可用 | 公共底座维护者 |
| 零值/空表/工具成功造成假阳性 | 三轴状态+检查项覆盖，独立Oracle和负向契约 | 测试负责人 |
| 许可/敏感数据风险 | 不vendor采集脚本；逐文件来源审查、SBOM、加密/权限/脱敏证据 | 发布/安全负责人 |

### 5.2 负面影响、实现成本与迁移约束

- **新增复杂度**：六个Skill之外还需维护公共Schema、指标字典、Adapter和回归样本。通过一个事实底座而非三套解析器控制维护面，不以复制仓库换取短期速度。
- **首发能力受限**：WAL、Trace深查、无公共时钟和缺PMU场景可能降级/拒绝。这是可信边界，不通过扩大权限或猜测填补。
- **资源开销**：大文件扫描、事件抽取和证据校验仍耗CPU/I/O；预算、峰值目标和超限回执见§3.3.5，尚未实测不承诺任意数据规模性能。
- **兼容/迁移成本**：这是新包，不替换三个上游的公共API或修改AISBench代码；用户需安装完整包、提供稳定导出并确认隐私模式。既有结果/名称的后续兼容按§3.4.4执行。
- **人力与许可**：具体工期须在M0取得样本和锁定后端后评估，不虚构代码量/人天。来源和第三方许可需逐文件核对，未关闭风险不作正式发布。

<a id="rfc-prior-art"></a>

## 6. 现有技术

| 参考项目/技术 | 借鉴点 | 与本提案的差异 |
|---|---|---|
| MindIE Agent / mindie-profiler | 格式适配、纳秒区间计量、变体与证据定位 | 本包只适配离线事实层，不引入remote-dev、采集、sim或实验循环 |
| Ascend/msagent | 计算/通信/调度、快慢Rank的证据化诊断规程 | 本包统一路由/上下文/指标，不原样叠加载入相互竞争的强制流程 |
| Ascend/MindSpeed-Agent | 分析选路、质量约束、可追溯交付规范 | 本包不接部署、采集、寻优与改码闭环，仅保留离线相关规范 |
| AISBench/benchmark RFC模板 | 本文的概述、用例、方案、测试、风险与开放问题排版 | 仅为文档结构参考，不表示本提案属于AISBench功能，不提Issue/PR |

已有源码路径、复用/新增边界见§3.1.1，方案优劣比较见§3.2.1，固定提交及许可见附录 A。

<a id="rfc-open"></a>

## 7. 未解决问题

### 7.1 已决定范围与待确认事项

**已决定**：独立包；仅vLLM-Ascend离线分析；1+5 Skill；公共事实底座；公共CLI无网络/NPU副作用、宿主LLM按显式隐私模式控制；Markdown+JSON；先稳定独立DB/CSV、Trace受限；不做采集/改码/实机收益。

**实施前要核定但不改变范围**：基础后端精确发行物/摘要；可选msprof-analyze兼容版本；首批真实样本及可公开/脱敏方式；首个验证宿主/操作系统；企业ICSL条款版本和敏感结果保留策略。它们是实现/发布准入项，不是本文已完成验证。

以下为本地RFC实现/发布前的准入问题，不是待向AISBench社区提交的问题：

| ID | 待确认事项 | 决策/证据要求 | 最晚关闭阶段 |
|---|---|---|---|
| Q01 | 基础后端准确发行物与可选msprof-analyze支持集合 | 可获得版本/摘要、Schema兼容fixture及能力矩阵 | M0/M1，未通过不得列支持 |
| Q02 | 首批真实产物与授权 | 脱敏Dense/MoE、多Rank和图模式样本，授权与人工复算清单 | M0至正式发布前 |
| Q03 | 首个宿主与平台 | 选择实际验证组合，完成隐私/路由回放，区分已验证与设计可适配 | M3 |
| Q04 | 安全基线与数据保留 | 适用ICSL条款版本、加密/ACL证据、保留期限及负责人 | M3放行前 |

Q01–Q04不改变已确认的离线范围，也不作为开启采集、联网或实机修改的授权。

<a id="references"></a>

## 附录

### A. 参考资料链接

排版模板：[AISBench/benchmark `.github/ISSUE_TEMPLATE/005_rfc.yml`](<https://github.com/AISBench/benchmark/blob/df22552cc9e5981b036d8af267c09f6fb7c53c50/.github/ISSUE_TEMPLATE/005_rfc.yml>)。仅只读参照，未在仓库创建Issue。

| 来源快照 | 调研定位/许可说明 |
|---|---|
| [MindIE Agent 主仓 `1bf883b4…`](<https://github.com/mindie-agent/mindie-agent/tree/1bf883b4a17d93e7e2bde2d400b9529e07c8d755>) | 产品总入口；不把生态目录收录当成已安装/已真机验证 |
| [MindIE profiler `be418c78…`](<https://github.com/mindie-agent/profiler/tree/be418c78f8101b708757276c4ac161e849c668cb>)、[系统设计](<https://github.com/mindie-agent/mindie-agent/blob/1bf883b4a17d93e7e2bde2d400b9529e07c8d755/docs/profiler-system.md>) | 基础后端候选；[MIT许可证](<https://github.com/mindie-agent/profiler/blob/be418c78f8101b708757276c4ac161e849c668cb/LICENSE>)；本文不保证任意Trace可直接analyze |
| [msagent `5414d8b1…`](<https://gitcode.com/Ascend/msagent/tree/5414d8b136eca5faeac2f3061ef55dbaf7598386>) | 专题规程与msprof-analyze接口参考；[MulanPSL-2.0](<https://gitcode.com/Ascend/msagent/blob/5414d8b136eca5faeac2f3061ef55dbaf7598386/LICENSE>) |
| [MindSpeed-Agent `6a111dc4…`](<https://gitcode.com/Ascend/MindSpeed-Agent/tree/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f>) | 交付/质量规范和默认行为风险；[Apache-2.0](<https://gitcode.com/Ascend/MindSpeed-Agent/blob/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f/LICENSE>)不自动覆盖随附第三方来源 |

按文件保留版权、许可和修改说明。特别是 MindSpeed [采集主脚本](<https://gitcode.com/Ascend/MindSpeed-Agent/blob/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f/skills/model-optimization/inference/ascend-profiling-collection/scripts/collect_torch_profile_case.py>)存在上游适用许可待确认的源码注释；本期不需要也不vendor该脚本。调用外部组件同样要核对其分发/依赖义务，不能以仓库根许可证替代逐文件审查。

### B. 术语表

| 术语 | 本文含义 |
|---|---|
| Skill / 总控 / 专题 | 领域指令单元；总控做路由汇总，专题做限定范围诊断，不等于三个完整Agent |
| Run / ProfileContext | 一次分析及其冻结的输入、范围、能力与指标定义上下文 |
| Rank / Scope | 节点内进程身份及分析作用范围；不同角色/Step不可盲目混合 |
| Observation / Finding | 可复算事实 / 引用事实的观察、假设或建议，二者不能混为实测根因 |
| busy union / activity sum | 已观测设备活动并集 / 逐事件工作量累加；不能共用端到端占用解释 |
| PP / DP / TP / EP | 流水线/数据/张量/专家并行，决定角色与可比组 |
| PMU / ACLGraph / MSTX | 硬件计数器 / 图执行与重放 / 用于边界或语义标记的扩展机制 |
| strict_offline / facts-only | 严格离线隐私模式 / 不依赖宿主LLM的确定性事实分析路径 |
| WAL / commit marker | SQLite预写日志模式 / 本包最终result原子发布的完成标记 |

### C. 文档更新计划

| 文档版本 | 日期 | 更新内容 | 评审/实现状态 |
|---|---|---|---|
| 1.0.0 | 2026-12-09 | 初始设计：1总控+5分支、公共事实底座、接口、安全和测试契约 | 设计基线，非实现完成 |
| 1.1.0 | 2026-12-09 | 参照AISBench RFC模板重排；补齐基础信息、用例索引、现有技术、术语和手册章节规划；同步内部引用 | 本地Draft，未提交Issue；技术判据不变 |

后续在Q01–Q04取得证据、接口/指标/隐私设计变化或评审决议形成时更新本RFC与需求/测试映射；正式验收时补实际版本及测试记录，不将本次排版校验当成产品验证。

<a id="delivery"></a>

### D. 实施计划

| 里程碑 | 交付与明确完成条件 | 依赖/不包含 |
|---|---|---|
| M0 契约和样本 | 六Skill职责、五类Schema草案、指标字典、G01–G13 fixture及来源清单 | 需要授权脱敏真实样本；不安装宿主/后端、不跑NPU |
| M1 基础事实闭环 | 包根/doctor、DB/CSV盘点、窗口、能力与计量、facts-only报告；T0/T1和核心CLI测试通过 | 只登记确实通过的后端/Schema；不引入专家全量SOP |
| M2 三专题 | compute/comm/schedule指令与规则、Finding验证、跨专题补证、状态三轴 | 不执行优化；无Host/PMU时必须可靠降级 |
| M3 发布与运维 | 六Skill装配、至少一宿主回放、安全/兼容/性能测试、支持矩阵、运行手册与发布包 | 缺实测/许可材料则预览，不以单元测试替代业务验收 |

开发顺序应先统一 Observation/MetricDefinition，再做提示词。不要先复制三仓脚本后补契约。

### E. 设计完整性自检（非独立评分/认证）

| 检查项 | 本文证据 | 交付状态 |
|---|---|---|
| 角色/痛点/Why、范围与需求闭环 | §1，R01–R13追踪 | 已给出设计 |
| 存量关系/选型/模块与接口边界 | §3.2，§3.1，§3.5.2 | 已给出；实现未开始 |
| 五类图与领域模型 | §3.1.2架构、§3.1.3类图、§3.3.1.3流程、§3.3.1.4时序、§3.3.3.1数据流及§3.3.3.2实体 | 文本/图语义自检；读者需支持Mermaid渲染 |
| 易用性、错误与可观测/维护/安全 | §3.5.2、§3.4，含N/A架构原因与ICSL材料 | 设计已给出；未宣称送检通过 |
| 约束、扩展点与前后一年兼容 | §3.2.2、§3.3.2、§3.4.4、§3.4.5 | 兼容措施已定义，需发布回归证实 |
| 正常/异常/组合不变量/性能兼容协作测试 | §4，固定真值/seed/断言与准入 | 验收计划已给出，未执行产品测试 |
| 无“报告存在=成功”、无“理论=实测”、无“相关=根因” | §3.3.3.3、§3.3.3.4、§3.3.4、§4.7 | 已明确设计约束 |
| 实际实现与验证状态透明 | §1.1、§3.2.2、§4.7、§7.1 | 文档交付，不代表Skill包已实现或验证 |

### F. 原章节与RFC结构迁移对照

| 原设计章节 | RFC位置 |
|---|---|
| 设计结论摘要、背景/目标 | §1及§3.1设计原则 |
| 需求追踪 | §2.2 |
| 来源、复用边界、选型 | §3.1.1、§3.2、§6与附录 A |
| 架构、类图、包结构、执行模型 | §3.1 |
| 六Skill职责、路由与流程/时序 | §3.3.1 |
| 输入、窗口、拓扑、能力 | §3.3.2 |
| 数据契约、三轴状态 | §3.3.3 |
| 指标、异步关联与诊断规则 | §3.3.4 |
| 性能容量、安全/隐私/可观测与运维兼容 | §3.3.5、§3.4 |
| CLI、内部接口、错误码、报告及排障 | §3.5 |
| 全部测试矩阵/金样本与放行 | §4 |
| 实施计划、风险、开放项 | 附录 D、§5、§7 |
| 来源、完整性自检 | 附录 A、附录 E |
