import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from cow_agent import dashboard, usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / ".cow-usage.json"

    def report(self, value):
        self.path.write_text(json.dumps(value, indent=2))
        return usage.read_usage(self.path)

    def test_generic_and_claude(self):
        data = dict(provider="custom", input_tokens=120, output_tokens=0, cost_usd=0)
        self.assertEqual(self.report(dict(data, command="secret")), data)
        report = self.report({"type": "result", "total_cost_usd": 0.003,
                              "usage": {"input_tokens": 50, "output_tokens": 7,
                                        "cache_read_input_tokens": 15}})
        self.assertEqual(report, dict(provider="claude", input_tokens=50, output_tokens=7,
                                      cost_usd=0.003))
        self.assertEqual(self.report({"usage": {"prompt_tokens": 4, "completion_tokens": 2}}),
                         dict(provider=None, input_tokens=4, output_tokens=2, cost_usd=None))

    def test_codex_jsonl(self):
        events = [
            {"type": "thread.started", "thread_id": "private"},
            {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 7}},
            {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3,
                                                 "cached_input_tokens": 3}},
        ]
        self.path.write_text("\n".join(map(json.dumps, events)) + "\n")
        self.assertEqual(usage.read_usage(self.path),
                         dict(provider="codex", input_tokens=57, output_tokens=10, cost_usd=None))
        self.assertEqual(self.report(events[1])["input_tokens"], 50)
        with self.path.open("w") as stream:
            for count in (30, 80, 80):
                info = {"total_token_usage": {"input_tokens": count}}
                payload = {"type": "token_count", "info": info}
                print(json.dumps({"type": "event_msg", "payload": payload}), file=stream)
        self.assertEqual(usage.read_usage(self.path)["input_tokens"], 80)

    def test_gemini(self):
        models = {"first": {"tokens": {"input": 2, "prompt": 6, "candidates": 7}},
                  "second": {"tokens": {"prompt": 14, "candidates": 5}}}
        expected = dict(provider="gemini", input_tokens=20, output_tokens=12, cost_usd=None)
        self.assertEqual(self.report({"stats": {"models": models}}), expected)
        self.assertEqual(self.report({"usageMetadata": {"promptTokenCount": 20,
                                                        "candidatesTokenCount": 12}}), expected)
        self.assertEqual(self.report({"type": "result", "stats": {"input_tokens": 20,
                                                                  "output_tokens": 12}}), expected)

    def test_missing_malformed_and_out_of_range(self):
        self.assertEqual(usage.read_usage(self.path), {})
        for value in (b"", b"[]", b"null", b"bad", b"\xff", b"[" * 2000,
                      b'{"input_tokens":' + b"1" * 10000 + b"}"):
            self.path.write_bytes(value)
            self.assertEqual(usage.read_usage(self.path), {})
        for bad in (True, -1, "2", float("inf"), float("nan"), 2**63, [], {}):
            self.assertEqual(self.report({"input_tokens": bad, "cost_usd": bad}), {})
        self.assertEqual(self.report({"provider": "<script>", "input_tokens": 0.5,
                                      "output_tokens": 0, "cost_usd": -1}),
                         dict(provider=None, input_tokens=None, output_tokens=0, cost_usd=None))
        with self.path.open("wb") as stream:
            stream.write(b'{"input_tokens": 1}')
            stream.seek(usage.MAX_BYTES)
            stream.write(b" ")
        self.assertEqual(usage.read_usage(self.path), {})

    def test_linked_files_and_non_regular_files(self):
        target = self.path.with_name("target")
        target.write_text('{"input_tokens": 5}')
        self.path.symlink_to(target)
        self.assertEqual(usage.read_usage(self.path), {})
        self.path.unlink()
        os.link(target, self.path)
        self.assertEqual(usage.read_usage(self.path), {})
        self.path.unlink()
        link = self.path.with_name("work")
        link.symlink_to(self.path.parent, target_is_directory=True)
        self.assertEqual(usage.read_usage(link / target.name), {})
        self.assertEqual(usage.read_usage(self.path.parent), {})
        os.mkfifo(self.path)
        self.assertEqual(usage.read_usage(self.path), {})


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.task = dict(number=1, state="completed", attempt=1, exit_code=0,
                         started=100, finished=110, provider="custom", input_tokens=7,
                         output_tokens=0, cost_usd=0.05, command=["secret"], pid=999)
        batch = dict(id="batch-1", base="a" * 40, source="</script><img src=x>",
                     command_hash="secret", options={"api_key": "secret"}, state="running",
                     created=100, updated=110, count=2, jobs=1,
                     tasks=[self.task, dict(number=2, state="running", attempt=1, started=110)])
        history = patch.object(dashboard, "list_batches", return_value=[batch])
        self.history = history.start()
        self.addCleanup(history.stop)

    def test_once(self):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(dashboard, "Dashboard") as server:
            self.assertEqual(dashboard.main(["--once", "--output", "~/cow-history"]), 0)
        server.assert_not_called()
        self.history.assert_called_once_with((Path.home() / "cow-history").resolve())
        self.assertNotIn("secret", output.getvalue())
        data = json.loads(output.getvalue())
        self.assertEqual(data["states"], {"running": 1, "completed": 1})
        self.assertEqual(data["usage"], dict(input_tokens=7, output_tokens=0, cost_usd=0.05))
        self.assertEqual(data["reports"]["cost_usd"], 1)
        self.assertNotIn("pid", data["batches"][0]["tasks"][0])
        self.assertIsNone(data["batches"][0]["tasks"][1]["cost_usd"])
        self.assertGreaterEqual(data["system"]["disk_free_bytes"], 0)
        self.assertEqual(len(data["system"]["load_average"]), 3)

    def test_empty_and_missing_system_data(self):
        self.history.return_value = []
        with patch("os.getloadavg", side_effect=OSError), patch("shutil.disk_usage", side_effect=OSError):
            data = dashboard.snapshot(Path.cwd())
        self.assertEqual(data["tasks"], 0)
        self.assertIsNone(data["usage"]["cost_usd"])
        self.assertEqual(data["system"], {"load_average": None, "disk_free_bytes": None})
        self.assertNotIn("load_average", dashboard.Metrics().render(data))

    def test_interrupted_batch_has_no_live_tasks(self):
        batch = self.history.return_value[0]
        batch["state"] = "interrupted"
        data = dashboard.snapshot(Path.cwd())
        self.assertEqual(data["states"], {"completed": 1, "interrupted": 1})
        self.assertEqual(batch["tasks"][1]["state"], "running")

    def start(self):
        server = dashboard.Dashboard(Path.cwd(), 0)
        self.addCleanup(server.server_close)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.port = server.server_port
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

    def request(self, path, headers=None, method="GET", duplicate_host=False):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            if duplicate_host:
                connection.putrequest(method, path)
                connection.putheader("Host", "invalid.example")
                connection.endheaders()
            else:
                connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read().decode()
        finally:
            connection.close()

    def test_origin_rebinding_and_read_only(self):
        self.start()
        for headers in ({"Host": "attacker.example"}, {"Host": "127.0.0.1:1"},
                        {"Origin": "null"}, {"Origin": "http://attacker.example"},
                        {"Referer": "https://attacker.example/"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            self.assertEqual(self.request("/api/status", headers)[0], 403)
        self.assertEqual(self.request("/metrics", duplicate_host=True)[0], 403)
        self.assertEqual(self.request("/../jobs.db")[0], 404)
        self.assertEqual(self.request("/api/status", method="POST")[0], 501)
        self.history.assert_not_called()

    def test_live_views_and_metrics(self):
        self.start()
        status, headers, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("<img", page)
        self.assertNotIn("https://", page)
        script = self.request("/app.js")[2]
        self.assertIn("textContent", script)
        self.assertNotIn("innerHTML", script)
        self.assertIn("setTimeout(refresh", script)
        origin = f"http://127.0.0.1:{self.port}"
        status, headers, body = self.request("/api/status", {"Origin": origin})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertNotIn("secret", body)
        self.assertEqual(json.loads(body)["tasks"], 2)
        for _ in range(2):
            metrics = self.request("/metrics")[2]
            self.assertIn("# TYPE cow_agent_input_tokens_total counter", metrics)
            self.assertIn("cow_agent_input_tokens_total 7\n", metrics)
            self.assertIn("cow_agent_cost_usd_total 0.05\n", metrics)
            self.assertIn('cow_agent_tasks{state="running"} 1\n', metrics)
            self.assertNotIn("secret", metrics)
        self.task.update(attempt=2, input_tokens=9)
        self.assertIn("cow_agent_input_tokens_total 16\n", self.request("/metrics")[2])
        self.history.return_value = []
        self.assertIn("cow_agent_input_tokens_total 16\n", self.request("/metrics")[2])
        self.assertEqual(json.loads(self.request("/api/status")[2])["tasks"], 0)


if __name__ == "__main__":
    unittest.main()
