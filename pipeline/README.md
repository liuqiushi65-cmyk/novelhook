# pipeline · 小说营销视频 Agent

对应《Agent系统设计_小说营销视频.md》。轻量 Python 编排，每步模型可配，端到端：小说→文案→人评→投放回流迭代。

## 核心机制一张图

```
   词表单源 config/vocab.json                         模型路由 config/models.yaml
   钩子/爽点/事件/judge维/失败标签                     decompose·locate·extract·rewrite·critique·judge
            │ 运行时注入枚举                                    │ 每步独立选模型(可A/B·防自偏)
            ▼                                                  ▼
┌─ ① 离线资产（各自节奏，终身复用）─────────────────────────────────────────────────┐
│  市面爆款 ──[decompose 拆解]──▶ 骨架库 / few-shot 池（频道→爽点 两级·三级回退）      │
│  小说全文 ──[locate 滑窗标注]──▶ 事件标注 ──[extract]──▶ 素材包（信息差·断点·高光句） │
└────────────────────────────────────────┬───────────────────────────────────────────┘
                                          ▼
┌─ ② 生成热路径（每条文案 · 自改进闭环）────────────────────────────────────────────┐
│   素材包 + few-shot + 硬约束 ──[rewrite 主Agent]──▶ 文案                            │
│            ▲ 定向改最弱维(fix_hint)                     │                            │
│            └──[critique 自诊断]◀─ total<7 ─ verdict ─[judge 五维打分]               │
│                                          total≥7 │   （带素材包→一致性查捏造）       │
│                                                  ▼ 落库 materials（material_id 主键） │
└──────────────────────────────────────────────────┬─────────────────────────────────┘
                                                    ▼
┌─ ③ 人评闸门（盲判·judge默认隐藏）─────────────────────────────────────────────────┐
│  四维打分→自动总分  ·  对照素材包查有没有编  ·  人工改写(model_rewrite=人工改写)      │
│  ⇒ 人 vs judge：误杀/漏放（校准信号）   ·   标"好"→升 few-shot 池                    │
└──────────────────────────────────────────────────┬─────────────────────────────────┘
                                          投放登记→导中文模板→填平台数→回灌 ▼
┌─ ④ 投放回流（数据驱动迭代）───────────────────────────────────────────────────────┐
│  delivery 完播率 + book_search 搜索(北极星) + conversion 深度指标                    │
│  ⇒ judge_corr(judge准不准·能否放权)  胜率(按维度/模型加权)  混合归因  周报             │
│  ⇒ few-shot 换血：投放好的升池、差的撤池（数据 > 人评 > 外部爆款）                    │
└───────────┬───────────────────────────────────────────────────────────────────────┘
            └──▶ 回灌：few-shot权重 / judge校准(rubric反例) / 选书 ──▶ 回到 ①②

  贯穿全程：管理界面 webui（/copies /events /hot /vocab /models）· 事实表 attribution/pipeline.db
  铁律：生成参数随素材落库 · 优化锚定深度指标(完播→搜索)而非点击 · 盲判防锚定 · judge换家族防自偏
```

把 Locate / Extract / Rewrite 等步接到统一的模型路由层，模型按步骤可定制、可覆盖、可 A/B。

## 结构
```
config/models.yaml   # 模型路由配置：providers → profiles → steps + overrides
pipeline/
  router.py          # ModelRouter：OpenAI 兼容多 provider 适配器 + 调用日志/用量
  prompts.py         # 三步 system prompt（取自已校准的工具一/二与现有脚本）
  textseg.py         # 章节解析 + 滑窗（5章/窗，重叠1章）
  agents.py          # locate / extract / rewrite 三个纯函数（注入 router）
  run.py             # CLI 入口
```

## 跑之前
```bash
pip install pyyaml requests
export APIMART_API_KEY=你的key        # 默认 locate/extract 走 apimart-deepseek、rewrite 走 apimart-claude
```
要做 Locate 便宜长上下文 A/B：在 config/models.yaml 把 `steps.locate` 改成
`cheap_longctx_qwen` / `cheap_longctx_kimi` / `cheap_longctx_doubao`，并配对应 provider 的 key。

## 用法（项目根目录）
```bash
python -m pipeline.run --dry-run                      # 不调模型，打印每步路由解析（先验证配置）
python -m pipeline.run                                # 跑当前目录所有 *.txt
python -m pipeline.run 8854859_驭房有术.txt --channel 男频-赘婿
python -m pipeline.run --top-k 3 8854859_驭房有术.txt  # 每本取强度最高的前3个事件各出一条文案
```
产出：`事件标注_{书}.json`、`素材包_{书}.json`、`营销文案_{书}.md`，结尾打印分模型 token 用量。

## 模型可定制（三种粒度）
- 全局默认：`config/models.yaml` 的 `steps`
- 按频道：`overrides.by_channel`
- 按书：`overrides.by_book`
优先级：by_book > by_channel > steps 默认。

## Judge 打分 + 校准（第 2 步，已接入）
```
pipeline/prompts.py     JUDGE_SYS（五维 rubric，输出带 fix_hint）
pipeline/agents.py      judge()：总分/最弱维度/verdict 由程序计算（不信任模型算术）
pipeline/calibrate.py   校准框架：盲打分→分布分离度→误杀/漏放报告
calibration/samples.json 正负样本（已种入《对比_盲跑vs应用_四本》4组对）
```
口径：`总分 = 钩子/信息差/断点/口语化 四维均值`；一致性是 pass/fail 硬门槛（捏造→直接 fail）；过线阈值默认 7。
```bash
python -m pipeline.calibrate --dry-run                  # 只看样本分布
python -m pipeline.calibrate --out calibration/report.json   # 盲打分+落库报告
```
校准健康标准（手册）：正样本均分≥8、负样本≤5、两组完全分离。样本要持续补到正100/负50。

## Rewrite⇄Judge 自改进循环（第 3 步，已接入）
```
pipeline/prompts.py   CRITIQUE_SYS（定向改写：只改最弱维度，不重写整条）
pipeline/agents.py    improve() + generate_and_refine()
```
循环：生成→打分→(低分按 weakest_dim+fix_hint 定向改写→重打分)，最多 max_rounds 轮。
四条护栏：① 轮数硬上限 ② 每轮只改最弱维度 ③ 全程留最佳（改写非单调）④ 一致性 fail 立即短路。
status：`pass`（进人工抽检池）/ `failed_max_rounds`（转人工或丢弃）/ `rejected_consistency`（捏造，弃）。
```bash
python -m pipeline.run 8854859_驭房有术.txt --channel 男频-赘婿 --max-rounds 2
python -m pipeline.run --no-refine ...      # 关循环，只出一版（省钱/冒烟）
```
新增产出：`文案记录_{书}.json`（含完整改写轨迹 + 每轮打分，供人评闸门与后续事实表归因）。

> ⚠️ 防自偏待办：当前 judge=claude-sonnet、rewrite=claude-opus 同属 Claude 家族，有 self-preference 风险。
> 建议把 config 的 `judge_default` 换成异家族模型（如 deepseek/qwen）——改一行 profile 即可。

## 归因事实表（第 4 步，已接入）
```
pipeline/store.py              SQLite 三段表 + 落库/导入/查询
attribution/*_template.csv     投放/转化 CSV 导入模板（列对齐平台导出）
attribution/pipeline.db        事实表（运行后生成）
```
以 `material_id` 为主键（书号前缀+文案哈希，幂等）的三段表：
- **materials** 生成维度——`python -m pipeline.run` 时**自动写入**（铁律①：生成参数随素材落库），含 judge各维度分/status/改写轮数/`model_id`/prompt版本。
- **delivery / conversion** 投放·转化维度——CSV 半自动导入；带 `platform` 维（先抖音，预留多平台）。
```bash
python -m pipeline.store --init
python -m pipeline.store --import conversion attribution/conversion.csv
python -m pipeline.store --summary
python -m pipeline.store --winrate event_type --metric read10_rate   # 按维度聚合深度指标
python -m pipeline.store --judge-corr --metric read10_rate           # judge分 vs 真实转化 相关性
```
铁律②：胜率/相关性查询默认用**深度指标**（read10_rate/first_pay_rate/ltv_30d），不用点击率，防"骗点击"自我强化。
`run.py` 跑完会把每条文案的 `material_id` 印进 `营销文案_{书}.md`，平台数据按此 ID 回填。

## few-shot 范例池（已接入）
```
fewshot/pool.json     范例池：两级标签 频道→爽点 + 来源/judge分/胜率/时间戳/status
pipeline/fewshot.py   检索（三级回退）+ 注入
```
- **消费按【频道】聚合**（男频/女频）；genre 只做数据标签暂不参与检索（「分区现在搭、内容慢慢累计」纪律）。
- **检索三级回退**：L1 同频道且爽点重叠 → L2 同频道 → L3 任意 active；排序 爽点重叠 > win_rate > judge_total > 新鲜度（时间衰减）。
- Rewrite 时按素材包的 `shuang_points`（来自事件类型）检索 k 条注入；`fewshot_used` 随素材落库（`materials.fewshot_source`）。
- ⚠️ 范例必须是 **~300字短推文**（与产出同格式），别放长脚本爆款。
```bash
python -m pipeline.run ... --fewshot-k 2          # 默认注入2条
python -m pipeline.run ... --no-fewshot           # 关闭注入
```
**升池两条路**：
- 人评升池：`review.py` 里 `to_fewshot=Y` → source=自有-人评通过。
- **投放升池（更高权威，`pipeline/fewshot_sync.py`）**：投放回来后按完播率自动升/撤/回填——
  ```bash
  python -m pipeline.fewshot_sync                 # 升好的、撤差的、回填 win_rate
  python -m pipeline.fewshot_sync --dry-run       # 只看会怎么动
  ```
  - 升池：完播≥`--promote-fr`(默认0.40)且曝光≥`--min-impr`(默认3000) → 入池/升级 source=自有-真实转化验证、回填 win_rate。
  - **撤池：完播≤`--retire-fr`(默认0.18) → status=retired**，含"人评升了但投放打脸"的（**数据否决人评**，retired 不再被检索）。
  - 带最低曝光地板，不拿噪声做决定。
- 检索排序 `win_rate > judge_total`，所以投放验证过的自动排到最前。手动加条目也行（往 `examples` 加，必填 channel/shuang_points/text/source/status）。冷启动已放《对比》4 条应用版。

## 人评闸门（表格形态，盲判优先，已接入）
```
pipeline/review.py     export(盲判CSV) / import(揭晓+算一致率+写回+升池)
review/标签说明.md      给专家看的填表说明 + fail_reason_tag 封闭枚举
```
两段式，专家用 Excel 异步填，每条 2–3 分钟：
```bash
python -m pipeline.review export --out review/queue.xlsx     # 默认导带下拉的 xlsx（不含judge分=盲判）
# 专家填 human_verdict(下拉) / fail_reason_tag(下拉) / to_fewshot(下拉) / note / reviewer
python -m pipeline.review import review/queue.xlsx           # 导回（也支持 .csv）
```
- 导出 `.xlsx` 自带数据有效性**下拉**（可投 pass/fail、不过原因枚举、进范本 Y/N），枚举值放隐藏 `opts` 页；`--out *.csv` 则出轻量 CSV。
- import 同时认 xlsx/csv；非法 `fail_reason_tag` 会在导回时报出来（仍存原值不丢）。
- **盲判**：导出 CSV 故意不含 judge 分，专家独立判断；导回时才揭晓并算「人-judge 一致率」。
- 产出信号：**误杀**（judge毙了人觉得行）/ **漏放**（judge放了人觉得不行）——校准 judge 的训练信号，写入 `materials.judge_agree/human_verdict/human_reason_tag`。
- `to_fewshot=Y` 的过线文案**自动升进 few-shot 池**（source=自有-人评通过，幂等去重）——人评的同时攒自有 few-shot。
- 放量期用 `--band 6.5 7.5` 只评临界带（active-learning，省专家时间）；MVP 期默认全评攒校准数据。

## 优化锚点 & 归因（已接入）
- 北极星 = **打开APP并搜索**（书级，搜索词走评论/画面带词，不进文案）。
- 素材级代理 = **完播率**（`delivery.finish_rate`，平台直给）；`judge_corr`/`winrate` 默认指标已切到 `finish_rate`，并按 metric 自动路由到 delivery/conversion 表。
- 书级搜索表 `book_search`（search_count/into_book_count/first_pay_count）+ 模板 `attribution/book_search_template.csv`。
- **混合归因**：书级搜索按各素材完播率加权分摊回素材（守恒）。
- 验证链：judge分 → 完播率（素材级，`--judge-corr`）→ 书级搜索（`--book-rank`）。
```bash
python -m pipeline.store --import book_search attribution/book_search.csv
python -m pipeline.store --judge-corr                 # judge分 vs 完播率 相关性(默认)
python -m pipeline.store --winrate event_type         # 按维度聚合完播率
python -m pipeline.store --book-rank                   # 北极星：书级搜索排名
python -m pipeline.store --attribute                   # 书级搜索按完播分摊到素材
```

## 投放回来一键跑（已接入）
```
pipeline/feedback.py    导入 → judge_corr → 胜率/北极星 → fewshot_sync → 出周报
```
一条命令把所有回流动作串起来，产出 `review/周报_<date>.md`：
```bash
python -m pipeline.feedback --delivery d.csv --book-search b.csv [--conversion c.csv] [--platform douyin]
```
周报含六块：导入行数 ｜ **信任信号**（judge分 vs 完播/搜索 相关性 + 放权建议）｜ 完播胜率（按事件/频道）｜ 北极星书级搜索 ｜ few-shot 换血（升/撤/回填）｜ 人评校准（一致率/误杀/漏放/高频失败标签）。
放权建议按 judge-完播相关性自动给：样本不足→别放权；≥0.5→可放权 judge 自动过滤；中间→维持人评校准。

## 管理界面（已接入）
```
pipeline/webui_data.py  数据准备（爆款样本 + 灌入历史营销文案）
pipeline/webui.py       本地服务（零依赖 http.server）
启动管理台.command       双击即启
```
```bash
python3 -m pipeline.webui_data   # 跑一次准备数据
python3 -m pipeline.webui        # 起服务 → http://localhost:8765
```
五个模块：
- **模型配置** `/models`：每个环节（爆款样本分析/滑窗定位/素材提取/主Agent文案/自诊断/Judge）独立配模型、厂商、温度，保存即写回 `config/models.yaml`（读写层 `pipeline/modelcfg.py`），Agent 下次运行生效。每步独立 profile(m_*) 互不影响；显示各厂商 API key 是否就绪；judge 可单独换异家族防自偏。
- **词表 / 类型** `/vocab`：钩子/爽点/事件等封闭枚举的**单一数据源**（`config/vocab.json`，读写层 `pipeline/vocab.py`）。可编辑、可新增、可删。Agent 运行时**实时读取**——编辑新增一个事件类型，`agents.locate` 下次跑就用上（`prompts.locate_sys()` 注入），无需改代码。Agent 跑出的「其他+建议」自动沉淀为候选，编辑可一键转正。带 61 爆款用量统计。详见 `结构化资产总览.md`。
- **小说滑窗事件** `/events`：读 `事件标注_*.json`，按书展示高能事件（类型/强度/信息差/断点/高光原句）。
- **爆款文案样本** `/hot`：原文 + 结构化拆解 + 骨架 + judge 分。
- **小说营销文案** `/copies`：书名/ID/原文链接/营销文案/judge分(默认隐藏可开)/人评操作；区分已评/待评。
  - **人评 = 四维打分**：给 钩子/信息差/断点/口语化 各打 1-10，前端实时算总分（=四维均值，与 judge 同口径），总分≥7 自动判 pass。盲判回写后算"人 vs judge"一致率（误杀/漏放），可勾选升 few-shot。human 四维分存 `human_hook/infogap/breakpoint/colloquial/human_total`。
  - **导入小说**：上传 txt 或选文件夹批量 → 后台跑 locate→extract→rewrite → 生成待评条目（`/api/upload`，需配 API key）。
  - **批量 judge**：一键给所有未评分文案打分（`/api/judge_all`）。后台任务带状态轮询、一次只跑一个。

## 尚未接入（后续步骤，见设计文档 §9）
视频 skill 接入；周会调权重→骨架抽样权重的自动化（手册 §5：动作变机械后再写码）。
