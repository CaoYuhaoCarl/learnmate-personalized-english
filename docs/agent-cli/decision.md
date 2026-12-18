# 决策记录 - 外部 Agent 批量作文批改 CLI 与 Skill

> revision: 3；criteria_version: 2（D1-D8 与实现验收标准 v1 已通过 V2 验收；R3 根据外部 Agent 真实试用反馈 E16 将标准升级至 v2，改为指定 `--out-dir` 时默认同时导出 Markdown 与 PDF）
> 阶段: 阶段完成（独立 git worktree 实现与回归测试已通过）；整体结果: 达标
> 更新: 2026-12-18（Asia/Shanghai）；同步: 已在独立 worktree `feat/batch-essay-cli` 同步更新 `cli.py`、`SKILL.md`、`test_cli.py` 与 `decision.md`（rev 3），本机全局软链即时生效。

## 目标、验收与边界

用户目标：让本机其他工作区的外部 Agent 能够稳定、批量地调用 LearnMate 完成手写英语作文图片批改，并直接消费结构化批改结果（E1、E6-E13）。
本主题聚焦无头批量批改 CLI（`python -m english_coach.cli`）与配套 `SKILL.md` 的契约设计，不改变现有教师 Web 校对工作区（详见 [教师校对与定稿决策](../teacher-review/decision.md)），也不在此处引入跨批次持久学生数据库（详见根目录 [长期学生理解决策](../../decision.md)）。

已确认硬约束与边界：

- 外部调用不依赖常驻 Web 服务，不写入 `english_coach/reports/web/`，也不抢占教师 Web 的 `.worker.lock`（E6、E7）。
- 输入介质保持手写作文图片（`1 张图 = 1 篇作文`），沿用既有 20 分制四维确定性评分规则（`content`、`structure`、`language`、`handwriting` 各 0-5 分，由提取证据确定性算分）（E3、E8）。
- 原图严格只读，禁止原地重命名原图，禁止触碰共享目录 `english_coach/input/`、`english_coach/reports/`、`english_coach/training_inputs/` 及 `.adk/` 会话库，禁止在 macOS 自动拉起 WPS（E4、E11）。
- 不新增生产依赖，复用现有 `requirements.txt`（`google-adk==2.2.0`、`pydantic` 等）与项目根目录 `.env` / `english_coach/.env` 凭证加载机制（E5、E13）。
- 遵循仓库隐私规则：`stderr` 进度与失败结果均做脱敏处理，只输出 `item_id`、阶段与错误类别，不把学生姓名、作文原文、供应商原始报错负载或密钥写入日志、测试夹具或代码示例。
- 代码实现须在独立 git worktree 与任务分支中进行，保持当前主工作区未提交改动原样不动（E15）。

实现验收标准 v2（已按 E16 修订生效；v1 仅变更第五项“报告导出默认值”，其余四项保持不变）：

| 必要项 | 指标/可观察条件及阈值 | 方法、窗口与证据要求 | 判断者与确认来源 |
| --- | --- | --- | --- |
| 输入与题干注入 | 同时支持图片文件/目录直传与 `--manifest`；显式 `student_id`、`student_name`、`submission_date` 优先于识别推断；未印题干的答题纸在传入外部 `prompt` 后可按实际要点计分，不退化为固定 `content = 3.0`。 | 使用合成夹具与测试替身执行 `unittest`，覆盖直传、目录展开、manifest 校验与题干注入消息构造。 | Agent 执行自动化测试；用户已确认（E8、E9、E15） |
| 路由与有界并发 | `--mode auto` 先执行分类守卫并跳过非作文/不支持图片（不额外调用语法提取器），`--mode writing` 跳过分类直达作文提取；任一时刻并发任务数不超过 `--concurrency N` 上限。 | 在真实 ADK `Runner` + 测试替身中统计分类器/提取器调用次数与峰值并发数，验证超过上限时排队且不触发全局失败。 | Agent 执行自动化测试；用户已确认（E4、E10、E12、E15） |
| 断点续跑与容错 | 单篇失败或非作文跳过不中断整批；重复对同一 `--out-dir` 运行时，输入内容与参数指纹未变的成功项直接复用缓存，`--force` 强制重跑。 | 构造部分失败批次重跑测试，核对缓存命中项不发起第二次提取调用，失败项重跑后汇总文件原子更新。 | Agent 执行自动化测试；用户已确认（E10、E15） |
| JSON 契约与学生隔离 | `stdout` 仅输出合法 JSON；单篇结果直接复用原生 `InputProcessingResult`（其 `writing_evidence.model_essay` 完整保留范文）；按 `student_id` 优先聚合原生 `StudentLearningProfile`，多个 `unknown` 项既不互并也不并入唯一已知学生。 | 校验 `stdout` `json.loads` 解析结果、原生 Schema 字段一致性及多 `unknown` 样本的 `profiles` 归组行为。 | Agent 执行自动化测试；用户已确认（E3、E4、E11、E15） |
| 副作用隔离与默认报告导出 | 传 `--out-dir` 时默认同时导出 Markdown 与 PDF（等效 `--render pdf`），复用 `workflow.write_report` 仅写入 `--out-dir`（缓存续跑后渲染同样保留范文，可通过 `--render md` 或 `--render none` 覆盖；不传 `--out-dir` 时仅向 `stdout` 输出纯内存 JSON）；原图文件名、字节哈希与仓库共享目录在运行前后零变化；任意 `cwd` 下均可加载项目 `.env` 启动。 | 在临时目录与非仓库 `cwd` 下运行 CLI 测试，断言 `--out-dir` 默认写出 `.md` 与 `.pdf`、`--render none` 可关闭导出、原图与共享目录状态不变。 | Agent 执行自动化测试，用户外部 Agent 实测反馈确认（E11、E13、E15、E16） |

## 当前决策

| ID / 依赖 | 问题 | 推荐 / 已选 | 承诺 / 验证 | 依据与事前预期 | 下一步 / 重开条件 |
| --- | --- | --- | --- | --- | --- |
| D1 / 无 | 外部 Agent 采用什么调用拓扑？ | 已选：本机无头 CLI（`python -m english_coach.cli`）+ 配套 `SKILL.md`。 | accepted / validated | E2、E6；同机 Agent 直接拉起子进程最轻量，免去常驻服务启停、端口占用与鉴权会话维护。 | 已实现单入口 `cli.py` 与 `SKILL.md`；未来若出现跨机器远程调用需求再评估独立 HTTP worker。 |
| D2 / D1 | 批改结果如何衔接下游，是否进入教师 Web 待校对库？ | 已选：默认直接输出结构化 JSON（可选导出草稿报告到独立 `--out-dir`），不写入 `reports/web/`。 | accepted / validated | E2、E7；彻底避开 Web 提交单批 10 张上限、单任务串行信号量与 `.worker.lock` 文件锁争用。 | 保持独立输出目录契约；若后续需要“Agent 预批改后送教师 Web 复核”，单独设计显式导入命令。 |
| D3 / 无 | 批改输入介质与评分量表是否变更？ | 已选：保持手写作文图片（`1 张图 = 1 篇作文`）及现有 20 分制四维量表。 | accepted / validated | E3、E8；直接复用现有多模态提取提示词与确定性算分函数，保证与现有教学口径一致。 | 已复用 `extractor` 与 `score_from_evidence`；出现多页长文拼接、纯文本作文或新分值量表时重开。 |
| D4 / D1、D3 | 图片、学生信息与作文题目如何传入？ | 已选：同时支持“文件/目录位置参数 + 可选 `--prompt`”和“结构化 `--manifest` 清单”。 | accepted / validated | E3、E9、E15；精简掉冗余子命令与 `--prompt-file`，简单批改直接传路径，多篇元数据与长题干统一走 `--manifest` 或 `--prompt`。 | 已支持外部 `prompt` 注入与显式元数据覆盖；上游平台格式固定后再按需加转换器。 |
| D5 / D1、D2 | 全班批量（约 5-60 篇）如何控制并发与失败重试？ | 已选：前台同步执行 + `asyncio.Semaphore` 有界并发（默认 4）+ `--out-dir` 单篇级断点续跑。 | accepted / validated | E4、E10；相比无界 `asyncio.gather` 可显著降低 `429` 限流风险，中断后重跑无需为已成功图片重复付费。 | 已实现可选并发上限、原子检查点缓存与 `--force`；单批扩展到数百篇时再评估后台作业模式。 |
| D6 / D2、D3、D4 | 输出形态、字段范围与本地副作用边界是什么？ | 已选：输出包裹原生 `InputProcessingResult` 与 `StudentLearningProfile` 的结构化 JSON，状态收敛为确定性三态 `succeeded | skipped | failed`；指定 `--out-dir` 时默认同时导出 Markdown 与 PDF（`--render pdf`，可传 `md` 或 `none` 覆盖；未指定 `--out-dir` 时仅输出 `stdout` JSON），原图绝对只读。 | accepted / validated | E3、E4、E11、E15、E16；此前默认 `--render none` 导致外部 Agent 跑完后 `reports` 为空、人工核对需二次补跑；改为随 `--out-dir` 默认双格式导出并在 `SKILL.md` 默认开启 `--out-dir` 后一次运行即可直接查看核对。 | 已复用 `workflow.write_report(..., export_pdf=...)` 并关闭 `infer_unknown_student`；纯流水线不想渲染 PDF 时显式传 `--render none` 或省略 `--out-dir`。 |
| D7 / D3、D5 | 是否保留 `classify_input_image` 前置分类节点？ | 已选：提供 `--mode auto`（默认，带分类守卫且非作文直接跳过）与 `--mode writing`（纯作文直通，省去分类调用）。 | accepted / validated | E4、E12；混合/未知目录靠 `auto` 拦截模糊图与语法卷且不浪费语法提取调用，纯作文目录靠 `writing` 节省约一半多模态调用。 | 已在 `workflow._process_one_input_result` 支持 `mode` 与 `essay_only` 分支；若模型合并分类与提取为单次调用则重新评估。 |
| D8 / D1 | 跨工作区调用时如何打包命令与加载环境？ | 已选：仓库内模块入口自动按 `PROJECT_DIR` 加载 `.env`，仓库内维护 `SKILL.md` 并可软链到 `~/.agents/skills/`。 | accepted / validated | E5、E13；与 `web_app.py` 环境加载方式一致，外部 Agent 在任意工作目录无需手动拼环境变量。 | 已在仓库内编写 `SKILL.md`；创建或更新 `~/.agents/skills/` 软链前先向用户确认外部路径写入授权。 |

候选比较与 R2 收敛说明：

- **复用现有 Web `/api/submissions` vs 独立 CLI（D1、D2）**：现有 Web API 面向浏览器同源会话设计，要求 Basic Auth、`x-learnmate-request: 1` 头、同源校验与客户端 UUID，且硬编码 `MAX_FILES = 10`、`MAX_TOTAL_BYTES = 30 MiB`、单任务 `Semaphore(1)` 串行和最多 4 个排队任务（E2）。放宽这些限制会破坏单教师 Web 的资源保护与校对状态机，因此独立无头 CLI 是影响最小且边界最清晰的选择。
- **直接运行 `adk run english_coach` vs 独立 CLI 编排（D5、D6）**：默认 `root_agent` 固定扫描 `english_coach/input/`、无界并发调用模型、原地重命名输入图片、开启 `infer_unknown_student=True` 并默认导出报告（E4）；CLI 效仿 `submission_runner.py` 组装显式输入的轻量 `Workflow`，复用底层 Agent、重试策略与确定性算分/渲染函数，仅替换输入输出外壳。
- **平行自定义输出 Schema vs 直接包裹原生 Pydantic Schema（D6、R2）**：`rev 1` 曾设计自定义 `scoring` / `writing_evidence` 平行结构，导致 `prompt_summary`、`transcription`、`model_essay` 等字段双份重复且与 `schemas.py` 真实字段名（如 `handwriting_legibility`、`writing_training_focuses`）发生漂移；核对代码确认 `InputProcessingResult` 已内含完整 `writing_evidence`（且 `WritingEvidence.model_essay` 未设 `exclude=True`），因此 `rev 2` 直接输出 `result: InputProcessingResult` 与 `profile: StudentLearningProfile`，并将五态状态收敛为确定性的 `succeeded | skipped | failed`（由 `result.category` 区分 `grammar_training` 与 `unsupported`，无需任何自然语言启发式）。

## CLI 与数据契约设计

### 1. 命令行接口与退出码

通过仓库虚拟环境与 `PYTHONPATH` 直接调用模块入口（无冗余子命令），支持从任意当前工作目录（`cwd`）运行：

```bash
PYTHONPATH="<LEARNMATE_REPO>" "<LEARNMATE_REPO>/.venv/bin/python" \
  -m english_coach.cli \
  [PATHS...] \
  [--manifest <batch.json>] \
  [--prompt <text>] \
  [--lang zh-Hans|en|ja|ko] \
  [--mode auto|writing] \
  [--concurrency 4] \
  [--out-dir <dir>] \
  [--render pdf|md|none] \
  [--force]
```

参数规则：

- `PATHS...` 与 `--manifest` 可单独使用，也可组合使用；传入目录时只按文件名排序扫描一级支持格式图片（`config.MIME_BY_SUFFIX`：`.jpg`、`.jpeg`、`.png`、`.webp`、`.heic`、`.heif`），跳过隐藏文件与非普通文件。
- `--prompt` 提供批次级默认作文题干；若 `--manifest` 中某条目声明了非空条目级 `prompt`，条目级优先。
- `--lang` 默认 `zh-Hans`，控制评语、改进建议与按需渲染报告的反馈语言。
- `--mode` 默认 `auto`；设为 `writing` 时跳过 `classify_input_image`，直接进入 `extractor`。
- `--concurrency` 默认 `4`，取值范围 `1..16`，通过 `asyncio.Semaphore` 限制同时运行中的单篇处理槽位数（单篇内部的分类、提取与重试共享同一槽位）。
- `--out-dir` 控制落盘目录（`SKILL.md` 默认始终传入独立 `--out-dir`）：未传时在内存中完成批改并仅向 `stdout` 输出汇总 JSON；传入时落盘单篇检查点、`batch_result.json` 并默认导出报告。
- `--render` 在传入 `--out-dir` 时默认 `pdf`（同时生成 Markdown、训练输入 JSON 与 PDF），未传 `--out-dir` 时默认 `none`；也可显式传 `md`（仅生成 Markdown 与训练输入 JSON）或 `none`（仅落盘检查点与 `batch_result.json`）；未传 `--out-dir` 而显式指定 `--render md|pdf` 仍报参数错误，且始终强制 `open_in_wps=False`。
- `--force` 忽略 `--out-dir` 中已有的单篇成功检查点，强制重新调用模型提取。

退出码约定：

- `0`：所有输入条目均成功完成作文提取与评分（`status == "succeeded"`，含命中有效缓存）。
- `2`：批次已执行完毕并输出合法结果 JSON，但存在至少 1 条 `skipped`（如 `--mode auto` 识别为 `grammar_training` 或 `unsupported`）或 `failed`（重试耗尽）；调用方 Agent 可直接读取 JSON 中的 `summary` 与 `items[].status` 决定后续动作。
- `1`：启动前或运行期致命错误（如参数非法、manifest JSON/Schema 校验失败、输入列表为空、文件不存在或超 `10 MiB`、`GOOGLE_API_KEY` 缺失、`--render md|pdf` 未配 `--out-dir` 等）。

### 2. `--manifest` 输入格式与元数据优先级

`--manifest` 接收 UTF-8 JSON 文件，顶层对象格式如下：

```json
{
  "schema_version": 1,
  "feedback_language": "zh-Hans",
  "mode": "writing",
  "default_prompt": "Write an email to your pen pal about your school club activities (club name, weekly activities, and why you enjoy it).",
  "items": [
    {
      "item_id": "item-001",
      "path": "samples/essay_01.jpg",
      "student_id": "stu-01",
      "student_name": "Student A",
      "submission_date": "2026-12-18",
      "prompt": null
    }
  ]
}
```

解析与优先级规则：

- 相对 `path` 相对于 `manifest` 文件所在目录解析（命令行位置参数中的相对路径相对于调用方 `cwd` 解析），启动前统一校验：普通文件存在、扩展名属于 `config.MIME_BY_SUFFIX`、文件字节数满足 `0 < size <= 10 MiB`。
- `item_id` 在同一批内必须唯一且仅允许安全文件名字符（`[A-Za-z0-9._-]+`，禁止 `.` / `..` 与路径分隔符）；位置参数直传图片时自动按顺序生成稳定安全 `item_id`（如 `item-0001-<8位路径哈希>`）。
- 命令行显式传入的 `--lang`、`--mode`、`--prompt` 优先于 `manifest` 顶层默认值；条目级非空 `items[].prompt` 优先于批次级默认题干。
- 学生与日期元数据优先级：
  1. `student_id`：仅来自 `manifest` 显式非空字符串；未提供时为 `null`。
  2. `student_name`：`manifest` 显式有效姓名 > 模型提取姓名 > 模型分类姓名 > 文件名前缀推断 > `"unknown"`。
  3. `submission_date`：`manifest` 显式合法日期（规范化为 `YYYY-MM-DD`） > 模型提取日期 > 模型分类日期 > 当天日期。
- 外部题干注入机制：当条目存在有效外部 `prompt` 时，在 `extractor` 的 `task_description` 末尾附加外部题干说明块，明确指示当原图未印题干或题干截断时据此拆解 `prompt_summary`、`required_points_total`、`required_points_covered` 与 `model_essay`，同时严格只将学生手写正文转写进 `transcription`，禁止把外部题干混入 `transcription`。

### 3. `--out-dir` 目录结构与断点续跑机制

指定 `--out-dir <dir>` 时，所有落盘文件严格限定在 `<dir>` 内：

```text
<out-dir>/
  batch_result.json          # 整批最终结构化输出（与 stdout 一致，原子替换写入）
  items/
    <item_id>.json           # 单篇原子检查点（含 schema_version、fingerprint 与 item 结果）
  reports/                   # 传 --out-dir 时默认（--render pdf）自动创建；--render none 时不创建
    <student>_<ts>.md
    session_<ts>.md
    pdf_exports/             # 默认（--render pdf）自动创建；--render md 时跳过
      <student>_<ts>.pdf
      session_<ts>.pdf
  training_inputs/           # 传 --out-dir 且 --render != none 时由 write_report 创建
    <student>_<ts>.json
```

指纹与续跑规则：

- 每个条目在运行前计算 `fingerprint = sha256(image_bytes + b"\0" + canonical_json({schema_version, mode, feedback_language, prompt, student_id, student_name, submission_date}))`。
- 若 `items/<item_id>.json` 已存在、`status == "succeeded"`、`fingerprint` 一致且未传 `--force`，直接复用检查点并标记 `cached: true`，不再调用模型 API；反序列化为 `InputProcessingResult` 时自动从 `writing_evidence.model_essay` 回填 `feedback.model_essay`，确保缓存命中后执行 `--render md|pdf` 仍完整渲染范文。
- 检查点与 `batch_result.json` 均通过同目录临时文件 + `os.replace` 原子写入。

### 4. 输出 JSON 契约与画像归组规则

`stdout` 与 `<out-dir>/batch_result.json` 输出统一的顶层 JSON 对象（`schema_version: 1`），直接嵌套原生 `InputProcessingResult` 与 `StudentLearningProfile`：

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-18T11:30:00+08:00",
  "mode": "writing",
  "feedback_language": "zh-Hans",
  "summary": {
    "total": 1,
    "succeeded": 1,
    "cached": 0,
    "skipped": 0,
    "failed": 0
  },
  "items": [
    {
      "item_id": "item-001",
      "student_id": "stu-01",
      "status": "succeeded",
      "cached": false,
      "error": null,
      "result": {
        "filename": "essay_01.jpg",
        "source_path": "/abs/path/to/essay_01.jpg",
        "category": "writing",
        "student_name": "Student A",
        "submission_date": "2026-12-18",
        "feedback_language": "zh-Hans",
        "feedback": {
          "filename": "essay_01.jpg",
          "student_name": "Student A",
          "submission_date": "2026-12-18",
          "feedback_language": "zh-Hans",
          "prompt_summary": "Write about school club activities.",
          "transcription": "I joined the music club...",
          "overall_score": 16.0,
          "dimensions": {
            "content": 4.0,
            "structure": 4.0,
            "language": 4.0,
            "handwriting": 4.0
          },
          "strengths": ["Clear club introduction."],
          "improvements": ["Add a concluding sentence."]
        },
        "grammar_training": null,
        "classification": null,
        "writing_evidence": {
          "student_name": "Student A",
          "submission_date": "2026-12-18",
          "prompt_summary": "Write about school club activities.",
          "transcription": "I joined the music club...",
          "model_essay": "Dear Alex, I am excited to tell you about our school music club...",
          "required_points_covered": 2,
          "required_points_total": 3,
          "grammar_errors": [],
          "grammar_error_fixes": [],
          "spelling_errors": [],
          "spelling_error_fixes": [],
          "has_clear_structure": true,
          "has_conclusion": false,
          "handwriting_legibility": "clear",
          "strengths": ["Clear club introduction."],
          "improvements": ["Add a concluding sentence."],
          "writing_training_focuses": []
        },
        "grammar_evidence": null,
        "learning_needs": [],
        "skipped_reason": null
      }
    }
  ],
  "profiles": [
    {
      "profile_key": "student_id:stu-01",
      "student_id": "stu-01",
      "item_ids": ["item-001"],
      "profile": {
        "student_name": "Student A",
        "feedback_language": "zh-Hans",
        "feedback_items": [],
        "grammar_trainings": [],
        "learning_needs": [],
        "skipped": []
      }
    }
  ],
  "reports": []
}
```

关键字段与聚合约束：

- **零重复暴露完整证据与范文**：调用方从 `items[].result.feedback` 读取总分、四维分与精简评语，从 `items[].result.writing_evidence` 读取 `model_essay`、要点覆盖计数、`handwriting_legibility` 及逐条 `grammar_error_fixes` / `spelling_error_fixes` / `writing_training_focuses`，从 `items[].result.learning_needs` 读取个性化训练输入。
- **确定性三态状态**：
  - `succeeded`：`result.feedback is not None`（成功完成作文提取与算分）。
  - `failed`：`process_one_input` 重试耗尽返回异常兜底结果；此时 `error` 为 `{"code": "processing_failed", "message": "Image processing failed after retry attempts."}`，并将 `result.skipped_reason` 脱敏为不含供应商原始文本的固定摘要。
  - `skipped`：`--mode auto` 下分类为 `grammar_training` 或 `unsupported`；此时 `error` 为 `{"code": "non_writing_image", ...}` 或 `{"code": "unsupported_image", ...}`，`result.category` 与 `result.classification` 保留分类器结构化输出。
- **安全的学生画像归组**（仅聚合 `status == "succeeded"` 条目）：
  1. 有 `student_id` 时按 `student_id:<id>` 归组，同组统一采用首个已知姓名（若全为 `unknown` 则保留 `unknown`），防止同名混档。
  2. 无 `student_id` 但 `student_name` 为已知姓名时，按空白折叠 + 小写规范化键 `student_name:<normalized>` 归组。
  3. 无 `student_id` 且 `student_name == "unknown"` 时，每篇独立归入 `unknown:<item_id>` 并调用 `workflow.build_student_profiles([item], infer_unknown_student=False)`，绝不互并，也绝不并入唯一已知学生（E4）。

### 5. 标准流隔离与环境加载

- `stdout` 只输出最终 JSON（退出码 `0` 或 `2` 时保证可被 `json.loads` 直接解析）；`stderr` 仅输出脱敏进度（如 `[1/32] item-001 status=succeeded cached=false`）与启动错误。
- CLI 启动时调用 `google.adk.cli.utils.envs.load_dotenv_for_agent("english_coach", str(PROJECT_DIR))`（与 `web_app.py:340` 一致），确保外部 Agent 在任意其他工作目录下调用本 CLI 时均能自动加载 LearnMate 仓库内的 `.env` 配置（E5）。
- ADK 运行时使用每批次独立的 `InMemorySessionService` 实例，不读写磁盘 `.adk/`。

## 实现落点与兼容

- `english_coach/workflow.py`（约 35 行向后兼容扩展）：
  - `_process_one_input_result` 与 `process_one_input` 支持可选 `node_input` 键：`mode`（`"auto"` 默认 | `"writing"`）、`essay_only`（默认 `False`）、`prompt`（外部题干注入）、显式 `student_name` 与 `submission_date` 覆盖；`unsupported` 分支同步保留 `classification=category`。
  - `orchestrate` 支持可选 `max_concurrency`（通过 `asyncio.Semaphore` 限制并发子任务数，未传时保持原有行为）。
  - `write_report` 新增默认参数 `export_pdf: bool = True`，使 `--render md` 可直接复用同一报告生成逻辑跳过 PDF 导出；`_render_profile_markdown` 在已识别出学生姓名时将作业小标题与汇总表中的原始图片名（如 `IMG_xxxx.JPG`）替换为学生姓名（多篇时附日期，未识别时回退保留原文件名），保持原图只读与 JSON `filename` 溯源不变。
- `english_coach/cli.py`（新建单文件入口，无需独立 `batch_runner.py` 或 `__main__.py`）：参照 `submission_runner.py` 风格，集中完成参数与 manifest 校验、`.env` 加载、指纹检查点缓存、`InMemorySessionService` + `Runner` 执行、安全画像归组、按需 `write_report` 导出及 `stdout`/`stderr` 输出控制。
- `skills/grading-essays/SKILL.md`（新建）：遵循 `writing-for-agents` 与 Anthropic Agent Skills 动名词命名规范（`grading-essays`）编写配套技能文档，供外部 Agent 发现与调用；默认传入独立 `--out-dir` 以一次导出 Markdown 与 PDF 并在回复中展示报告路径；未提供题干时先抽看首张样图预检，纯手写无题干时交互追问（或放弃核对要点后自动切 `--mode writing`）。
- `tests/test_cli.py`（新建）：基于合成 PNG 字节与真实 ADK `Runner`（仅 stub 模型提取与 PDF 子进程边界）的单元测试，完整覆盖验收标准 v1 的五项契约。

## 任务与产物

| 任务 / 决策 | 行动与负责人 | 状态 / 完成条件 | 产物及实际版本 | 检验与同步 |
| --- | --- | --- | --- | --- |
| T1 / D1-D8 | 代码取证、8 轮需求访谈收敛并按 Ponytail/Karpathy 评审及实测反馈迭代契约（Agent 整理，用户确认） | 已完成：D1-D8 与默认双格式报告导出（E16）已确认，决策记录已更新至 rev 3 | `docs/agent-cli/decision.md`（rev 3） | 已同步并读回核验 |
| T2 / D3-D7 | 切独立 git worktree（`feat/batch-essay-cli`），扩展 `workflow.py` 并实现单文件 `english_coach/cli.py`（Agent） | 已完成：满足验收标准 v2 全部契约（`--out-dir` 默认导出 MD + PDF），既有 `root_agent`、`submission_runner.py` 与 `reviews.py` 100% 兼容 | `english_coach/workflow.py`、`english_coach/cli.py` | 109 项 Python 单测与 16 项 JS 测试全通过 |
| T3 / D1、D6、D8 | 按 `writing-for-agents` 规范编写并修订仓库内配套 `SKILL.md`（Agent） | 已完成：采用动名词技能名 `grading-essays`，写明无题干抽样预检、默认传入 `--out-dir` 导出 MD/PDF、`writing_evidence.model_essay` 读取路径与退出码策略 | `skills/grading-essays/SKILL.md` | 与 `cli.py` 参数及退出码逐项核对一致 |
| T4 / D1-D8 | 编写 `tests/test_cli.py` 并在独立 worktree 运行全量回归（`unittest`、Node UI 测试、`make check-tools`）（Agent） | 已完成：7 项 CLI 集成单测（覆盖 `--out-dir` 默认导出 MD/PDF 与 `--render md|none` 切换）及全量回归通过 | `tests/test_cli.py` | 实测结果已记入 V2、V3 |

## 证据、评估与变更

- E1（用户需求，2026-12-18）：用户询问本项目当前是否支持外部应用或 Agent 通过 API/CLI 调用，以及外部 Agent 调用它完成作文批量批改的最佳方式，并启动 `/grill-me` 逐项对齐设计。
- E2（代码事实，已核验）：`english_coach/web_app.py:86-127, 250-291` 与 `english_coach/submissions.py:21-25, 168-221` 表明现有 Web API 面向浏览器单教师设计，强制 HTTP Basic Auth、`x-learnmate-request: 1` 头、同源校验、客户端 UUID、`MAX_FILES = 10`、`MAX_FILE_BYTES = 10 MiB`、`MAX_TOTAL_BYTES = 30 MiB`、`Semaphore(1)` 串行批处理、最多 4 个排队任务及 `.worker.lock` 排他文件锁；`review_models.py:239-243` 同时校验 `1 <= len(items) <= 10`。
- E3（代码事实，已核验）：`english_coach/schemas.py:71-98, 123-165` 中 `EnglishCoachFeedback.model_essay` 声明了 `Field(default="", exclude=True)`，但 `InputProcessingResult.writing_evidence`（类型为 `WritingEvidence`）完整保留 `model_essay`、`handwriting_legibility`、`grammar_error_fixes`、`spelling_error_fixes` 与 `writing_training_focuses` 且未被 `exclude`；`english_coach/utils.py:370-416` 从 `WritingEvidence` 确定性计算四项 0-5 分与 20 分总分，其中 `required_points_total <= 0` 时 `content` 固定回退为 `3`。
- E4（代码事实，已核验）：`english_coach/workflow.py:276-331, 860-872` 中默认 `root_agent` 固定扫描 `english_coach/input/`，使用无界 `asyncio.gather(*tasks)` 并发请求模型，调用 `rename_processed_inputs` 原地重命名输入图，在 `build_student_profiles` 中默认允许把 `unknown` 并入唯一已知学生，并默认写出 Markdown/PDF 报告（CLI 模式下还会尝试在 macOS 打开 WPS）。
- E5（代码事实，已核验）：`requirements.txt` 固定依赖 `google-adk==2.2.0`、`fastapi==0.115.0`、`python-multipart==0.0.20`、`uvicorn==0.34.0`；`english_coach/web_app.py:340` 与 `english_coach/submission_runner.py:106-134` 已验证可通过 `envs.load_dotenv_for_agent("english_coach", str(PROJECT_DIR))` + `InMemorySessionService` 无状态运行提取逻辑，无需触碰 `.adk/`。
- E6-E13（用户决策 D1-D8，2026-12-18）：依次确认采用同机无头 CLI + `SKILL.md`（D1）、独立 JSON/`--out-dir` 不写 `reports/web/`（D2）、保持手写作文图片与 20 分制四维量表（D3）、支持直传路径 + `--prompt` 与 `--manifest`（D4）、前台同步 + `Semaphore` 有界并发 + `--out-dir` 单篇续跑（D5）、完整暴露证据与范文且原图只读（D6）、提供 `--mode auto|writing`（D7）、自动按项目路径加载 `.env` 并在仓库维护 `SKILL.md`（D8）。
- E14（用户授权，2026-12-18）：用户确认先将方案落成仓库内设计/决策文档（rev 1），随后发起 `/ponytail` 与 `/karpathy-guidelines` 评估。
- E15（评审收敛与实现授权，2026-12-18）：对 rev 1 的 Ponytail + Karpathy 审查发现三处可精简点：（1）自定义平行 JSON 结构与 `schemas.py` 字段漂移且重复，改为直接包裹原生 `InputProcessingResult` 与 `StudentLearningProfile`；（2）`skipped_unreadable` 无法从 `ImageCategory` 枚举确定性区分，改为确定性三态 `succeeded | skipped | failed`；（3）砍掉冗余 `grade` 子命令、`--prompt-file`、`batch_runner.py` 与 `__main__.py`，收敛为 `workflow.py` 最小扩展 + 单文件 `english_coach/cli.py`。用户确认“直接把 decision.md 收敛到 rev 2 并切独立 worktree 开始实现”。
- E16（外部 Agent 真实试用反馈，2026-12-18）：用户在其他 Agent 中实测该 Skill 时，外部 Agent 传入了 `--out-dir grading-out/` 但未传 `--render`，导致 `reports` 为空并在结束后提示需二次补跑 `--render md` 或 `--render pdf`；用户明确要求改为默认直接导出 Markdown 和 PDF，方便核对查看。
- V1（2026-12-18）：rev 1 阶段尚未进入代码实现，整体评估结果为 `未评估`。
- V2（2026-12-18）：基于 `criteria_version: 1` 在独立 worktree（`tmp/worktrees/batch-essay-cli`，分支 `feat/batch-essay-cli`）执行全量自动化验证：（1）`.venv/bin/python -m unittest discover -s tests -v` 共 109 项测试全部通过（含 `tests/test_cli.py` 7 项测试，覆盖题干注入与元数据优先级、`--mode auto|writing` 与 `--concurrency 2` 峰值并发上限、单篇检查点续跑与报错脱敏、`--render md|pdf` 缓存范文回填、多 `unknown` 与同名异号画像隔离、原图与共享目录零副作用、跨 `cwd` 子进程启动与 `.env` 加载）；（2）`node --test tests/test_teacher_ui.js tests/test_review_ui.js` 16 项全过；（3）`make check-tools` 通过。随后在 14 张真实手写作文目录完成端到端实测（`14/14` 成功、检查点续跑命中、原图 SHA-256 零变化，并根据实测反馈将 Markdown/PDF 中的图片小标题替换为识别出的学生姓名）。验收标准 v1 五项必要项全部满足，整体评估结果为 `达标`。
- V3（2026-12-18）：基于 `criteria_version: 2`（E16 修订默认导出行为）在独立 worktree 更新 `cli.py`、`SKILL.md` 与 `tests/test_cli.py`，验证传入 `--out-dir` 且未指定 `--render` 时默认同时生成 `.md` 与 `.pdf`、显式 `--render md` 仅生成 `.md`、显式 `--render none` 或不传 `--out-dir` 时 `reports` 为 `[]`，且全量 109 项 Python 单测全部通过；整体评估结果为 `达标`。
- R1（2026-12-18）：基于 E1-E14 初始化 `docs/agent-cli/decision.md`（revision 1）。
- R2（2026-12-18）：基于 E15 与 V2 将决策记录更新至 `revision: 2`，同步精简后的 CLI 语法、原生 Schema 输出契约、确定性三态状态、单文件实现落点及独立 worktree 全量回归验证结果。
- R3（2026-12-18）：基于 E16 与 V3 将决策记录更新至 `revision: 3`（`criteria_version: 2`），将 D6 与 CLI `--render` 默认值修订为“指定 `--out-dir` 时默认 `pdf`（同时导出 Markdown 与 PDF）”，并在 `SKILL.md` 中将 `--out-dir` 设为标准调用默认项。
