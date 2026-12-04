# 工艺摆件蜡模红外点检

合岫工艺摆件蜡模制样间的四人质检台的纯后端工作流。脱蜡前对摆件模具肩线、底托、内角和基准片做四点红外读数。只看最高温度分不清内角残余热、肩底不均与全局偏移，实物复测还需按红外相机镜头和校准板分组。交接各参照工况相似度、未知工况记录和按镜头校准块预算生成的模具温区确认单。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18321/healthz
curl --fail http://127.0.0.1:18321/api/workflow
```

直接访问 API 使用端口 19321，通过网关使用 18321，PostgreSQL 映射至 17821。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `hexiu-wax-pattern-surface-t07.json` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-wax-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/wax-pattern-thermal-spots` 定位 `hexiu-wax-pattern-surface-t07.json`。自有批次通过 `POST /api/wax-pattern-thermal-spots` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 基于参照工况的高斯 RBF 映射 指标 `holdout_reference_accuracy`。门槛为 ≥ 0.85，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18321/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-wax-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/wax-mold-camera-blocks?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

四点红外读数先换算为肩线减底托、内角减底托、表面均值减基准三项温差。每种参照工况由非留出值班的实测平均差得到中心，按夹具温差容许尺度计算显式高斯 RBF 向量 exp(−平方距离 / (2σ²))。每第四个参考值班全留出作验证，检查用最大响应辨回已知工况的准确率。保持三类夹具参照、能够拆分训练和留出、对比度足以区分参照片。生产件无参照标签，只使用可审阅的相似度、两强相似度的间距和异常分量。

10:00 四名质检员录入小摆件模具与参照板读数，10:30 复核胶片式点温标和曲线图。容量单位为一套镜头的基准板重置。镜头块先给未知工况或难分候选，按镜头一次复测至多三件。每件模具只分到一块，即使录过两种镜头也不重复，计划指定点位、未安排模具和可复用校准动作。

模拟样本含 12 个班次、三种参照片工况和未标记摆件。确认同加一个全局温度偏移时三个对比稳定，人工将生产温差拉远则主要相似度下降，容量不足可查看等待名单。

## 两镜争议结案与校准块台账

同一蜡模被两个镜头判成不同工况时生成争议件（按 `run` 内 `mold` 去重，每件只进一块）。错判率只用**两镜同拍的配对留出参照片**比较：同一参照工况组（显式 `pair_id`，或同 `shift_name+phase`）内两镜都有评分记录才入对，按精确分数比错判率；严格较低者为较准镜头，平手或配对证据缺失一律 `pending`（待查）。种子数据的留出券按 `position % 3` 使镜头与工况绑定，原始校准下没有跨镜头配对参照，故首屏 36 件全部待查，需先补录两镜同拍参照片。

每个校准块只服务一个镜头、至多三件；领块时按“先尽量多排争议件”做计数最优装箱（满三块的 chunk 优先，同档按紧急度），块号在本 run 内连续。补录与领块在同一 per-run 事务咨询锁上串行，提交顺序即线性化点：领块先提交就冻结当时的 `rate_version`（原校准）发块，补录先入账则按新版本错判率发块；每个 claim、block、case 都留存当时的速率快照与参照片依据。

结案规则：较准镜头的复测分类与其初判 `rbf_phase` 一致才 `closed`，并冻结结案读数（`accepted_reading`）、镜头、工况和 `decision.basis`；不一致置 `mismatch`，可随剩余块重新领块重排，旧块照扣。预算按 run 登记一次 `capacity`（0–500），`claimed_blocks` 累计已发块数，重排只消耗 `capacity-claimed` 的余块；已领块即使结案失败也不回补。领块与复测均支持 `Idempotency-Key`（复测也可用 body 的 `retest_id`），重试返回原结果、不重复扣块、不重复写事件；已结案件再提交复测返回 409 并保留原读数与依据。写操作需 analyst 或 reviewer，读接口任意已登录角色。

| 方法与路径 | 作用 |
|---|---|
| `GET /api/runs/{run_id}/disputes[?status=]` | 争议看板：案件状态、当前校准版本/速率、预算台账；未领案件附带当前校准的 `decision` 投影 |
| `GET /api/runs/{run_id}/dispute-plan?capacity=N[&molds=a,b]` | 不落账的装箱预览与逐件裁决 |
| `GET /api/runs/{run_id}/disputes/{case_ref}` | 回读单件（`case_ref` 为 mold 名或案件 UUID），含冻结初判、依据、块、复测与结案读数 |
| `POST /api/runs/{run_id}/reference-photos` | 补录配对参照片（body `photos[]`，字段同四点读数加 `lens/shift_name/phase`，可选 `id/pair_id/coupon_id`），评分并递增校准版本；支持 `Idempotency-Key` |
| `GET /api/runs/{run_id}/reference-photos` | 已补录参照片与评分 |
| `GET /api/runs/{run_id}/calibration` | 当前版本、全局/配对速率、证据计数与台账 |
| `POST /api/runs/{run_id}/camera-blocks/claims` | 领块发块；首单 body 必带 `capacity`，之后沿用登记预算（不一致 409）；可选 `molds` 子集；`Idempotency-Key` 幂等 |
| `GET /api/runs/{run_id}/camera-blocks/ledger`（或 `/claims`） | 预算、全部已发块与领块记录 |
| `POST /api/runs/{run_id}/disputes/{case_ref}/retest` | 较准镜头复测读数（`lens` 须等于裁决镜头），一致结案/不一致待重排；`Idempotency-Key` 幂等 |
| `POST /api/disputes/{case_id}/retest` | 按案件 UUID 的等价复测入口 |

补录样例（两镜同拍、每组三工况）：

```bash
curl --fail http://127.0.0.1:18321/api/runs/<run_id>/reference-photos \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: bf-shift-13' \
  -d '{"photos":[
    {"id":"bf-bal-a","lens":"spot_35mm","shift_name":"shift-13","phase":"balanced",
     "pair_id":"pair-bal","lip_c":40,"base_c":40,"pocket_c":40,"reference_c":40},
    {"id":"bf-bal-b","lens":"close_18mm","shift_name":"shift-13","phase":"balanced",
     "pair_id":"pair-bal","lip_c":40,"base_c":40,"pocket_c":40,"reference_c":40}
  ]}'
```

领块与复测：

```bash
curl --fail -X POST http://127.0.0.1:18321/api/runs/<run_id>/camera-blocks/claims \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: claim-shift-10' -d '{"capacity":10}'

curl --fail -X POST http://127.0.0.1:18321/api/runs/<run_id>/disputes/ornament-01/retest \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: retest-ornament-01' \
  -d '{"lens":"close_18mm","lip_c":40,"base_c":40,"pocket_c":47,"reference_c":38.8333}'
```

规则内核在 `backend/src/domain/disputes.py`（纯函数，`backend/tests/test_dispute_rules.py` 覆盖），事务与表结构在 `backend/src/services/disputes.py`、`backend/src/models/disputes.py`、`backend/migrations/002_dispute_workflow.sql` 与 `backend/src/routes/disputes.py`。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `shift_name` | 类别字符串 |
| `mold` | 类别字符串 |
| `lens` | 类别字符串 |
| `phase` | 类别字符串 |
| `lip_c` | 10–85 |
| `base_c` | 10–85 |
| `pocket_c` | 10–85 |
| `reference_c` | 10–85 |

调优字段为 `sigma`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发使用 Python 3.11.2，容器构建时验证补丁版本。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
