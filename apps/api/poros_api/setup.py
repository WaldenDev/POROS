"""Local configuration assistant. Never makes network requests."""

import argparse
from getpass import getpass
import os
from pathlib import Path
import tempfile

from poros_api.config import ENV_PATH, get_settings, read_env
from poros_api.infra.llm import llm_available, llm_model, llm_provider
from poros_api.infra.openai_provider import configuration, validate_configuration
from poros_api.infra.llm_contracts import LLMProviderError
from poros_api.infra.github_client import GitHubClient, GitHubProviderError


def github_help() -> None:
    print("GitHub token 可留空匿名试用；填写可提高公开仓库查询限额。")
    print("创建入口：https://github.com/settings/personal-access-tokens/new")
    print("选择 Public repositories（公开仓库），无需写入、管理或私有仓库权限；设置有效期后生成 token。")


def update_github(path: Path = ENV_PATH) -> None:
    github_help()
    token = getpass("新的 GitHub token（留空改为匿名访问）: ").strip()
    update_configuration(path, {"GITHUB_TOKEN": token})
    print("GitHub 配置已更新，模型配置保持不变。请重启后端。")


def check_github() -> bool:
    try:
        client = GitHubClient()
        client.request_json("/rate_limit")
        print("GitHub 连接正常：" + ("已使用 token" if client.token_present else "匿名访问，限额较低"))
        return True
    except GitHubProviderError as exc:
        status = getattr(exc.__cause__, "code", None)
        print("GitHub token 无效或已过期，请运行 --github 更新。" if status == 401 else "GitHub 暂不可用，请检查网络、权限或限流。")
        return False


def write_configuration(path: Path, values: dict[str, str]) -> None:
    if any(any(c in value for c in "\r\n\"'") for value in values.values()):
        raise ValueError("Configuration values must be single-line, without quotes.")
    # O_EXCL prevents accidental replacement of an existing user's secrets.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write("# Local configuration. Never commit this file.\n")
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def update_configuration(path: Path, values: dict[str, str]) -> None:
    if path.is_symlink() or any(any(c in v for c in "\r\n\"'") for v in values.values()):
        raise ValueError("无效配置值或配置文件路径。")
    if not path.exists():
        write_configuration(path, values)
        return
    lines = [line for line in path.read_text().splitlines() if line.partition("=")[0].strip() not in values]
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".env.pending-", delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            stream.write("\n".join([*lines, *(f"{key}={value}" for key, value in values.items())]) + "\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def validate_model(values: dict[str, str]) -> None:
    provider = values.get("POROS_LLM_PROVIDER", values.get("KLEOS_LLM_PROVIDER", "gemini"))
    if provider == "openai":
        validate_configuration(*(values.get(key, values.get(key.replace("POROS_", "KLEOS_"), ""))
                                 for key in ("POROS_OPENAI_BASE_URL", "POROS_OPENAI_API_KEY", "POROS_OPENAI_MODEL")))
    elif provider != "gemini" or not (values.get("GEMINI_KEY") or values.get("GEMINI_API_KEY")):
        raise ValueError("请填写 Gemini key 或完整的 OpenAI-compatible 配置。")


def configure(path: Path = ENV_PATH, *, replace_model: bool = False) -> None:
    if path.is_symlink():
        raise ValueError("配置文件不能是符号链接。")
    existing = read_env(path) if path.exists() else {}
    if existing and not replace_model:
        try:
            validate_model(existing)
        except (ValueError, LLMProviderError):
            print("已有模型配置不完整或无效，请重新填写；其他配置将保留。")
        else:
            print(f"使用已有配置 {path}，未修改。修改模型请使用 --model。")
            return
    provider = input("模型接口 [1 Gemini / 2 OpenAI-compatible]，默认 1: ").strip() or "1"
    if provider not in {"1", "2"}:
        raise ValueError("请选择 1 或 2。")
    values = {}
    if "GITHUB_TOKEN" not in existing:
        github_help()
        values["GITHUB_TOKEN"] = getpass("GitHub token（可留空，匿名限流较低）: ").strip()
    if provider == "1":
        values.update(POROS_LLM_PROVIDER="gemini", GEMINI_KEY=getpass("Gemini API key: ").strip(),
                      GEMINI_MODEL=input("模型 ID [gemini-2.5-flash]: ").strip() or "gemini-2.5-flash")
    else:
        values.update(POROS_LLM_PROVIDER="openai",
                      POROS_OPENAI_BASE_URL=input("API base URL（含供应商要求的 /v1，不含 /chat/completions）: ").strip(),
                      POROS_OPENAI_MODEL=input("模型 ID（以供应商控制台为准）: ").strip(),
                      POROS_OPENAI_API_KEY=getpass("API key: ").strip())
    validate_model(values)
    update_configuration(path, values)
    print(f"已写入 {path}（仅当前用户可读写）。启动后修改需重启 API。")


def check() -> bool:
    settings = get_settings()
    ready = llm_available()
    print(f"配置文件: {'已找到' if ENV_PATH.exists() else '未找到（仍可使用环境变量）'}")
    print(f"GitHub: {'已配置 token' if settings.github_token else '匿名访问，限流较低'}")
    print(f"模型接口: {llm_provider()} / 模型: {llm_model() or '未填写'}")
    print(f"模型配置: {'字段齐全' if ready else '缺失或无效'}")
    if llm_provider() == "openai":
        try:
            configuration()
        except (LLMProviderError, ValueError) as exc:
            print(str(exc) if isinstance(exc, LLMProviderError) else "Base URL 格式无效。")
    print("仅检查本地配置，不验证额度、权限、模型可用性，不发送任何 API 请求。")
    return ready


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check configuration without network access")
    parser.add_argument("--github", action="store_true", help="Update only the GitHub token")
    parser.add_argument("--check-github", action="store_true", help="Check GitHub connectivity without calling a model")
    parser.add_argument("--model", action="store_true", help="Replace model settings, preserving all other configuration")
    args = parser.parse_args()
    try:
        if args.github:
            update_github()
            return
        if args.check_github:
            raise SystemExit(0 if check_github() else 1)
        if args.check:
            raise SystemExit(0 if check() else 1)
        if args.model:
            configure(replace_model=True)
        else:
            configure()
        if not check():
            print(f"请补全 {ENV_PATH} 中所选接口的配置后重新运行。")
            raise SystemExit(1)
    except (ValueError, LLMProviderError, FileExistsError, KeyboardInterrupt, EOFError) as exc:
        print(f"配置未完成: {exc}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
