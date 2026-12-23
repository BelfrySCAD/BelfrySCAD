"""Exit 0 when BASE..HEAD changes nothing but BelfrySCAD's own version.

A release bump edits pyproject.toml's two `version` keys, uv.lock's record of
this package's version, and release.py's VERSION/DATE -- none of which can
change what the BOSL2 docs check checks, yet each one used to trigger its
full 18-minute run. Decided by parsing, not by matching diff lines: an
evaluator bump also changes a `version =` line in uv.lock, and must still run
the check, because that is the change it exists to catch.

    python version_only_change.py BASE HEAD    # exit 0 = version-only, 1 = not

`--ignore NAME` (repeatable) also lets a bump of dependency NAME through: its
requirement in pyproject.toml and its own entry in uv.lock. For a check the
dependency cannot affect -- the GL display probe and the evaluator -- and never
for the BOSL2 docs check, which exists for evaluator bumps. A bump that pulls
in a new package, or moves any other, still runs.
"""
import re
import subprocess
import sys
import tomllib

SELF = "belfryscad"
# The AppStream metainfo gains a <release> entry with every bump, and is read
# by software centres, never by the app.
ALLOWED = {"pyproject.toml", "uv.lock", "src/belfryscad/release.py",
           "resources/com.belfrydw.belfryscad.metainfo.xml"}


def show(rev, path):
    r = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def norm_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def drop_requirements(node, ignored):
    """Every requirement string or {name=...} entry naming an ignored package, removed."""
    if isinstance(node, dict):
        return {k: drop_requirements(v, ignored) for k, v in node.items()}
    if isinstance(node, list):
        def named(x):
            name = x.get("name") if isinstance(x, dict) else re.match(r"[A-Za-z0-9._-]*", x).group() if isinstance(x, str) else None
            return name and norm_name(name) in ignored
        return [drop_requirements(x, ignored) for x in node if not named(x)]
    return node


def pyproject_sans_version(text, ignored):
    d = tomllib.loads(text)
    d.get("project", {}).pop("version", None)
    d.get("tool", {}).get("briefcase", {}).pop("version", None)
    return drop_requirements(d, ignored)


def lock_sans_self_version(text, ignored):
    d = tomllib.loads(text)
    d["package"] = [p for p in d.get("package", []) if norm_name(p.get("name", "")) not in ignored]
    for p in d["package"]:
        if p.get("name") == SELF:
            p.pop("version", None)
    return drop_requirements(d, ignored)


def main(base, head, ignored=frozenset()):
    changed = subprocess.run(["git", "diff", "--name-only", base, head],
                             capture_output=True, text=True, check=True).stdout.split()
    if not changed:
        print("no changes")
        return 1
    extra = sorted(set(changed) - ALLOWED)
    if extra:
        print("not version-only; also changes:", ", ".join(extra[:10]))
        return 1
    for path, norm in (("pyproject.toml", pyproject_sans_version), ("uv.lock", lock_sans_self_version)):
        if path not in changed:
            continue
        a, b = show(base, path), show(head, path)
        if a is None or b is None or norm(a, ignored) != norm(b, ignored):
            print(f"not version-only: {path} changes more than {SELF}'s own version")
            return 1
    print("version-only change:", ", ".join(changed))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    ignored = frozenset(norm_name(args[i + 1]) for i, a in enumerate(args) if a == "--ignore")
    revs = [a for i, a in enumerate(args) if a != "--ignore" and (i == 0 or args[i - 1] != "--ignore")]
    sys.exit(main(revs[0], revs[1], ignored))
