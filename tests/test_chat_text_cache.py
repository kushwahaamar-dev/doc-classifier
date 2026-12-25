import importlib
import os
import sys
import threading
import types

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only-key")


class FakeProcessor:
    calls = 0
    fail = False
    started = threading.Event()
    release = None

    def __init__(self, path):
        self.path = path

    def process(self):
        type(self).calls += 1
        if self.release is not None:
            self.started.set()
            self.release.wait(5)
        if self.fail:
            raise RuntimeError("bad pdf")
        with open(self.path, encoding="utf-8") as f:
            return {"full_text": f.read()}


class FakeAudit:
    def __init__(self, names):
        self.names = names

    def get_classification(self, document_id):
        return {
            "file_name": self.names[document_id],
            "final_category": "PUBLIC",
            "confidence_score": 0.9,
            "reasoning_summary": "r",
            "citation_snippet": "c",
            "created_at": "now",
        }

    def log_chat_message(self, **kwargs):
        pass

    def get_chat_history(self, session_id, limit=10):
        return []


class FakeModel:
    def __init__(self):
        self.prompts = []

    def generate_content(self, prompt):
        self.prompts.append(prompt)
        return types.SimpleNamespace(text="ok")


@pytest.fixture
def chat(monkeypatch, tmp_path):
    genai = types.ModuleType("google.generativeai")
    genai.configure = lambda **kw: None
    genai.GenerativeModel = lambda name: FakeModel()
    google = types.ModuleType("google")
    google.generativeai = genai
    processing = types.ModuleType("src.processing")
    processing.DocumentProcessor = FakeProcessor
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.generativeai", genai)
    monkeypatch.setitem(sys.modules, "src.processing", processing)
    monkeypatch.delitem(sys.modules, "src.chat_service", raising=False)
    module = importlib.import_module("src.chat_service")
    monkeypatch.setattr(module.Config, "UPLOAD_DIR", tmp_path)
    module._text_cache.clear()

    FakeProcessor.calls = 0
    FakeProcessor.fail = False
    FakeProcessor.release = None
    FakeProcessor.started = threading.Event()

    service = module.DocumentChatService()
    service.audit_logger = FakeAudit({"d1": "a.pdf", "d2": "a.pdf"})
    service.upload_dir = tmp_path
    service.module = module
    return service


def write(service, text, mtime_ns):
    path = service.upload_dir / "a.pdf"
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


def test_second_message_does_not_process_again(chat):
    write(chat, "alpha text", 1_000_000_000)
    chat.chat("hi", document_id="d1")
    chat.chat("and again", document_id="d1")
    assert FakeProcessor.calls == 1
    assert all("alpha text" in p for p in chat.model.prompts)
    assert len(chat.model.prompts) == 2


def test_reupload_under_same_name_gives_new_text(chat):
    write(chat, "old words", 1_000_000_000)
    chat.chat("hi", document_id="d1")
    write(chat, "new words!", 2_000_000_000)
    chat.chat("hi", document_id="d1")
    chat.chat("hi", document_id="d2")  # newer id for the same file name
    assert "new words!" in chat.model.prompts[-1]
    assert "old words" not in chat.model.prompts[-1]
    assert FakeProcessor.calls == 2


def test_same_mtime_different_size_is_a_miss(chat):
    write(chat, "short", 1_000_000_000)
    chat.chat("hi", document_id="d1")
    write(chat, "a longer text", 1_000_000_000)
    chat.chat("hi", document_id="d1")
    assert "a longer text" in chat.model.prompts[-1]


def test_clearing_documents_still_reports_not_found(chat):
    write(chat, "alpha text", 1_000_000_000)
    chat.chat("hi", document_id="d1")
    (chat.upload_dir / "a.pdf").unlink()
    reply = chat.chat("hi", document_id="d1")
    assert reply["message"] == "Document 'd1' not found in the system."
    assert reply["context_used"] is False
    assert len(chat.model.prompts) == 1


def test_failed_extraction_is_not_cached(chat):
    write(chat, "alpha text", 1_000_000_000)
    FakeProcessor.fail = True
    chat.chat("hi", document_id="d1")
    assert "[PDF content could not be extracted]" in chat.model.prompts[-1]
    FakeProcessor.fail = False
    chat.chat("hi", document_id="d1")
    assert "alpha text" in chat.model.prompts[-1]
    assert FakeProcessor.calls == 2


def test_empty_extraction_is_not_cached(chat):
    write(chat, "", 1_000_000_000)
    chat.chat("hi", document_id="d1")
    chat.chat("hi", document_id="d1")
    assert FakeProcessor.calls == 2
    assert len(chat.module._text_cache) == 0


def test_cache_keeps_only_prompt_text_and_is_bounded(chat):
    module = chat.module
    write(chat, "x" * (module.PROMPT_TEXT_LIMIT + 500), 1_000_000_000)
    chat.chat("hi", document_id="d1")
    (cached,) = module._text_cache.values()
    assert len(cached) == module.PROMPT_TEXT_LIMIT

    for i in range(module.TEXT_CACHE_SIZE + 5):
        write(chat, f"doc {i}", 2_000_000_000 + i)
        chat.chat("hi", document_id="d1")
    assert len(module._text_cache) == module.TEXT_CACHE_SIZE


def test_two_simultaneous_first_requests_are_safe(chat):
    write(chat, "alpha text", 1_000_000_000)
    FakeProcessor.release = threading.Event()
    results = []

    def ask():
        results.append(chat.chat("hi", document_id="d1")["context_used"])

    threads = [threading.Thread(target=ask) for _ in range(2)]
    for t in threads:
        t.start()
    FakeProcessor.started.wait(5)
    FakeProcessor.release.set()
    for t in threads:
        t.join(10)

    assert results == [True, True]
    assert len(chat.module._text_cache) == 1
    assert all("alpha text" in p for p in chat.model.prompts)
