from app.core import config


def test_legacy_model_config_names_preserve_source_priority(tmp_path, monkeypatch):
    project = tmp_path / "project"
    backend = project / "backend"
    backend.mkdir(parents=True)
    (tmp_path / ".env").write_text(
        "api_key=root-key\nbase_url=https://root.example/v1\nmode=root-model\n",
        encoding="utf-8",
    )
    (project / ".env").write_text(
        "OPENAI_API_KEY=project-key\nOPENAI_MODEL_NAME=project-model\n",
        encoding="utf-8",
    )
    (backend / ".env").write_text("api_key=backend-key\n", encoding="utf-8")
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "BACKEND_DIR", backend)
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL_NAME", "api_key", "base_url", "mode"):
        monkeypatch.delenv(name, raising=False)

    settings = config.Settings.from_env()
    assert settings.openai_api_key == "backend-key"
    assert settings.openai_base_url == "https://root.example/v1"
    assert settings.openai_model == "project-model"

    monkeypatch.setenv("OPENAI_API_KEY", "process-key")
    assert config.Settings.from_env().openai_api_key == "process-key"
