# 意图盾 Intent Shield

**把一句自然语言付款要求，变成可核对、可约束、可追溯的批量模拟付款流程。**

意图盾是一个面向银行 AI 助手场景的本地原型。用户用自然语言说明多笔账单付款需求，系统先提取为付款草案，由客户核对收款人、金额、顺序、批次预算、最低保留余额和有效期限；客户一次确认后，确定性规则逐笔核验并在本地模拟账本中处理，不连接真实银行或真实资金。

> 这是 **2026 年“工行杯”三人合作项目**，不是个人独立开发项目。团队成员为蔡小誠、李林曄、左子怡。完整的合作边界、团队分工和本人贡献说明见 [TEAM.md](TEAM.md) 与 [CONTRIBUTIONS.md](CONTRIBUTIONS.md)。

## 项目定位

银行 AI 助手可以理解付款要求，但“模型理解了一句话”不等于“客户已经授权一笔真实付款”。本项目把两个环节明确分开：

1. **AI 只生成草案**：从原话中提取付款对象、金额和补充问题，不拥有付款权限。
2. **客户明确确认后才执行**：客户核对全部计划、顺序和共同条件。
3. **执行由确定性代码控制**：每笔付款重新检查授权、预算、最低余额、有效期和演示风险规则。

项目不主张发明“限额”或“授权”概念，而是将公开授权机制中的思路组合成一条可运行、可验证的账单付款流程。参考方向包括 AP2 Payment Mandate 和 OWASP Transaction Authorization。

## 核心流程

```mermaid
flowchart LR
    A[客户自然语言要求] --> B{输入模式}
    B -->|AI 模式| C[模型生成结构化草案]
    B -->|手工模式| D[客户填写付款计划]
    C --> E[本地字段与原文证据校验]
    D --> E
    E --> F[客户一次核对并确认]
    F --> G[逐笔授权与资金核验]
    G -->|通过| H[更新本地模拟账本]
    G -->|拒绝| I[不扣款并记录原因]
    G -->|暂停| J[停止后续并保留未执行项]
    H --> K[结果、余额与审计导出]
    I --> K
    J --> K
```

## 已实现能力

- **多需求拆解**：一句原话可形成多笔付款计划，需求数量不能由模型单独伪造或静默删减。
- **逐字证据校验**：金额、收款人和账单标识必须来自输入原话，不能使用模型自行补造的证据。
- **一次确认、逐笔执行**：确认快照绑定全部计划、顺序和共同条件，模型不参与付款决策。
- **共享批次预算**：总预算是整批共同上限，不是每笔重复使用同一额度。
- **最低保留余额**：执行前使用最新余额检查付款后的资金下限。
- **幂等与并发保护**：同一批次重试不会重复扣款；确认快照和逐笔进度持久化。
- **中断恢复**：已成功付款保留，服务恢复后可仅执行剩余计划。
- **具体失败诊断**：区分模型输出、本地校验和接口问题，并在展示前脱敏 API Key。
- **手工降级模式**：没有模型 API Key 时仍可手工填写计划，不会伪造 AI 结果。
- **响应式工作台**：展示草案、确认条件、逐笔结果、余额变化和批次历史。

## 技术架构

| 模块 | 职责 |
|---|---|
| `app.py` | Flask 工厂、CSRF、JSON API、安全响应头和本地监听 |
| `ai_client.py` | OpenAI 兼容接口调用、HTTPS 限制、超时和脱敏错误处理 |
| `batch_parser.py` | 多需求提示词、结构化字段与原文证据校验 |
| `intent_parser.py` | 中文金额规则、模拟收款人映射和输入保护 |
| `batch_service.py` | 确认快照、共享预算、批次执行、恢复和防重复 |
| `intent_shield.py` | 授权核验与 SQLite 模拟账本核心引擎 |
| `diagnostics.py` | 字段级问题、修正建议和敏感信息脱敏 |
| `templates/`, `static/` | 中文批量付款工作台 |
| `tests/` | 核心规则、HTTP API、AI 协议和前端 DOM 联调测试 |

详细设计见 [docs/architecture.md](docs/architecture.md)，授权与账本规则见 [docs/authorization-and-ledger.md](docs/authorization-and-ledger.md)。

## 快速运行

环境要求：Python 3.10 或以上。

```powershell
cd intent-shield
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

浏览器打开 `http://127.0.0.1:5000`。首次启动会创建：

- `data/batch.sqlite3`：本地模拟账本；
- `data/session.secret`：本地会话密钥。

两者都已从 Git 排除。若没有 AI API Key，请选择“手工填写计划（不调用 AI）”，不要期待系统自动产生虚假的模型结果。

### 启用 AI 草案

复制 `.env.example` 为 `.env`，在本地填写兼容 OpenAI Chat Completions 的配置：

```dotenv
AI_BASE_URL=https://api.deepseek.com
AI_API_KEY=your-local-key
AI_MODEL=deepseek-flash
DRAFT_MODE=ai
AI_TIMEOUT_SECONDS=60
AI_JSON_MODE=true
```

`AI_API_KEY` 只由后端读取，浏览器不会收到 Key。远程地址必须使用 HTTPS；本机测试替身可以使用 `localhost` 或 `127.0.0.1`。不要将真实 `.env` 上传到 GitHub、截图或课程论坛。

## 验证结果

仓库中保留了项目当时生成的测试输出：

- Python：116 项测试通过，覆盖授权、预算、余额、幂等、并发、恢复、解析、诊断和 HTTP 接口；
- 前端：6 种 DOM 交互场景通过，使用真实 HTML/JavaScript 与 Flask HTTP 联调；
- 典型演示：余额 5,000 MOP，依次模拟支付 500、200、150 MOP，最终余额 4,150 MOP；
- 保护演示：余额 3,300 MOP、最低保留 4,000 MOP 时，首笔即暂停且不扣款。

实际记录见 [docs/python-test-results.txt](docs/python-test-results.txt) 与 [docs/frontend-test-results.txt](docs/frontend-test-results.txt)。复现命令：

```powershell
python -m unittest discover -s tests -v
```

这些结果证明规则实现和本地流程在测试情境中通过，不代表真实模型准确率、银行生产安全或真实付款能力。

## 数据与安全边界

- 付款、余额和授权均为**本地 SQLite 模拟数据**。
- 不连接银行账户、支付网络、真实商户或真实资金。
- 不包含真实 API Key、用户资料、银行数据、数据库或会话密钥。
- 模型只接收本次输入与固定提取提示词，不接收账户余额和历史付款。
- 最低保留余额只约束经过本模块的模拟付款，不能限制其他渠道支出。
- 风险分数是用于界面演示的规则，不是训练得到的反欺诈模型。
- 当前为单客户本地原型，不具备生产身份认证、商户核验、灾备或多租户隔离能力。

更多说明见 [SECURITY.md](SECURITY.md) 和 [docs/validation.md](docs/validation.md)。

## 团队与 AI 使用

本项目由三人共同完成。代码、规则、测试设计、策划书和演示材料属于团队协作成果；蔡小诚主要负责验证、边界案例、持久化检查和结果整理。公开仓库的整理、文档润色、测试复核与发布准备使用了生成式 AI 辅助，详见 [AI_USE_DECLARATION.md](AI_USE_DECLARATION.md)。

## 目录

```text
intent-shield/
|-- README.md
|-- README_EN.md
|-- TEAM.md
|-- CONTRIBUTIONS.md
|-- AI_USE_DECLARATION.md
|-- SECURITY.md
|-- app.py
|-- ai_client.py
|-- batch_parser.py
|-- batch_service.py
|-- diagnostics.py
|-- intent_parser.py
|-- intent_shield.py
|-- config.json
|-- .env.example
|-- data/README.md
|-- docs/
|-- static/
|-- templates/
`-- tests/
```

## 个人作品集说明

这个仓库展示的重点不是“接入了大模型”本身，而是：

1. 如何把模型的建议限制为草案；
2. 如何把客户确认转成可复核的执行条件；
3. 如何用边界案例与故障场景验证规则；
4. 如何清楚说明合作贡献、测试证据和原型限制。

项目作者主页：[CaiXiaocheng-Stephy](https://github.com/CaiXiaocheng-Stephy)
