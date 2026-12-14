"""配置加载优先级与多级 `.env` 合并规则的单元测试。

- **作用是什么**：
  验证 `app.core.config.Settings.from_env()` 在面对多个位置的 `.env` 文件以及操作系统进程
  环境变量时，能否严格遵守预期的优先级顺序：
  进程环境变量 > `backend/.env` > `project/.env` > 代码内置默认值，同时不会错误读取无关父目录的 `.env`。
- **类似的方法 / 替代方案**：
  1. 使用 `unittest.mock.patch.dict(os.environ, ..., clear=True)` 配合 `tempfile.TemporaryDirectory()`
     手动创建和清理临时目录。
  2. 使用 `pyfakefs` 等虚拟文件系统插件在内存中拦截文件 I/O。
- **为什么要用这个方法**：
  直接结合 `pytest` 内置的 `tmp_path` 和 `monkeypatch` 夹具：
  - `tmp_path` 会为本用例自动分配真实但隔离的临时磁盘目录并在测试后自动清理，完全不污染真实仓库的 `.env`；
  - `monkeypatch` 能安全替换模块级常量（`PROJECT_DIR`、`BACKEND_DIR`）和进程环境变量，且在用例结束时
    自动恢复原状，避免影响同进程中后续运行的其他测试。
"""

from app.core import config


def test_qwen_config_preserves_source_priority(tmp_path, monkeypatch):
    """验证通义千问（DashScope/Qwen）配置在不同来源之间的覆盖优先级与回退默认值。

    - **作用是什么**：
      1. 在 `tmp_path` 下构造三层目录（上级目录、`project`、`project/backend`），分别写入不同 `.env`；
      2. 验证 `backend/.env` 的 `DASHSCOPE_API_KEY` 覆盖 `project/.env`，而 `project/.env` 的
         `QWEN_MODEL` 在 `backend/.env` 未定义时生效；
      3. 验证上级目录 `tmp_path/.env` 里的配置不会被越级读取，未配置的 `DASHSCOPE_BASE_URL`
         正确回退到阿里云百炼兼容模式默认地址；
      4. 验证当进程环境变量存在 `DASHSCOPE_API_KEY` 时，其优先级高于所有 `.env` 文件。
    - **类似的方法 / 替代方案**：
      - 用 `unittest.mock.patch` 装饰器替换 `config.PROJECT_DIR` / `config.BACKEND_DIR` 和 `os.environ`。
      - 拆成多个小测试函数分别测默认回退、文件覆盖、环境变量覆盖。
    - **为什么要用这个方法**：
      `monkeypatch.setattr` / `delenv` / `setenv` 可以在函数体内按步骤动态切换环境状态，
      方便在同一目录布局下先验证文件优先级、再验证进程环境变量覆盖，逻辑连贯且零残留副作用。
    """
    # 在临时目录中模拟真实项目的目录层级：tmp_path（外部父目录）/ project / backend
    project = tmp_path / "project"
    backend = project / "backend"
    backend.mkdir(parents=True)

    # 写入项目外部父目录的 .env，用于确认配置加载器不会误读项目根目录之外的环境变量文件
    (tmp_path / ".env").write_text(
        "api_key=root-key\nbase_url=https://root.example/v1\nmode=root-model\n",
        encoding="utf-8",
    )
    # 写入项目根目录的 .env（提供兜底的 API Key 和模型名）
    (project / ".env").write_text(
        "DASHSCOPE_API_KEY=project-key\nQWEN_MODEL=project-model\n",
        encoding="utf-8",
    )
    # 写入 backend 子目录的 .env（仅覆盖 API Key，测试局部配置覆盖项目级配置）
    (backend / ".env").write_text("DASHSCOPE_API_KEY=backend-key\n", encoding="utf-8")

    # 用 monkeypatch 将配置模块指向临时目录，并清空宿主机可能已设置的同名环境变量以防干扰
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "BACKEND_DIR", backend)
    for name in ("DASHSCOPE_API_KEY", "DASHSCOPE_BASE_URL", "QWEN_MODEL"):
        monkeypatch.delenv(name, raising=False)

    # 第一阶段断言：验证多级 .env 合并结果以及未配置项回退到默认 Base URL
    settings = config.Settings.from_env()
    assert settings.openai_api_key == "backend-key"
    assert settings.openai_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert settings.openai_model == "project-model"

    # 第二阶段断言：注入进程级环境变量，确认其优先级高于所有 .env 文件
    monkeypatch.setenv("DASHSCOPE_API_KEY", "process-key")
    assert config.Settings.from_env().openai_api_key == "process-key"
