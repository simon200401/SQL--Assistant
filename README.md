# SQL Assistant (Schema-only SQL Generator)

基于表结构和字段名，智能生成 SQL 的平台原型（不连接业务数据库、不执行线上 SQL）。

## 功能

- `POST /v1/sql/generate`：输入自然语言 + schema，输出结构化 SQL 结果
- `POST /v1/analysis/chat`：生成 SQL + LLM 实时分析解释
- `GET /`：Web 控制台（SQL 生成 + 指标公式 + 安全策略）
- `GET /v1/metrics/formulas`：查看指标公式中心（分子/分母）
- `POST /v1/metrics/formulas`：新增或更新指标公式
- `GET /v1/metrics/formulas/{metric_key}`：查询单个指标公式
- `DELETE /v1/metrics/formulas/{metric_key}`：删除指标公式
- `GET /v1/security/policy`：查看 SQL 安全审查策略
- `POST /v1/security/policy`：更新 SQL 安全审查策略
- `POST /v1/security/policy/reset`：重置为默认安全策略
- 内置三层 Prompt 编排（system/developer/user）
- 内置规则引擎：意图解析、字段映射、JOIN 推断、SQL 生成、自检
- 内置 SQL 安全审查：风险评分、PASS/WARN/BLOCK 门禁
- 输出 `main_sql + alternative_sql`（口径歧义时）
- 提供可复现实验数据库（SQLite）

当前内置互联网常见指标口径：`订单数`、`支付订单数`、`下单用户数`、`活跃用户数`、`新增用户`、`GMV`、`客单价`、`复购用户数`。

## 项目结构

- `app/main.py` FastAPI 入口
- `app/prompting.py` Prompt 编排
- `app/generator.py` SQL 生成核心
- `app/metric_formulas.py` 指标公式中心（JSON 持久化）
- `app/security_policy.py` SQL 安全策略中心（JSON 持久化）
- `app/llm_adapter.py` LLM 分析适配层
- `app/models.py` 请求/响应模型
- `data/experiment_schema.sql` 实验库建表
- `data/experiment_seed.sql` 实验库数据
- `data/experiment_schema.json` API 传入 schema 示例
- `data/metric_formulas.json` 指标公式存储（运行后自动初始化）
- `data/security_policy.json` SQL 安全策略存储（运行后自动初始化）
- `scripts/build_experiment_db.py` 一键构建实验库
- `scripts/run_experiments.py` 一键跑实验

## 启动

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

浏览器访问：`http://127.0.0.1:8000/`

## LLM 配置（可选）

```bash
export LLM_PROVIDER=openai
export OPENAI_API_KEY=你的key
export LLM_MODEL=gpt-4.1-mini
```

切换 Kimi（Moonshot）：

```bash
export LLM_PROVIDER=kimi
export KIMI_API_KEY=你的kimi_key
export LLM_MODEL=moonshot-v1-8k
# 可选：自定义网关地址，不填会默认 https://api.moonshot.cn/v1
# export LLM_BASE_URL=https://api.moonshot.cn/v1
```

未配置时，`/v1/analysis/chat` 会自动回退本地分析文本（不报错）。
项目会自动读取根目录 `.env` 中的这些配置。

## API 示例

```bash
curl -X POST 'http://127.0.0.1:8000/v1/sql/generate' \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "req_demo_001",
    "user_query": "统计最近30天各渠道下单用户数，按用户数降序",
    "dialect": "postgresql",
    "schema": {
      "tables": [
        {
          "name": "orders",
          "columns": [
            {"name": "order_id", "type": "bigint"},
            {"name": "user_id", "type": "bigint"},
            {"name": "channel", "type": "varchar"},
            {"name": "created_at", "type": "timestamp"}
          ]
        }
      ],
      "relations": []
    }
  }'
```

```bash
curl -X POST 'http://127.0.0.1:8000/v1/analysis/chat' \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "req_ai_001",
    "user_query": "统计最近30天各渠道下单用户数，按用户数降序",
    "dialect": "postgresql",
    "analysis_goal": "解释SQL逻辑和风险",
    "schema": {
      "tables": [
        {
          "name": "orders",
          "columns": [
            {"name": "order_id", "type": "bigint"},
            {"name": "user_id", "type": "bigint"},
            {"name": "channel", "type": "varchar"},
            {"name": "created_at", "type": "timestamp"}
          ]
        }
      ],
      "relations": []
    }
  }'
```

## 实验数据库

### 1) 构建 SQLite 实验库

```bash
python3 scripts/build_experiment_db.py
```

输出数据库：`data/experiment.db`

### 2) 一键实验

```bash
python3 scripts/run_experiments.py
```

实验会执行五条自然语言请求：

1. 最近30天各渠道下单用户数
2. 2026年2月各省份 GMV 前5
3. 本月新增用户
4. 最近30天支付订单数
5. 最近30天各渠道客单价

并打印：生成 SQL + 实际执行结果。

## 测试

```bash
pytest -q
```

## 说明

- 当前版本是 schema-only 阶段：不接数据库元数据探测，不依赖真实数据分布。
- 默认仅生成只读 SQL（SELECT/CTE）。
- 若字段口径冲突，返回备选 SQL 和确认问题。
- 指标公式中心支持维护每个指标的 `numerator/denominator`，并在 SQL 生成响应中回填 `metric_formula`。
- SQL 安全门禁支持后台配置阈值、敏感字段、JOIN 限制、各规则 penalty/severity。
