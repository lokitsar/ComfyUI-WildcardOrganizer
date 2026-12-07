"""Regression checks for provider payload isolation and Prompt Line Queue compatibility."""
import importlib.util
import json
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

PACK = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("wildcard_pack_test", PACK / "__init__.py")
pack = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pack
spec.loader.exec_module(pack)
llm = sys.modules[spec.name + ".llm_wildcards"]
queue = sys.modules[spec.name + ".nodes"]


class Generation(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(sys.modules, {"folder_paths": types.SimpleNamespace(get_user_directory=lambda: tmp)}))
        self.calls = []
        self.answers = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                assert self.path == "/v1/models"
                self.reply({"data": [{"id": "local-test"}]})

            def do_POST(self):
                assert self.path == "/v1/chat/completions"
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.calls.append(body)
                if hasattr(owner, "slow_request"):
                    owner.slow_request.set()
                    self.connection.settimeout(5)
                    if self.connection.recv(1) == b"":
                        owner.disconnected.set()
                    return
                answer = owner.answers.pop(0) if owner.answers else f"choice {len(owner.calls)}"
                self.reply({"choices": [{"message": {"content": answer}}]})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.args = dict(provider="KoboldCpp", local_base_url=f"http://127.0.0.1:{server.server_port}/v1", model="")

    def test_wildcard_isolation_and_restart(self):
        node = pack.NODE_CLASS_MAPPINGS["LLMWildcard"]()
        self.answers = ["amber", " AMBER ", "blue"]
        prompt = "SECRET {{eye color}} / {{eye color}}"
        self.assertEqual(node.generate(prompt, **self.args)["result"], ("SECRET amber / amber",))
        self.assertEqual(type(node)().generate(prompt, **self.args)["result"], ("SECRET blue / blue",))
        self.assertEqual(len(self.calls), 3)
        self.assertNotIn("SECRET", json.dumps(self.calls))
        fields = json.loads(self.calls[-1]["messages"][1]["content"])
        self.assertEqual(fields["recent"], ["amber"])
        self.assertEqual(fields["category"], "eye color")
        self.assertTrue(fields["examples"])

    def test_stop_closes_inflight_request_and_ends_batch(self):
        self.slow_request = threading.Event()
        self.disconnected = threading.Event()

        class Stopped(BaseException):
            pass

        def check_stop():
            if self.slow_request.is_set():
                raise Stopped()

        management = types.SimpleNamespace(throw_exception_if_processing_interrupted=check_stop)
        with patch.dict(sys.modules, {"comfy.model_management": management}), self.assertRaises(Stopped):
            llm.LLMPromptVariations().generate("A sailboat.", **self.args, mode=llm.WHOLE, count=10)
        self.assertTrue(self.disconnected.wait(1), "Provider socket remained open after Stop")
        self.assertEqual(len(self.calls), 1)
        with llm.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recent").fetchone()[0], 0)

    def test_selection_batch_isolation_and_queue(self):
        node = llm.LLMPromptVariations()
        prompt = "SECRET  {{eye color|original eyes}}\n--{{hair style|other phrase}}."
        result = node.generate(prompt, **self.args, mode=llm.SELECTED, count=20)
        first, lines = result["result"]
        self.assertEqual(first, "SECRET  choice 1\n--choice 2.")
        parsed = queue._prompt_lines(lines)
        self.assertEqual(len(set(parsed)), 20)
        self.assertEqual(parsed[-1], "SECRET  choice 39 --choice 40.")
        self.assertEqual(result["ui"]["text"], [lines])
        self.assertNotIn("SECRET", json.dumps(self.calls))
        for payload in self.calls:
            fields = json.loads(payload["messages"][1]["content"])
            other = "other phrase" if fields["category"] == "eye color" else "original eyes"
            self.assertNotIn(other, json.dumps(payload))
        with llm.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recent WHERE scope LIKE 'variation:%'").fetchone()[0], 20)

    def test_verbose_wildcard_and_old_history_stay_out_of_payloads(self):
        scene = "An elaborate portrait in a sunny meadow with a lace collar and distant yellow flowers."
        with llm.database() as db:
            llm.remember(db, "category:eye color", scene, 5)
        self.answers = [scene, "amber", "braided crown"]
        node = llm.LLMPromptVariations()
        result = node.generate("PRIVATE {{eye color}} / {{hair style}}", **self.args, mode=llm.SELECTED,
                               count=1, additional_rules="PRIVATE whole-prompt rule")
        self.assertEqual(result["result"][0], "PRIVATE amber / braided crown")
        self.assertEqual(len(self.calls), 3)
        for i, call in enumerate(self.calls):
            raw = json.dumps(call)
            self.assertNotIn("PRIVATE", raw)
            self.assertNotIn(scene, raw)
            self.assertNotIn(llm.VISUAL_RULES, raw)
            fields = json.loads(call["messages"][1]["content"])
            self.assertEqual(fields["category"], "eye color" if i < 2 else "hair style")
            self.assertNotIn("prompt", fields)

        self.answers = [scene] * 4
        with self.assertRaisesRegex(ValueError, "Wildcard 'eye color'"):
            node.generate("PRIVATE {{eye color}}", **self.args, mode=llm.SELECTED, count=1)

    def test_combined_markers(self):
        node = pack.NODE_CLASS_MAPPINGS["LLMPromptVariations"]()
        prompt = "PRIVATE {{outdoor setting}} / {{hair style|braids}}."
        self.answers = ["orchard", "bob", "shore", "a rewritten prompt"]
        first, lines = node.generate(prompt, **self.args, mode=llm.SELECTED, count=1)["result"]
        self.assertEqual((first, lines), ("PRIVATE orchard / bob.",) * 2)
        self.assertNotIn("PRIVATE", json.dumps(self.calls))
        self.assertNotIn("braids", json.dumps(self.calls[0]))
        node.generate(prompt, **self.args, mode=llm.WHOLE, count=1)
        self.assertEqual(json.loads(self.calls[-1]["messages"][1]["content"])["prompt"], "PRIVATE shore / braids.")

    def test_connected_string_supplies_whole_prompt(self):
        node = llm.LLMPromptVariations()
        kind, options = node.INPUT_TYPES()["optional"]["prompt_input"]
        self.assertEqual(kind, "STRING")
        self.assertTrue(options["forceInput"])
        args = dict(**self.args, mode=llm.WHOLE, count=1, additional_rules="Vary only the color.")
        self.answers = ["A blue boat."] * 2
        result = node.generate("Unused editor text", **args, prompt_input="A red boat.")
        self.assertEqual(result["result"][0], "A blue boat.")
        fields = json.loads(self.calls[0]["messages"][1]["content"])
        self.assertEqual(fields["prompt"], "A red boat.")
        self.assertEqual(fields["additional_rules"], args["additional_rules"])
        self.assertNotIn("Unused editor text", json.dumps(self.calls))
        with self.assertRaisesRegex(ValueError, "connected prompt_input is empty"):
            node.generate("Unused editor text", **args, prompt_input=" ")
        self.assertEqual(len(self.calls), 1)

    def test_whole_prompt_rules_and_retries(self):
        node = llm.LLMPromptVariations()
        source = "A red sailboat floats beside the stone pier at dawn."
        rules = "Keep the boat and camera angle. Vary the sail color."
        valid = "A yellow sailboat floats beside the stone pier at dawn."
        self.answers = ["A boat.", "A blue sailboat beside the stone pier with no people.", valid]
        result = node.generate(source, **self.args, mode=llm.WHOLE, count=1, additional_rules=rules)
        self.assertEqual(result["result"][0], valid)
        self.assertEqual(len(self.calls), 3)
        for call in self.calls:
            system, user = call["messages"]
            self.assertIn(llm.VISUAL_RULES, system["content"])
            fields = json.loads(user["content"])
            self.assertEqual(fields["word_range"], [8, 12])
            self.assertEqual(fields["additional_rules"], rules)
        self.assertIn("exclusion", fields["correction"])
        node.generate("Private {{eye color}}", **self.args, mode=llm.SELECTED, count=1, additional_rules=rules)
        self.assertNotIn(rules, json.dumps(self.calls[-1]))

    def test_whole_mode_and_nano_auth(self):
        node = llm.LLMPromptVariations()
        prompt = "FULL PROMPT"
        node.generate(prompt, **self.args, mode=llm.WHOLE, count=2)
        self.assertIn(prompt, json.dumps(self.calls))
        node.generate("Fixed {{eye color|gray eyes}}.", **self.args, mode=llm.WHOLE, count=1)
        self.assertEqual(json.loads(self.calls[-1]["messages"][1]["content"])["prompt"], "Fixed gray eyes.")
        with self.assertRaises(ValueError):
            node.generate(prompt, **self.args, mode=llm.SELECTED, count=1)
        with patch.dict("os.environ", {"NANOGPT_API_KEY": "test-key"}), patch.object(llm, "provider_json") as post:
            post.return_value = {"choices": [{"message": {"content": "new shade"}}]}
            llm.LLMWildcard().generate("PRIVATE {{eye color}}", "NanoGPT", self.args["local_base_url"], "test-model")
            self.assertEqual(post.call_args.args[:3], ("POST", "https://nano-gpt.com/api/v1/chat/completions", {"Authorization": "Bearer test-key"}))
            self.assertNotIn("PRIVATE", json.dumps(post.call_args.args[3]))

    def test_long_variation_and_multiline_fallback(self):
        source = "A red sailboat.\n" + "Tall grasses line the shore. " * 149 + "Four gulls circle overhead."
        self.assertEqual(len(llm.WORDS.findall(source)), 752)
        self.answers = [json.dumps([{"find": "red sailboat", "replace": "green sailboat"}])]
        node = llm.LLMPromptVariations()
        args = dict(**self.args, mode=llm.WHOLE, count=1)
        first, lines = node.generate(source, **args)["result"]
        self.assertEqual(first, source.replace("red sailboat", "green sailboat").replace("\n", " "))
        self.assertEqual(lines, first)
        self.assertEqual(len(self.calls), 1)
        self.answers = ["invalid JSON", '[{"find":"shore","replace":"bank"}]', source.replace("red sailboat", "blue sailboat")]
        fallback = node.generate(source, **args)["result"][0]
        self.assertEqual(fallback, first.replace("green sailboat", "blue sailboat"))
        self.assertEqual(len(self.calls), 4)


class CategoryRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_save_and_reload(self):
        routes = web.RouteTableDef()
        llm.register_routes(routes)
        app = web.Application()
        app.add_routes(routes)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {
            "folder_paths": types.SimpleNamespace(get_user_directory=lambda: tmp)
        }):
            async with TestClient(TestServer(app)) as client:
                url = "/lokitsar/llm-wildcards/categories"
                category = dict(name="cloud type", instruction="Choose a cloud.", examples="cirrus", depth=12)
                self.assertEqual((await client.post(url, json=category)).status, 200)
                self.assertIn(category, await (await client.get(url)).json())
                self.assertEqual((await client.post(url, json={**category, "depth": 0})).status, 400)

    async def test_saved_key_and_model_discovery(self):
        routes = web.RouteTableDef()
        llm.register_routes(routes)
        app = web.Application()
        app.add_routes(routes)
        base = "/lokitsar/llm-wildcards/"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {
            "folder_paths": types.SimpleNamespace(get_user_directory=lambda: tmp)
        }), patch.dict("os.environ", {"NANOGPT_API_KEY": ""}):
            async with TestClient(TestServer(app)) as client:
                self.assertEqual(await (await client.get(base + "connection")).json(), {"has_key": False})
                response = await client.post(base + "key", json={"key": "fixture-key"})
                self.assertEqual(await response.json(), {"has_key": True})
                self.assertEqual(await (await client.get(base + "connection")).json(), {"has_key": True})
                with patch.object(llm, "provider_json") as get:
                    get.return_value = {"data": [{"id": "one"}, {"id": "two"}]}
                    for provider, endpoint in llm.PROVIDERS.items():
                        response = await client.post(base + "models", json={"provider": provider})
                        self.assertEqual(await response.json(), {"models": ["one", "two"]})
                        expected = {"Authorization": "Bearer fixture-key"} if provider == "NanoGPT" else {}
                        self.assertEqual(get.call_args.args, ("GET", endpoint + "/models", expected))
                chat = llm.Chat("NanoGPT", "", "two")
                with patch.object(llm, "provider_json") as post:
                    post.return_value = {"choices": [{"message": {"content": "blue"}}]}
                    self.assertEqual(chat.ask("Choose a color", {}), "blue")
                    self.assertEqual(post.call_args.args[3]["model"], "two")
                    self.assertEqual(post.call_args.args[2]["Authorization"], "Bearer fixture-key")


if __name__ == "__main__":
    unittest.main()
