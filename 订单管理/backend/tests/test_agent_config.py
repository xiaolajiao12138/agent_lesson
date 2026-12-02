from app.core import config


def test_qwen_config_preserves_source_priority(tmp_path, monkeypatch):
    project = tmp_path / "project"
    backend = project / "backend"
    backend.mkdir(parents=True)
    (tmp_path / ".env").write_text(
        "api_key=root-key\nbase_url=https://root.example/v1\nmode=root-model\n",
        encoding="utf-8",
    )
    (project / ".env").write_text(
        "DASHSCOPE_API_KEY=project-key\nQWEN_MODEL=project-model\n",
        encoding="utf-8",
    )
    (backend / ".env").write_text("DASHSCOPE_API_KEY=backend-key\n", encoding="utf-8")
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "BACKEND_DIR", backend)
    for name in ("DASHSCOPE_API_KEY", "DASHSCOPE_BASE_URL", "QWEN_MODEL"):
        monkeypatch.delenv(name, raising=False)

    settings = config.Settings.from_env()
    assert settings.openai_api_key == "backend-key"
    assert settings.openai_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert settings.openai_model == "project-model"

    monkeypatch.setenv("DASHSCOPE_API_KEY", "process-key")
    assert config.Settings.from_env().openai_api_key == "process-key"
