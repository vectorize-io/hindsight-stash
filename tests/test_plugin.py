import json
import unittest
from unittest import mock

import stash_source_hindsight as hs
from stash_source_hindsight._sdk import Failure

BASE = "https://h.example/v1/default/banks/coding-agent%3A%3Arepo"

TREE = {"roots": [
    {"id": "kp-top", "kind": "page", "name": "Overview", "timestamp": "2026-11-12T13:22:47+00:00"},
    {"id": "kf-ops", "kind": "folder", "name": "Ops/Infra", "children": [
        {"id": "kp-deploy", "kind": "page", "name": "Deploying the API"}]},
    {"id": "kf-bad", "kind": "folder", "name": "..", "children": [
        {"id": "kp-hidden", "kind": "page", "name": "Hidden"}]}]}

EXPORT = {"files": [
    {"path": "index.md", "content": "# Pages"},
    {"path": "kp-top.md", "content": '---\nid: "kp-top"\n---\n\n# Overview\n\nbody'},
    {"path": "kp-deploy.md", "content": "# Deploy"},
    {"path": "kp-hidden.md", "content": "# Hidden"},
    {"path": "kp-top.log.md", "content": "refreshed"}]}

OBSERVATIONS = {"path": "", "files": [
    {"path": "index.md", "content": "* [Gemma](./gemma/index.md)\n* [misc](./misc.md)"}],
    "folders": [{"path": "gemma", "files": [
        {"path": "gemma/index.md", "content": "* [vLLM](./vllm.md)"},
        {"path": "gemma/vllm.md",
         "content": "**Related:** [postgres](../postgres.md)\n\n- Gemma runs on vLLM",
         "observations": [{"updated_at": "2026-11-10T09:00:00Z"},
                          {"mentioned_at": "2026-11-11T09:00:00Z"}]}]},
        {"path": "..", "files": [{"path": "../escape.md", "content": "x"}]}]}


class Server:
    """Answers each URL from a table, and records each call."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, url, body=None):
        self.calls.append((url, body))
        answer = self.answers.get(url.split("?")[0])
        if isinstance(answer, list):
            answer = answer.pop(0)
        if answer is None or isinstance(answer, int):
            raise hs.failure(answer or 404, url)
        return answer


def bank(answers, **settings):
    server = Server(answers)
    state = hs.start({"bank": "coding-agent::repo", "url": "https://h.example", **settings}, {})
    state.call = server
    return state, server


def downloads():
    return {f"{BASE}/pages/tree": TREE, f"{BASE}/pages/export": EXPORT,
            f"{BASE}/observations/tree": OBSERVATIONS}


def records(state, scope=None):
    files, _ = hs.list_files(state, None, 1000, scope)
    return {r.id: r for r in files}


class Files(unittest.TestCase):
    def test_pages_and_memories_are_in_their_folders_and_bad_paths_are_left_out(self):
        state, _ = bank(downloads())
        found = records(state)
        self.assertEqual(
            {(r.dir, r.name) for r in found.values()},
            {("pages", "overview.md"), ("pages/ops-infra", "deploying-the-api.md"),
             ("memories", "index.md"), ("memories/gemma", "index.md"),
             ("memories/gemma", "vllm.md")})
        self.assertEqual(found["kp-top"].body, "# Overview\n\nbody")
        self.assertEqual(found["memories/gemma/vllm.md"].updated_at, "2026-11-11T09:00:00Z")

    def test_each_relative_link_of_the_tree_stays_as_the_server_wrote_it(self):
        state, _ = bank(downloads())
        found = records(state)
        self.assertEqual(found["memories/index.md"].body,
                         "* [Gemma](./gemma/index.md)\n* [misc](./misc.md)")
        self.assertIn("[postgres](../postgres.md)", found["memories/gemma/vllm.md"].body)

    def test_a_link_from_the_root_of_the_tree_becomes_relative(self):
        self.assertEqual(hs.relink("[a](/all.md) [v](/gemma/vllm.md)", ""),
                         "[a](./all.md) [v](./gemma/vllm.md)")
        self.assertEqual(hs.relink("[a](/all.md) [v](/gemma/vllm.md)", "gemma"),
                         "[a](../all.md) [v](./vllm.md)")

    def test_a_list_of_a_folder_gives_only_its_files_page_by_page(self):
        state, _ = bank(downloads())
        first, cursor = hs.list_files(state, None, 1, {"subtree": "memories/gemma"})
        rest, end = hs.list_files(state, cursor, 1, {"subtree": "memories/gemma"})
        self.assertEqual([r.id for r in first + rest],
                         ["memories/gemma/index.md", "memories/gemma/vllm.md"])
        self.assertIsNone(end)

    def test_a_refresh_of_every_file_downloads_the_bank_one_time(self):
        state, server = bank(downloads())
        for id in records(state):
            hs.get_file(state, id)
        self.assertEqual(len(server.calls), 3)

    def test_a_file_that_an_older_download_does_not_have_makes_one_more_download(self):
        state, server = bank(downloads())
        self.assertIsNone(hs.get_file(state, "kp-gone"))
        self.assertEqual(len(server.calls), 3, "a new download is not asked again")
        state.fresh_after = 0
        self.assertIsNone(hs.get_file(state, "kp-gone"))
        self.assertEqual(len(server.calls), 6)

    def test_an_old_server_serves_pages_under_knowledge_base_and_an_upgrade_is_found(self):
        page = {"id": "kp-top", "body": "", "markdown": "# Overview"}
        answers = {f"{BASE}/pages/tree": [404], f"{BASE}/knowledge-base/tree": [
            {"roots": [{"id": "kp-top", "kind": "page", "name": "Overview"}]}, 404],
            f"{BASE}/knowledge-base/pages/kp-top": page}
        state, server = bank(answers)
        self.assertEqual(records(state)["kp-top"].body, "# Overview")
        self.assertTrue(state.legacy)
        answers.update({f"{BASE}/pages/tree": TREE, f"{BASE}/pages/export": EXPORT,
                        f"{BASE}/observations/tree": OBSERVATIONS})
        state.fresh_after = 0
        self.assertIsNotNone(hs.get_file(state, "kp-deploy"))
        self.assertFalse(state.legacy)


class Search(unittest.TestCase):
    def hits(self, *ids):
        answers = downloads()
        answers[f"{BASE}/pages/search"] = {"results": [{"id": i, "score": 0.5} for i in ids]}
        return answers

    def test_a_search_keeps_the_rank_and_a_folder_keeps_only_its_pages(self):
        state, server = bank(self.hits("kp-deploy", "kp-top"))
        self.assertEqual([r.id for r, _ in hs.search(state, "a&b c", 5)], ["kp-deploy", "kp-top"])
        self.assertIn("q=a%26b+c&limit=5", server.calls[0][0])
        found = hs.search(state, "x", 5, {"subtree": "pages/ops-infra"})
        self.assertEqual([r.id for r, _ in found], ["kp-deploy"])

    def test_a_search_of_memories_finds_the_files_with_the_most_words_of_the_query(self):
        state, server = bank(self.hits("kp-top"))
        found = hs.search(state, "Gemma on vLLM", 5, {"subtree": "memories"})
        self.assertEqual([(r.id, score) for r, score in found],
                         [("memories/gemma/vllm.md", 1.0), ("memories/index.md", 0.5),
                          ("memories/gemma/index.md", 0.5)])
        self.assertFalse(any("search" in url for url, _ in server.calls))

    def test_a_search_of_all_gives_pages_and_memories_in_turns(self):
        state, _ = bank(self.hits("kp-deploy", "kp-top"))
        found = hs.search(state, "vllm", 3)
        self.assertEqual([r.id for r, _ in found],
                         ["kp-deploy", "memories/gemma/index.md", "kp-top"])

    def test_a_hit_that_the_copy_does_not_have_downloads_again(self):
        state, server = bank(self.hits("kp-new"))
        state.fresh_after = 0
        self.assertEqual(hs.search(state, "x", 5), [])
        self.assertEqual(len(server.calls), 7)


class Ingest(unittest.TestCase):
    TURNS = [{"id": "t1", "role": "user", "text": "Deploy it.", "at": "2026-11-12T10:00:00Z"},
             {"id": "t2", "role": "assistant", "text": "Done.", "at": "2026-11-12T10:01:00Z"}]

    def written(self, version, config=None, **settings):
        state, server = bank({"https://h.example/v1/version": version,
                              f"{BASE}/config": config or {"config": {}},
                              f"{BASE}/memories": {"success": True}}, actor="me", **settings)
        document = hs.ingest(state, "tok", "s1", self.TURNS)
        retained = [body for url, body in server.calls if url.endswith("/memories")]
        return state, document, retained

    def test_on_a_server_that_drops_a_repeated_operation_a_session_is_one_document(self):
        state, document, [body] = self.written({"api_version": "0.8.6"})
        item = body["items"][0]
        self.assertEqual(document, "stash::s1")
        self.assertEqual(item["update_mode"], "append")
        self.assertEqual(item["tags"], ["source:chat", "harness:stash", "actor:me"])
        self.assertTrue(body["async"])
        lines = [json.loads(line) for line in item["content"].splitlines()]
        self.assertEqual(lines[0]["content"], "REF-ID: stash::s1")
        self.assertEqual([line["role"] for line in lines[1:]], ["user", "assistant"])
        self.assertEqual(hs.ingest(state, "tok", "s1", self.TURNS), document)
        again = [b for u, b in state.call.calls if u.endswith("/memories")]
        self.assertEqual(again[0]["operation_id"], again[1]["operation_id"])

    def test_an_older_server_or_a_bank_without_document_text_gets_a_document_per_batch(self):
        _, document, [body] = self.written({"api_version": "0.8.5"})
        self.assertEqual(document, "stash::s1::tok")
        self.assertNotIn("update_mode", body["items"][0])
        _, document, _ = self.written({"api_version": "0.9.0"},
                                      {"config": {"store_document_text": False}})
        self.assertEqual(document, "stash::s1::tok")

    def test_a_version_that_does_not_answer_now_fails_the_batch_and_is_asked_again(self):
        state, server = bank({"https://h.example/v1/version": [503, {"api_version": "1.0.0"}],
                              f"{BASE}/config": {"config": {}}, f"{BASE}/memories": {}})
        with self.assertRaises(Failure) as error:
            hs.ingest(state, "tok", "s1", Ingest.TURNS)
        self.assertEqual(error.exception.kind, "unavailable")
        self.assertEqual(hs.ingest(state, "tok", "s1", Ingest.TURNS), "stash::s1")


class Config(unittest.TestCase):
    def test_a_bank_is_required_and_the_url_is_https_except_on_this_machine(self):
        with self.assertRaises(Failure):
            hs.start({}, {})
        with self.assertRaises(Failure):
            hs.start({"bank": "b", "url": "http://h.example"}, {})
        self.assertEqual(hs.start({"bank": "b", "url": "http://localhost:8888"}, {}).bank, "b")
        self.assertEqual(hs.start({"bank": "b"}, {"HINDSIGHT_API_KEY": "k"}).key, "k")

    def test_the_key_goes_in_the_authorization_header(self):
        state = hs.start({"bank": "b"}, {"HINDSIGHT_API_KEY": "k"})
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"{}"
            state.call("https://h.example/x")
        self.assertEqual(urlopen.call_args[0][0].get_header("Authorization"), "Bearer k")

    def test_the_plan_lists_the_first_files_of_each_folder(self):
        reply = hs.plugin.handle(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocol_version": 1, "settings": {"bank": "b"}}}))
        self.assertEqual(reply["result"]["capabilities"], ["list", "get", "search", "ingest", "plan"])
        plan = hs.plugin.handle(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "plan", "params": {}}))
        self.assertEqual(plan["result"]["directories"], ["pages", "memories"])


if __name__ == "__main__":
    unittest.main()
