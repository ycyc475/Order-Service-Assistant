# Order-Service-Assistant · 行动闭环型电商售后客服与工单 Agent 系统

面向高风险电商售后场景（查单、商品关键词检索、催单、改址、退款、转人工），构建具备**真实业务落库能力**、**确定性风控分级（L0/L1/L2）**与**人机协同审批（HITL）**的行动闭环型客服 Agent 及运营管理后台。

> 详细系统规约见 [SPEC.md](SPEC.md)，核心工程不变量见 [AGENTS.md](AGENTS.md)。

---

## 核心特性

- **确定性工单状态机（8 状态）**：`OPEN` → `IN_PROGRESS` → `WAITING_USER` / `PENDING_APPROVAL` / `ESCALATED` → `RESOLVED` → `CLOSED` / `CANCELLED`，全状态迁移经由单一状态机引擎校验并强制落库审计日志。
- **L0 / L1 / L2 确定性风控分级**：
  - **L0 只读放行**：查订单列表、商品关键词检索（单命中二次确认、多命中消歧）、查订单详情、查物流轨迹、查工单进度。
  - **L1 低风险自动闭环**：小额退款、未发货合规改址、物流催单、创建/补充工单留言、主动撤单与结果确认。
  - **L2 高风险 HITL 人工审批**：大额退款、高频退款、已发货改址、风控标记订单自动挂起并冻结可退余额，等待运营审批。
- **HITL 中断/恢复与状态漂移防护**：
  - 基于 LangGraph 同步 `StateGraph` + PostgreSQL `PostgresSaver` 实现 `interrupt()` 挂起与 `Command(resume=...)` 恢复。
  - 审批通过后加行级锁（`SELECT ... FOR UPDATE`）重校验订单快照，检测到状态漂移（如审批期间订单已发货/已取消）自动中止执行（`DRIFT_ABORTED`）并释放冻结额度。
  - 审批驳回或漂移回流至 `agent_planner` 时强制运行于 `tools=[]` 纯文本通知模式，严禁运营上下文代用户调用任何工具。
- **安全边界与防幻觉机制**：
  - **零信任鉴权隔离**：`user_id` / `tenant_id` 仅由服务端 HMAC 签名令牌注入，严禁暴露给 LLM 作为工具入参；支持终端用户与运营后台双通道隔离、越权防枚举及自提自批阻断（403）。
  - **跨轮次严格幂等与超时对账**：所有写操作基于 `(tenant_id, ticket_id, action_type, canonical_payload_hash)` 校验幂等键，并支持有界重试、超时对账（`UNKNOWN_OUTCOME` 自动转人工）与资金守恒校验（已退 + 审批冻结 ≤ 实付）。
  - **双重输出守卫**：事前注入 `[SYSTEM FACT]` 真实业务事实，事后通过否定语境感知校验器拦截“未落库先声称退款/改址成功”的幻觉回复。
- **多会话持久化与多订单焦点解耦**：
  - 支持云端多会话历史记忆、个人默认收货地址管理与发货主动消息推送。
  - 将 `focused_order_id` 与 `ticket_bound_order_id` 解耦，单会话内先后查询并催发多笔订单自动建立各自独立工单，发货时精准完结对应催货工单。
- **全链路运营管理后台（React + TypeScript）**：包含运营总览 KPI 与状态分布图、L2 审批工作台、全量工单中心与流转抽屉、订单与退款流水台账（含开发模拟发货/签收/风控切换）、租户风控阈值配置及脱敏审计日志检索。

---

## 系统架构

```mermaid
flowchart TD
    U["用户对话 /chat"] --> GI["guardrail_intake<br/>鉴权事实注入 & 高危客诉拦截"]
    GI -->|"高危客诉 / 明确转人工"| HE["handoff_escalation<br/>结构化交接摘要"]
    GI -->|"正常售后"| AP["agent_planner<br/>LLM 意图规划与工具路由"]
    AP -->|"调用工具"| DTE["deterministic_tool_executor<br/>风控分级 / 幂等落库 / 焦点解耦"]
    AP -->|"直接回复"| RV["response_verifier<br/>否定感知防幻觉输出守卫"]
    DTE -->|"L2 待审批"| HITL["hitl_approval_gate<br/>LangGraph interrupt 挂起"]
    DTE -->|"超时未知 / 转人工"| HE
    DTE -->|"L0/L1 完成"| AP
    HITL -->|"运营后台 /admin 审批恢复"| PAE["post_approval_executor<br/>行锁防状态漂移 & 幂等落库"]
    PAE -->|"REJECTED / DRIFT_ABORTED<br/>禁用工具 · 纯通知模式"| AP
    PAE -->|"执行失败"| HE
    PAE -->|"执行成功"| RV
    HE --> RV
    RV --> OUT["持久化消息 & 返回用户"]
```

---

## 技术栈

| 层级 | 技术选型 |
| --- | --- |
| Agent 编排 | LangGraph（同步 `StateGraph` + `PostgresSaver`）、LangChain Core / OpenAI（默认适配阿里云百炼 `qwen3.7-flash`，无 Key 时自动回退内置规则引擎） |
| 后端服务 | Python 3.11+、FastAPI（全同步链路）、SQLAlchemy 2.0、Alembic、Pydantic v2 |
| 数据存储 | PostgreSQL 16（业务表 + LangGraph Checkpointer 持久化） |
| 前端界面 | React 19、TypeScript、Vite、Tailwind CSS、Recharts、Lucide Icons |
| 质量保障 | Pytest（43 项集成/黑盒测试）、Mypy（strict）、Ruff、TypeScript `tsc --noEmit` |

---

## 目录结构

```text
.
├── alembic/                 # PostgreSQL 数据库迁移脚本 (0001 ~ 0005)
├── frontend/                # React + TypeScript 用户对话端与运营管理后台源码
├── scripts/
│   ├── init-test-db.sql     # Docker 启动自动初始化测试库 support_agent_test
│   └── seed_initial_data.py # 初始化 1 名管理员 + 10 名用户 + 39 笔多品类订单
├── src/support_agent/
│   ├── agent/               # LangGraph 状态图、HITL 恢复、Handoff 摘要、多会话记忆与 LLM 适配
│   ├── api/                 # 认证、终端用户对话、运营审批后台与受门控开发模拟接口
│   ├── audit/               # 全链路脱敏审计日志落库
│   ├── auth/                # HMAC 令牌签发、scrypt 密码哈希、通道隔离与吊销校验
│   ├── downstream/          # 确定性下游写执行与对账适配器
│   ├── idempotency/         # 跨轮次幂等键计算、有界重试与超时对账中间件
│   ├── models/              # SQLAlchemy 2.0 表模型与枚举定义
│   ├── risk/                # L0/L1/L2 确定性风控规则引擎
│   ├── state_machine/       # 8 状态合法跃迁校验与超时巡检 (72h/24h/48h)
│   ├── tools/               # L0 只读查单/搜索、L1/L2 写工具与转人工工具
│   └── main.py              # FastAPI 应用入口与 SPA 静态资源托管
├── tests/                   # 端到端 / 权限 / 幂等 / HITL / 多会话 / 多工单全套测试
├── docker-compose.yml       # PostgreSQL 16 本地开发与测试基建
├── pyproject.toml           # Python 依赖及 pytest / mypy / ruff 配置
├── SPEC.md                  # 系统功能与非功能架构规约
└── AGENTS.md                # 核心工程约束与验证门禁
```

---

## 快速开始

### 1. 启动 PostgreSQL 16

```bash
docker compose up -d
```

容器会自动创建 `support_agent`（开发库）与 `support_agent_test`（测试库）。

### 2. 安装 Python 依赖并执行数据库迁移

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -e ".[dev]"
alembic upgrade head
```

### 3. 初始化模拟用户与订单数据（可选）

```bash
python scripts/seed_initial_data.py
```

内置演示账号：
- **运营管理员（SUPERVISOR）**：`/admin/login` → 用户名 `admin` / 密码 `Admin@123456`
- **终端用户**：`/chat/login` → 用户名 `user01` ~ `user10` / 密码 `User@123456`

### 4. 构建前端 SPA

```bash
npm install --prefix frontend
npm run build --prefix frontend
```

构建产物会输出至 `src/support_agent/static_dist/` 并由 FastAPI 直接托管。

### 5. 配置环境变量并启动服务

参考 `.env.example` 在终端会话中配置环境变量（项目不自动读取 `.env` 文件）：

```powershell
# Windows PowerShell 示例
$env:AUTH_SIGNING_SECRET = "dev-local-signing-secret-at-least-32-chars"
$env:ENABLE_DEV_SEED = "true"
# 可选：接入阿里云百炼千问模型（不填则自动启用内置规则演示引擎）
# $env:DASHSCOPE_API_KEY = "sk-your-key"
# $env:LLM_MODEL = "qwen3.7-flash"

uvicorn support_agent.main:create_app --factory --host 127.0.0.1 --port 8000
```

启动后访问：
- 终端用户客服对话端：http://127.0.0.1:8000/chat
- 运营审批与管理后台：http://127.0.0.1:8000/admin

---

## 测试与代码质量验证

```bash
# 全量单测与集成测试（自动隔离并清理 support_agent_test 测试库）
pytest tests/ -q

# Python 严格类型检查与代码规范检查
mypy src/
ruff check src/

# 前端 TypeScript 类型检查与构建验证
npm run typecheck --prefix frontend
npm run build --prefix frontend
```
