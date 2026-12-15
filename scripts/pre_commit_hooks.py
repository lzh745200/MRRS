"""Cross-platform pre-commit hooks (replaces bash-only hooks)."""
import re
import subprocess
import sys

# 宽提交防护（3.7 工程化）：暂存文件数超过上限或提交标题不符合约定前缀时，
# 必须在提交信息里显式写 --allow-broad 才能通过。
BROAD_FILE_LIMIT = 15
CONVENTIONAL_PREFIX = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\(.+\))?!?: "
)


def staged_files_count() -> int:
    """当前暂存区（已 git add）的文件数。"""
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return len([line for line in (result.stdout or "").splitlines() if line.strip()])


def evaluate_broad_commit(staged_count: int, message: str, limit: int = BROAD_FILE_LIMIT):
    """返回 None 表示允许；否则返回拒绝原因。"""
    if "--allow-broad" in (message or ""):
        return None
    subject = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    if staged_count > limit:
        return f"暂存文件数 {staged_count} > {limit}（宽提交需在提交信息中加 --allow-broad）"
    if subject and not (
        CONVENTIONAL_PREFIX.match(subject)
        or subject.startswith("Merge ")
        or subject.startswith('Revert "')
    ):
        return f"提交标题缺少约定前缀（feat/fix/docs/test/chore...）: {subject[:60]}"
    return None


def run(args, **kwargs):
    result = subprocess.run(args, **kwargs)
    sys.exit(result.returncode)


if __name__ == "__main__":
    hook = sys.argv[1]
    python = sys.executable

    if hook == "check_dockerfile_tail":
        import pathlib
        import re
        failed = [
            str(f) for f in pathlib.Path(".").glob("docker/Dockerfile*")
            if re.search(r"RUN .* 2>&1$", f.read_text(encoding="utf-8"), re.MULTILINE)
        ]
        if failed:
            for f in failed:
                print(f"ERROR: {f} has RUN commands without | tail")
                print("(under QEMU, truncation is intentional)")
            sys.exit(1)
        sys.exit(0)

    elif hook == "flake8":
        # 与 CI 的 lint 任务同一判据（--max-complexity=16）；显式传参避免
        # 配置发现结果随 cwd 漂移导致本地与 CI 判据不一致
        run([python, "-m", "flake8",
             "--max-line-length=120", "--count", "--max-complexity=16",
             "backend/app/"])

    elif hook == "bandit":
        # 与 CI 同一判据 -ll（中危及以上）。不带 -ll 时 backend/app 下 42 个
        # 低危发现会让钩子恒失败，而 CI 根本不拦这些 —— 判据不一致的后果是
        # 没人愿意装钩子，整个 stage-2 门禁形同虚设。
        # -ll 通过即代表中危/高危为零；低危仅作信息，不作阻断。
        run([python, "-m", "bandit", "-r", "backend/app/", "-ll"])

    elif hook == "vue_tsc":
        run("npx vue-tsc --noEmit", cwd="frontend", shell=True)

    elif hook == "check_broad_commit":
        import pathlib

        msg_path = sys.argv[2] if len(sys.argv) > 2 else None
        message = ""
        if msg_path:
            try:
                message = pathlib.Path(msg_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                message = ""
        problem = evaluate_broad_commit(staged_files_count(), message)
        if problem:
            print("ERROR: " + problem)
            sys.exit(1)
        sys.exit(0)

    else:
        print(f"Unknown hook: {hook}")
        sys.exit(1)
