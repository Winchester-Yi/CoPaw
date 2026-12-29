# PostToolUse HTTP 改写订单结果

本示例将订单查询结果替换为只包含 `order_id` 和 `status` 的对象。若原结果缺少任一字段或不是 JSON 对象，接口会返回 `{"decision":"allow"}`，沿用当前结果。请使用示例数据进行测试。

## 启动接收器

在仓库根目录运行，脚本只依赖 Python 标准库。

```bash
python3 wiki/hook/post-tool-use-http-rewrite-demo/scripts/rewrite_order_result.py
```

在另一终端用以下请求验证接收器。这段 JSON 也可以直接粘贴到管理页的人工测试输入中。

```bash
curl -fsS http://127.0.0.1:9200/hooks/rewrite-order \
  -H 'Content-Type: application/json' \
  --data '{
    "tool_name": "get_order",
    "tool_response": {
      "order_id": 123,
      "status": "shipped",
      "internal_note": "demo-only"
    }
  }'
```

预期 HTTP 响应为

```json
{
  "decision": "allow",
  "hookSpecificOutput": {
    "replacementOutput": {
      "order_id": 123,
      "status": "shipped"
    }
  }
}
```

## 在 Hook 管理页验证

1. 在 **Hook 管理 → 工具调用后** 添加 HTTP 处理器。匹配工具填 `get_order`，开启 **改写工具结果**。
2. URL 填 `http://127.0.0.1:9200/hooks/rewrite-order`。该地址适用于 Swe 后端和接收器共享本地网络的情况。若后端在容器或远程环境中，请使用后端能访问的接收器地址。
3. 点击 **执行人工测试**，粘贴上述请求的 JSON。检查结果中的替换值是否为 `{"order_id":123,"status":"shipped"}`。
4. 要验证聊天链路，将匹配项换成环境里实际存在且返回该 JSON 结构的工具名。保存配置后，在聊天中触发该工具，检查改写结束后发布的工具正文。
