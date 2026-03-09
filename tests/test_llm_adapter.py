from app.llm_adapter import LLMAnalyzer, OpenAI


def test_llm_adapter_kimi_runtime_config(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "kimi")
    monkeypatch.setenv("KIMI_API_KEY", "test-key")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("KIMI_BASE_URL", raising=False)
    monkeypatch.delenv("MOONSHOT_BASE_URL", raising=False)

    analyzer = LLMAnalyzer()
    analyzer._refresh_runtime_config()

    assert analyzer.provider == "kimi"
    assert analyzer.model == "moonshot-v1-8k"
    assert analyzer.api_key == "test-key"
    assert analyzer.base_url == "https://api.moonshot.cn/v1"
    assert analyzer._llm_available() is (OpenAI is not None)


def test_llm_adapter_unknown_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "unknown")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)

    analyzer = LLMAnalyzer()
    analyzer._refresh_runtime_config()

    assert analyzer.provider == "openai"
