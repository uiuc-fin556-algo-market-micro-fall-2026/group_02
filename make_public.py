"""Build public/, a copy of the project that is safe to push to GitHub.

    python make_public.py

The copy is made from an ALLOWLIST: source code, the write-ups and summary figures. Nothing
under data/ and none of the results tables, logs, fill logs or binaries are copied. Notebook
outputs are stripped. Local toolchain paths in the docs are replaced with plain `python`. At the
end the copy is scanned, and the script fails if anything that looks like data got in.
Rerun it whenever the project changes; it deletes and rebuilds public/ (keeping public/.git).
"""
import fnmatch
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "public")

ALLOW = [
    "README.md", "NOTES.md", "SUMMARY.md", "make_public.py", "filter_postclose.py",
    "deck/make_deck.py", "deck/FIN556_results.pptx",
    "pcap/*.py", "pcap/*/*.py", "pcap/*/*.cpp",
    "tob/*.py", "tob/*/*.py", "tob/*/*.cpp",
    "pcap/plots/*.png", "tob/results/*.png",
    "notebooks/*.ipynb",
]
NEVER = ["data/*", "public/*", "*/results/*.csv", "*/results/*.parquet", "*/results/*.txt", "*/results/*.json",
         "*.exe", "*.bin", "*.zip", "*.zst", "*.pcap", "*.npz", "*.parquet", "*.csv", "*/__pycache__/*",
         "filter_pcaps.py"]           # legacy VM script: has account-specific paths
MAX_BYTES = 1_000_000          # nothing in a code/summary repo should be bigger than this

GITIGNORE = """# Market data and anything derived from it must never be committed
data/
**/results/*.csv
**/results/*.parquet
**/results/*.txt
**/results/*.json
*.bin
*.zip
*.zst
*.pcap
*.npz
*.parquet
*.csv
*.exe
__pycache__/
"""

PUBLIC_NOTE = """> **Code and write-ups only.** The market data (CME and Nasdaq packet captures, the
> top-of-book files) and every table derived from it are deliberately not in this repository;
> only summary figures and aggregate results in the notes are. Paths below refer to the data
> layout the code expects (`data/raw`, `data/cache`), which you would need to supply yourself.

"""


def wanted(rel):
    rel = rel.replace(os.sep, "/")
    if any(fnmatch.fnmatch(rel, p) for p in NEVER):
        return False
    return any(fnmatch.fnmatch(rel, p) for p in ALLOW)


def scrub_text(s):
    s = re.sub(r"C:\\Users\\[^\\\s]+\\anaconda3\\python\.exe", "python", s)
    s = re.sub(r"Python is `python`\.", "Python 3 with numpy, pandas, matplotlib, zstandard.", s)
    return s


def strip_notebook(src, dst):
    nb = json.load(open(src, encoding="utf-8"))
    for c in nb["cells"]:
        if c["cell_type"] == "code":
            c["outputs"], c["execution_count"] = [], None
        c.get("metadata", {}).pop("execution", None)
    json.dump(nb, open(dst, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


def scan(out):
    bad = []
    pats = [re.compile(r"C:\\Users\\"), re.compile(r"@gmail\.com"),
            re.compile(r"(\d{19},.*){3}")]            # rows of nanosecond timestamps = raw data
    for dp, dn, fn in os.walk(out):
        dn[:] = [d for d in dn if d != ".git"]
        for f in fn:
            p = os.path.join(dp, f)
            rel = os.path.relpath(p, out).replace(os.sep, "/")
            if rel != ".gitignore" and not wanted(rel):
                bad.append(f"not on the allowlist: {rel}")
            if os.path.getsize(p) > MAX_BYTES:
                bad.append(f"too big ({os.path.getsize(p):,} bytes): {rel}")
            if f.endswith((".py", ".cpp", ".md", ".ipynb")):
                s = open(p, encoding="utf-8").read()
                bad += [f"{rel}: matches {r.pattern}" for r in pats if r.search(s)]
                if f.endswith(".ipynb") and any(c.get("outputs") for c in json.loads(s)["cells"]):
                    bad.append(f"{rel}: notebook has outputs")
    return bad


def main():
    if os.path.isdir(OUT):
        for e in os.listdir(OUT):
            if e != ".git":
                p = os.path.join(OUT, e)
                shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
    n = 0
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in ("data", "public", ".git", "__pycache__")]
        for f in fn:
            src = os.path.join(dp, f)
            rel = os.path.relpath(src, ROOT)
            if not wanted(rel):
                continue
            dst = os.path.join(OUT, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if f.endswith(".ipynb"):
                strip_notebook(src, dst)
            elif f.endswith((".md", ".py", ".cpp")):
                s = scrub_text(open(src, encoding="utf-8").read())
                if rel == "README.md":
                    s = s.replace("\n", "\n\n" + PUBLIC_NOTE, 1) if s.startswith("# ") else PUBLIC_NOTE + s
                open(dst, "w", encoding="utf-8", newline="").write(s)
            else:
                shutil.copy2(src, dst)
            n += 1
    open(os.path.join(OUT, ".gitignore"), "w").write(GITIGNORE)
    bad = scan(OUT)
    print(f"copied {n} files to {OUT}")
    if bad:
        print("PROBLEMS:\n  " + "\n  ".join(bad))
        sys.exit(1)
    print("scan clean: no data files, no notebook outputs, no local paths")


if __name__ == "__main__":
    main()
