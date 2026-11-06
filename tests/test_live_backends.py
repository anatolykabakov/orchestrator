import os
import tempfile
import unittest

from orchestrator_mvp.services import AiderCoder, QwenBackend
from orchestrator_mvp.services.aider_coder import _model_str


class TestModelStr(unittest.TestCase):
    def test_bare_qwen_gets_openai_prefix(self):
        self.assertEqual(_model_str("halogen-qwen3.8-flash-next"),
                         "openai/halogen-qwen3.8-flash-next")

    def test_provider_prefixes(self):
        self.assertEqual(_model_str("oai:qwen"), "openai/qwen")
        self.assertEqual(_model_str("ollama:llama3"), "ollama/llama3")
        self.assertEqual(_model_str("openrouter:x/y"), "openrouter/x/y")

    def test_already_has_slash_untouched(self):
        self.assertEqual(_model_str("openai/foo"), "openai/foo")


class TestAiderFiles(unittest.TestCase):
    def test_picks_existing_source_files_from_prompt(self):
        d = tempfile.mkdtemp(prefix="aider_")
        open(os.path.join(d, "foo.cpp"), "w").close()
        coder = AiderCoder("http://localhost:8080/v1", "m")
        files = coder._files("правь `foo.cpp`, а bar.cpp не существует", d)
        self.assertEqual(files, ["foo.cpp"])   # только реально существующий


class TestQwenBackendShape(unittest.TestCase):
    def test_builds_and_has_complete(self):
        b = QwenBackend("http://localhost:8080/v1/", api_key="x")
        self.assertEqual(b.base, "http://localhost:8080/v1")   # trailing slash снят
        self.assertTrue(hasattr(b, "complete"))


if __name__ == "__main__":
    unittest.main()
