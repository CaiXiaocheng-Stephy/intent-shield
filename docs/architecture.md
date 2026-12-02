# 系统架构

## 目标

系统把自然语言付款要求限制为“客户可核对的草案”，并把客户确认后的执行交给确定性规则和 SQLite 模拟账本。模型不直接扣款。

## 请求链路

```mermaid
sequenceDiagram
    participant U as 客户
    participant W as Flask 工作台
    participant AI as 外部 AI 接口
    participant V as 本地校验
    participant L as SQLite 模拟账本

    U->>W: 输入多笔付款要求
    W->>AI: 本次原话 + 固定提取提示词
    AI-->>W: 结构化付款草案
    W->>V: 检查字段、金额和逐字证据
    V-->>W: 草案或具体失败原因
    W-->>U: 展示全部计划与共同条件
    U->>W: 一次核对并明确确认
    W->>L: 保存确认快照与授权
    loop 按原顺序逐笔
        W->>L: 最新余额、预算和授权状态核验
        alt 通过
            L-->>W: 扣减模拟余额并记录
        else 拒绝或暂停
            L-->>W: 不扣款并记录原因
        end
    end
    W-->>U: 逐笔结果、余额和可导出事件
```

## 关键模块

### `app.py`

- 创建 Flask 应用和测试配置；
- 提供会话、批次、确认、恢复、取消和导出接口；
- 设置 CSRF 校验、Cookie 属性、CSP 与 `no-store`；
- 默认仅监听 `127.0.0.1`。

### `ai_client.py`

- 调用 OpenAI 兼容的 Chat Completions 接口；
- 限制远程协议为 HTTPS，本机测试允许回环地址；
- 处理超时、HTTP 错误、超大响应和截断输出；
- 不把 API Key 写入响应、日志或前端。

### `batch_parser.py` 与 `diagnostics.py`

- 检查模型返回的固定 JSON 结构；
- 核对金额、日期和收款人是否有逐字原文证据；
- 发现缺失、否定、重复、未来日期、多币种和不支持条件；
- 给出字段路径、实际值、期望格式和修正建议。

### `batch_service.py`

- 生成并保存一次性确认快照；
- 校验计划数量和顺序；
- 执行共享预算、账单标识和逐笔状态控制；
- 使用事务保存确认、付款、进度和事件；
- 支持已完成批次重放与中断后恢复。

### `intent_shield.py`

- 管理授权、模拟余额和付款记录；
- 金额以整数分存储；
- 在付款前重新检查授权、对象、金额、预算与余额；
- 提供幂等请求编号、暂停、关闭和替代处理。

### 前端

- `templates/index.html` 定义工作台结构；
- `static/app.js` 驱动草案、核对、确认、恢复、导出和诊断交互；
- `static/style.css` 提供桌面与移动端响应式布局。

## 数据模型

主要表包括：

- `account`：单一模拟账户余额；
- `authorization`：客户确认的授权条件与已用额度；
- `payment`：每笔付款的请求、核验结果和余额变化；
- `batch`：批次状态、确认时间和预算；
- `batch_plan`：确认后的逐笔计划与执行状态；
- `batch_event`：草案、确认、执行和恢复事件。

运行时数据只保存在 `data/batch.sqlite3`，不进入 Git。
