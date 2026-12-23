"""静态守门测试：禁止产品源码与工具脚本写入或使用业务环境变量（遵循 ADR 0004）。"""

import ast
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "upload_platform"
TOOLS_ROOT = REPO_ROOT / "tools"

# 允许只读访问 os.environ 的最小白名单：
# - 仅允许读取 LOCALAPPDATA 的函数集合
_ALLOWED_LOCALAPPDATA_ONLY: dict[str, set[str]] = {
    "src/upload_platform/portable.py": {"for_profile"},
    "src/upload_platform/portable_control.py": {"main"},
}
# - 允许只读遍历 os.environ.items() 剥离宿主机污染前缀的最小白名单
_ALLOWED_STRIP_POLLUTION: dict[str, set[str]] = {
    "src/upload_platform/portable.py": {"process_env"},
}
_FORBIDDEN_ENV_FUNCS = frozenset({"getenv", "getenvb", "putenv", "unsetenv"})
_FORBIDDEN_ENV_ATTRS = frozenset({"environ", "environb"})
_FORBIDDEN_ENVIRON_MUTATIONS = frozenset({"update", "setdefault", "pop", "popitem", "clear"})


def _iter_python_files():
    for root in (SRC_ROOT, TOOLS_ROOT):
        if root.is_dir():
            yield from sorted(root.rglob("*.py"))


def _scan_python_file(path: Path) -> list[str]:
    rel = path.relative_to(REPO_ROOT).as_posix()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel)
    violations: list[str] = []
    localappdata_funcs = _ALLOWED_LOCALAPPDATA_ONLY.get(rel, set())
    strip_funcs = _ALLOWED_STRIP_POLLUTION.get(rel, set())

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.func_stack: list[str] = []
            self.os_aliases: set[str] = {"os"}

        def _current_func(self) -> str:
            return self.func_stack[-1] if self.func_stack else "<module>"

        def _is_os_env(self, node: ast.AST) -> bool:
            return (
                isinstance(node, ast.Attribute)
                and node.attr in _FORBIDDEN_ENV_ATTRS
                and isinstance(node.value, ast.Name)
                and node.value.id in self.os_aliases
            )

        def visit_FunctionDef(self, node: ast.FunctionDef):
            self.func_stack.append(node.name)
            self.generic_visit(node)
            self.func_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
            self.func_stack.append(node.name)
            self.generic_visit(node)
            self.func_stack.pop()

        def visit_Import(self, node: ast.Import):
            for alias in node.names:
                if alias.name == "winreg":
                    violations.append(f"{rel}:{node.lineno}: 禁止导入 winreg 修改系统环境")
                if alias.name == "os":
                    self.os_aliases.add(alias.asname or "os")
            self.generic_visit(node)

        def visit_ImportFrom(self, node: ast.ImportFrom):
            if node.module == "winreg":
                violations.append(f"{rel}:{node.lineno}: 禁止导入 winreg 修改系统环境")
            if node.module == "os":
                for alias in node.names:
                    if alias.name in _FORBIDDEN_ENV_FUNCS or alias.name in _FORBIDDEN_ENV_ATTRS:
                        violations.append(f"{rel}:{node.lineno}: 禁止直接导入 os.{alias.name}")
            self.generic_visit(node)

        def visit_Assign(self, node: ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and self._is_os_env(target.value):
                    violations.append(f"{rel}:{node.lineno}: 禁止写入 os.environ")
            self.generic_visit(node)

        def visit_AugAssign(self, node: ast.AugAssign):
            if self._is_os_env(node.target) or (
                isinstance(node.target, ast.Subscript) and self._is_os_env(node.target.value)
            ):
                violations.append(f"{rel}:{node.lineno}: 禁止原地修改 os.environ")
            self.generic_visit(node)

        def visit_Delete(self, node: ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and self._is_os_env(target.value):
                    violations.append(f"{rel}:{node.lineno}: 禁止删除 os.environ 键")
            self.generic_visit(node)

        def visit_Subscript(self, node: ast.Subscript):
            if self._is_os_env(node.value):
                func = self._current_func()
                if func in localappdata_funcs:
                    if not (
                        isinstance(node.slice, ast.Constant) and node.slice.value == "LOCALAPPDATA"
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: 函数 {func} 仅允许读取 os.environ['LOCALAPPDATA']"
                        )
                    return  # 合法只读 LOCALAPPDATA，避免重复在 visit_Attribute 报错
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in self.os_aliases
                and node.func.attr in _FORBIDDEN_ENV_FUNCS
            ):
                violations.append(f"{rel}:{node.lineno}: 禁止调用 os.{node.func.attr}")
            if isinstance(node.func, ast.Attribute) and self._is_os_env(node.func.value):
                if node.func.attr in _FORBIDDEN_ENVIRON_MUTATIONS:
                    violations.append(f"{rel}:{node.lineno}: 禁止修改 os.environ.{node.func.attr}")
                elif (
                    self._current_func() in localappdata_funcs
                    and node.func.attr == "get"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "LOCALAPPDATA"
                ):
                    return
                elif self._current_func() in strip_funcs and node.func.attr == "items":
                    return
            self.generic_visit(node)

        def visit_Attribute(self, node: ast.Attribute):
            if self._is_os_env(node):
                violations.append(
                    f"{rel}:{node.lineno}: 函数 {self._current_func()} 禁止未授权访问 os.{node.attr}"
                )
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant):
            if isinstance(node.value, str):
                if "UPLOAD_PLATFORM_" in node.value:
                    if not (
                        node.value == "UPLOAD_PLATFORM_" and self._current_func() in strip_funcs
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: 禁止出现业务环境变量名 {node.value!r}"
                        )
                if re.search(r"\bsetx\b", node.value, re.IGNORECASE):
                    violations.append(f"{rel}:{node.lineno}: 禁止调用 setx 修改系统环境变量")
            self.generic_visit(node)

    Visitor().visit(tree)
    return violations


def test_python_sources_and_tools_do_not_use_env_vars():
    all_violations = []
    for file_path in _iter_python_files():
        all_violations.extend(_scan_python_file(file_path))
    assert not all_violations, "\n".join(all_violations)


def test_powershell_tools_do_not_mutate_or_use_platform_env_vars():
    violations = []
    for ps1 in sorted(TOOLS_ROOT.rglob("*.ps1")):
        rel = ps1.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(ps1.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\$(?:\{)?env:[^}=\s]+(?:\})?\s*=", line, re.IGNORECASE):
                violations.append(f"{rel}:{lineno}: 禁止赋值环境变量: {line.strip()}")
            if re.search(
                r"\b(Set-Item|New-Item|Remove-Item|Clear-Item)\b[^\n]*\bEnv:", line, re.IGNORECASE
            ):
                violations.append(
                    f"{rel}:{lineno}: 禁止通过 Env: 驱动器修改环境变量: {line.strip()}"
                )
            if "UPLOAD_PLATFORM_" in line:
                violations.append(f"{rel}:{lineno}: 禁止使用平台环境变量: {line.strip()}")
            if re.search(r"SetEnvironmentVariable|\bsetx\b", line, re.IGNORECASE):
                violations.append(f"{rel}:{lineno}: 禁止修改系统环境变量: {line.strip()}")
    assert not violations, "\n".join(violations)
