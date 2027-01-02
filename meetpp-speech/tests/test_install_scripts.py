"""The install scripts' single-quoted ``bash -c '...'`` blocks (2027-01-02): one apostrophe inside
ends the quoted argument, and bash hands the rest to the command as separate words. The check
install-daemon.sh runs as _meetpp before it stops anything then failed with a SyntaxError
(", ".join written with apostrophes), so the daemon was never switched."""
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
OPEN = re.compile(r"\bbash -c '\s*$")


def _blocks(path: Path):
    lines = path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        if OPEN.search(lines[i]):
            j = i + 1
            while j < len(lines) and not lines[j].startswith("'"):
                j += 1
            assert j < len(lines), f"{path.name}:{i + 1}: no closing quote for bash -c"
            yield i + 1, lines[i + 1:j]
            i = j
        i += 1


def test_no_apostrophe_inside_a_single_quoted_bash_block():
    found = 0
    for name in ("install.sh", "install-daemon.sh"):
        for start, body in _blocks(HERE / name):
            found += 1
            for k, line in enumerate(body, start + 1):
                assert "'" not in line, f"{name}:{k}: an apostrophe ends the bash -c argument: {line.strip()}"
    assert found >= 1                                      # the _meetpp check in install-daemon.sh


def test_the_daemon_check_is_valid_python():
    """The Python the check feeds its interpreter, exactly as bash passes it: bash itself reads
    the quoted argument (printf prints its first word), then the heredoc in it is compiled."""
    body = next(b for _, b in _blocks(HERE / "install-daemon.sh"))
    shell = "printf '%s' '\n" + "\n".join(body) + "\n' check\n"
    arg = subprocess.run(["bash", "-c", shell], check=True, capture_output=True, text=True).stdout
    assert '<<"PY"\n' in arg and "\nPY" in arg, "bash did not pass the whole check"
    py = arg.split('<<"PY"\n', 1)[1].split("\nPY", 1)[0]
    compile(py, "install-daemon.sh:check", "exec")


def test_both_scripts_parse():
    for name in ("install.sh", "install-daemon.sh"):
        subprocess.run(["bash", "-n", str(HERE / name)], check=True)
