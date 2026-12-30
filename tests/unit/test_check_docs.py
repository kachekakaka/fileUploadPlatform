"""核对现行操作示例，并在隔离 Git 仓库验证文档检查命令。"""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import pytest

from helpers.windows_package import verify_portable_readme
from tools.check_docs import MARKDOWN
from upload_platform.cli.main import _extract_global_flags, parser
from upload_platform.infrastructure.database import SCHEMA_VERSION

CHECKER = Path(__file__).resolve().parents[2] / "tools/check_docs.py"
OPERATIONS = CHECKER.parents[1] / "docs/operations"


def test_portable_instructions_match_current_schema():
    verify_portable_readme(OPERATIONS / "mumu-control.md", SCHEMA_VERSION)


def test_portable_readme_rejects_repository_only_links(tmp_path):
    put(tmp_path, "设计说明.md", "# 设计说明\n")
    path = put(
        tmp_path,
        "bundle/README.md",
        f"本包使用数据库结构版本 {SCHEMA_VERSION}。\n\n[隔离](../设计说明.md)\n",
    )
    with pytest.raises(AssertionError, match="包内引用无效"):
        verify_portable_readme(path, SCHEMA_VERSION)


def cli_examples(path):
    for token in MARKDOWN.parse(path.read_text(encoding="utf-8-sig")):
        if token.type == "fence":
            lines = token.content.splitlines()
        elif token.type == "inline":
            lines = [item.content for item in token.children if item.type == "code_inline"]
        else:
            continue
        for line in lines:
            line = line.strip()
            for prefix in ("upload-platform ", "& $pythonExe -m upload_platform "):
                if line.startswith(prefix):
                    yield line[len(prefix) :]


def test_operations_cli_examples():
    # 只解析参数，绝不执行示例里的登录、提交或处置操作。
    cli = parser()
    seen = set()
    problems = []
    for path in sorted(OPERATIONS.glob("*.md")):
        for example in cli_examples(path):
            seen.add(path.name)
            try:
                argv = shlex.split(re.sub(r"<[^>]+>", "1", example))
                args, _, config = _extract_global_flags(argv)
                command = cli.parse_args(args)
            except (ValueError, SystemExit):
                problems.append(f"{path.name} 参数错误：{example}")
                continue
            local = command.group == "work" and command.action in ("prepare", "ready")
            if not local and (not config or config.startswith("-")):
                problems.append(f"{path.name} 缺少 --config：{example}")
    assert {"core-mvp.md", "bilibili.md"} <= seen
    assert not problems, "\n".join(problems)


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def put(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def check(root, expected=0):
    result = subprocess.run(
        [sys.executable, "-B", str(CHECKER)],
        cwd=root,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
    )
    assert result.returncode == expected, result.stdout + result.stderr
    return result.stdout


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, "docs/说明.md", "# 操作说明\n\n## 交付、验收\n\n## 交付、验收\n")
    put(tmp_path, "README.md", "[复验][section]\n\n[section]: docs/说明.md#交付验收-1\n")
    put(tmp_path, "docs/方案/README.md", "## 当前活动方案\n\n## 查找历史\n")
    put(tmp_path, "archive/方案/历史.md", "# 历史\n")
    put(
        tmp_path,
        "archive/README.md",
        "## 已归档文档\n\n| 类型 | 文档 | 说明 |\n|---|---|---|\n| 方案 | [旧](方案/历史.md) | 已完成 |\n",
    )
    git(tmp_path, "add", ".")
    git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "baseline",
    )
    return tmp_path


def test_checks_staged_worktree_and_untracked_markdown(repo):
    put(repo, "已暂存.md", "[错](staged-missing.md)")
    git(repo, "add", "已暂存.md")
    put(repo, "README.md", "[错](modified-missing.md)")
    put(repo, "未跟踪.md", "[错](untracked-missing.md)")
    output = check(repo, 1)
    for name in ("staged-missing.md", "modified-missing.md", "untracked-missing.md"):
        assert name in output
    for source in ("已暂存.md", "README.md", "未跟踪.md"):
        put(repo, source, "[中文标题](docs/说明.md#交付验收)\n")
    check(repo)


@pytest.mark.parametrize("change", ["heading", "move", "delete"])
def test_finds_incoming_link_in_unchanged_document(repo, change):
    if change == "heading":
        put(repo, "docs/说明.md", "# 操作说明\n\n## 交付、验收\n")
    elif change == "move":
        git(repo, "mv", "docs/说明.md", "docs/新址.md")
    else:
        (repo / "docs/说明.md").unlink()
    output = check(repo, 1)
    assert "README.md:1" in output and "说明.md#交付验收-1" in output
    put(repo, "README.md", "# 当前入口\n")
    check(repo)


def test_index_membership_uses_active_section_and_archive_document_column(repo):
    put(repo, "docs/方案/新方案.md", "# 方案\n")
    active = (
        "## 当前活动方案\n\n## 查找历史\n\n[旧引用](新方案.md)\n\n"
        "## 已归档文档\n\n| 类型 | 文档 |\n|---|---|\n| 参考 | [表内引用](新方案.md) |\n"
    )
    put(repo, "docs/方案/README.md", active)
    archived = (repo / "archive/README.md").read_text(encoding="utf-8")
    put(
        repo,
        "archive/README.md",
        archived.replace("[旧](方案/历史.md) | 已完成", "旧 | [说明](方案/历史.md)")
        + "\n## 当前活动方案\n\n[引用](方案/历史.md)\n",
    )
    output = check(repo, 1)
    assert "新方案.md  正文应列一次，实际 0 次" in output
    assert "历史.md  正文应列一次，实际 0 次" in output
    put(
        repo,
        "docs/方案/README.md",
        active.replace("## 查找历史", "- [新](新方案.md)\n\n## 查找历史"),
    )
    put(repo, "archive/README.md", archived)
    check(repo)


def test_external_evidence_and_code_examples_do_not_fail_local_links(repo):
    put(
        repo,
        "补充.md",
        "[外部](https://example.invalid/readme) [证据](../fileUploadPlatform_tmp/log.txt)\n\n"
        "~~~text\n[示意](does-not-exist.md)\n~~~\n",
    )
    output = check(repo)
    assert "未核验" in output and "example.invalid" in output and "log.txt" in output
    assert "does-not-exist" not in output
