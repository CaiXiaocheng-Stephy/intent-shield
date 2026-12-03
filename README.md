# 意图盾 Intent Shield

[中文](README.md) | [English](README_EN.md) | [技术架构](docs/architecture.md) | [验证记录](docs/validation.md) | [个人贡献](CONTRIBUTIONS.md) | [AI 使用声明](AI_USE_DECLARATION.md)

![状态](https://img.shields.io/badge/status-local_prototype-0f766e?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1-000000?style=flat-square&logo=flask)
![测试](https://img.shields.io/badge/tests-116_passed-2f855a?style=flat-square)

> **AI 只生成付款草案；客户一次确认后，由确定性规则逐笔核验并执行本地模拟付款。**

意图盾是一个面向银行 AI 助手场景的本地原型。它把一句自然语言中的多笔账单付款需求，转换为可核对、可约束、可追溯的模拟付款批次。项目不连接真实银行、支付网络或真实资金。

![意图盾批量付款工作台](docs/interface-preview.png)

<p align="center"><sub>批量付款工作台预览；未配置 AI 时仍可使用手工模式完成演示。</sub></p>

> [!IMPORTANT]
> 这是 **2026 年“工行杯”三人合作项目**，不是个人独立开发项目。团队成员为蔡小誠、李林曄、左子怡。合作边界、团队分工和本人贡献见 [TEAM.md](TEAM.md) 与 [CONTRIBUTIONS.md](CONTRIBUTIONS.md)。

## 项目速览

| 维度 | 说明 |
|---|---|
| 要解决的问题 | “模型理解了付款要求”不等于“客户已经授权付款” |
| 核心设计 | AI 生成草案，客户一次确认，后端规则逐笔执行，模型不拥有资金权限 |
| 主要技术 | Python、Flask、SQLite、OpenAI 兼容接口、原生 JavaScript |
| 已实现能力 | 多需求拆解、证据校验、共享预算、最低余额、幂等、恢复和审计导出 |
| 验证记录 | 116 项 Python 测试、6 种前端 DOM/HTTP 联调场景、正常与保护路径演示 |
| 本人角色 | 验证与数据分析：测试执行、边界案例、持久化检查和结果整理 |
| 项目边界 | 单客户本地原型，不连接真实账户、商户或资金 |

## 快速导航

- 想了解项目价值：阅读[项目定位](#项目定位)与[核心流程](#核心流程)
- 想检查工程实现：阅读[技术架构](#技术架构)与[docs/architecture.md](docs/architecture.md)
- 想核对测试证据：阅读[验证结果](#验证结果)与[docs/validation.md](docs/validation.md)
- 想确认本人贡献：阅读[我的贡献](#我的贡献)与[CONTRIBUTIONS.md](CONTRIBUTIONS.md)
- 想了解合作与 AI 边界：阅读[TEAM.md](TEAM.md)与[AI_USE_DECLARATION.md](AI_USE_DECLARATION.md)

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

| 验证项目 | 记录结果 | 证明了什么 |
|---|---:|---|
| Python 自动化测试 | 116 / 116 通过 | 授权、预算、余额、幂等、并发、恢复、解析、诊断和 HTTP 接口符合测试预期 |
| 前端 DOM/HTTP 联调 | 6 / 6 场景通过 | 真实 HTML/JavaScript 与 Flask 接口能够完成完整、缺失、暂停、失败、诊断和反馈流程 |
| 正常批量演示 | 5,000 → 4,150 MOP | 依次支付 500、200、150 MOP 后余额正确 |
| 最低余额保护 | 首笔暂停且不扣款 | 余额 3,300 MOP、最低保留 4,000 MOP 时拒绝继续执行 |

原始输出见 [docs/python-test-results.txt](docs/python-test-results.txt) 与 [docs/frontend-test-results.txt](docs/frontend-test-results.txt)。Python 测试复现命令：

```powershell
python -m unittest discover -s tests -v
```

前端 DOM 测试需要 Node.js，并在 `tests/frontend` 中安装独立的测试依赖：

```powershell
cd tests\frontend
npm install
cd ..\..
python tests\frontend\run.py
```

这些结果证明规则实现和本地流程在记录条件下通过，不代表真实模型准确率、银行生产安全或真实付款能力。完整的“已证明 / 未证明”范围见 [docs/validation.md](docs/validation.md)。

## 数据与安全边界

- 付款、余额和授权均为**本地 SQLite 模拟数据**。
- 不连接银行账户、支付网络、真实商户或真实资金。
- 不包含真实 API Key、用户资料、银行数据、数据库或会话密钥。
- 模型只接收本次输入与固定提取提示词，不接收账户余额和历史付款。
- 最低保留余额只约束经过本模块的模拟付款，不能限制其他渠道支出。
- 风险分数是用于界面演示的规则，不是训练得到的反欺诈模型。
- 当前为单客户本地原型，不具备生产身份认证、商户核验、灾备或多租户隔离能力。

更多说明见 [SECURITY.md](SECURITY.md) 和 [docs/validation.md](docs/validation.md)。

## 我的贡献

蔡小誠在本项目中主要负责**验证与数据分析**，不把团队代码描述为个人独立实现。主要工作包括：

- 运行已有自动化测试，记录实际输出与运行条件；
- 围绕未确认付款、正常付款、收款人不符、超预算、最低余额、重复请求、暂停后处理、授权撤销或过期等核心路径进行检查；
- 核对否定付款、缺失金额、零金额等易错输入，确认拒绝或暂停时不扣款；
- 检查应用重启后的模拟余额、批次状态和记录持久化；
- 整理结果表、截图与样例 JSON，并在文档中区分设计目标、实际结果和待验证事项。

更多证据与职责边界见 [CONTRIBUTIONS.md](CONTRIBUTIONS.md)。

## 团队与 AI 使用

本项目由三人共同完成。代码、规则、测试设计、策划书和演示材料属于团队协作成果：李林曄主要负责技术实现与产品规则，蔡小誠主要负责验证与数据分析，左子怡主要负责策划书与业务分析。详细分工见 [TEAM.md](TEAM.md)。

公开仓库的整理、文档润色、测试复核与发布准备使用了生成式 AI 辅助，详见 [AI_USE_DECLARATION.md](AI_USE_DECLARATION.md)。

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
