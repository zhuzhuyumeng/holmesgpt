"""Exercise installed HolmesGPT and its real read-only tool against a local fake LLM.

No external API calls or Feishu messages are sent by this test.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

requests = []


class FakeLLM(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        requests.append(body)
        tools = body.get("tools", [])
        names = [item["function"]["name"] for item in tools]
        expected = "get_ai_gateway_process_health"
        assert names == [expected], names
        tool_messages = [msg for msg in body["messages"] if msg.get("role") == "tool"]
        if not tool_messages:
            message = {"role": "assistant", "content": None, "tool_calls": [{"id": "smoke_call_1", "type": "function", "function": {"name": expected, "arguments": "{}"}}]}
            reason = "tool_calls"
        else:
            assert "ActiveState=active" in str(tool_messages), tool_messages
            message = {"role": "assistant", "content": "SMOKE_OK: 已查询网关进程状态；合成测试错误来自上游。"}
            reason = "stop"
        result = {"id": "smoke-completion", "object": "chat.completion", "created": 1793853000, "model": "gpt-4.1", "choices": [{"index": 0, "message": message, "finish_reason": reason}], "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230}}
        data = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    with tempfile.TemporaryDirectory() as folder:
        config = json.loads(Path("/etc/holmes-gateway-monitor/holmes.json").read_text())
        config.update(model="openai/gpt-4.1", api_base=f"http://127.0.0.1:{server.server_port}/v1")
        config_file = Path(folder) / "holmes.json"
        config_file.write_text(json.dumps(config))
        output = Path(folder) / "result.json"
        env = dict(os.environ, OPENAI_API_KEY="smoke-test-not-a-real-key", LITELLM_LOCAL_MODEL_COST_MAP="True", ROBUSTA_AI="false", ENABLE_TELEMETRY="false", HOLMES_CONFIGPATH_DIR=folder, NO_COLOR="1", OVERRIDE_MAX_OUTPUT_TOKEN="1800", LLM_REQUEST_TIMEOUT="15")
        result = subprocess.run(["/opt/holmesgpt-venv/bin/holmes", "ask", "合成测试：上游返回500，请用只读工具检查网关进程状态。", "--config", str(config_file), "--no-interactive", "--no-echo", "--max-steps", "3", "--json-output-file", str(output)], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=75)
        if result.returncode or not output.exists():
            raise RuntimeError((result.stdout + result.stderr)[-6000:])
        response = json.loads(output.read_text())
        assert "SMOKE_OK" in response["result"], response
        assert len(requests) == 2, len(requests)
        print(json.dumps({"holmes_cli": "passed", "real_read_only_tool": "passed", "llm_requests_to_local_mock": len(requests), "external_notifications": 0}))
finally:
    server.shutdown()
