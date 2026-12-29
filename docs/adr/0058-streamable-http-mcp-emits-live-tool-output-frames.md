# Streamable HTTP MCP emits live tool output frames

`streamable_http` MCP tools can stream incremental text through the existing **Tool Output Frame** presentation stream. For each SSE `data` payload, the client extracts strings from `result.content[*].text` in array order. It appends raw text in frame order without inserting separators. Progress and keepalive events refresh the call timeout. A later SSE event releases the buffered result as a live delta. The final tool result includes the accumulated text and the terminal frame's text once. A single successful result retains its original content blocks.

If the stream ends without a complete result, the Agent receives an incomplete result with the available partial output. MCP errors and a terminal business `returnCode` other than `SUC0000` produce failed tool results with the available partial output and error details.
