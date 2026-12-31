#!/usr/bin/env python3
"""Copy manager: copy what is missing from SOURCE to DEST, filtered by rules.

Rules, one per line (in a list file, or typed in):
  Docs/a.txt      skip this exact file or folder
  *.log           skip by wildcard (* and ?); without "/" it matches any folder
  re:^tmp_\\d+     skip by regular expression, searched in the relative path
  + *.jpg         copy only what matches a "+" rule (skip rules still win)
  # comment
"""
import argparse, csv, fnmatch, os, queue, re, shutil, stat, subprocess, sys, tempfile, threading, time
from collections import Counter

BACKUP = ".dircopy-backup"
NT = os.name == "nt"


class Cancelled(Exception):
    pass


def normalise(path):
    parts = path.strip().strip('"').replace("\\", "/").split("/")
    return "/".join(p for p in parts if p not in ("", "."))


def read_text(filename):
    with open(filename, "rb") as f:
        raw = f.read()
    utf16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    return raw.decode("utf-16" if utf16 else "utf-8-sig", "surrogateescape")


class Rules:
    def __init__(self, lines, roots, ignore_case):
        self.fold = str.casefold if ignore_case else str
        flags = re.IGNORECASE if ignore_case else 0
        roots = [self.fold(normalise(os.path.abspath(r))) + "/" for r in roots]
        self.skip, self.only = (set(), []), (set(), [])  # exact, patterns
        for line in lines:
            line = line.strip()
            if not line or line.startswith("# "):
                continue
            exact, patterns = self.only if line.startswith("+ ") else self.skip
            if line.startswith(("+ ", "- ")):
                line = line[2:].strip()
            if line.startswith("re:"):
                try:
                    rx = re.compile(line[3:], flags)
                except re.error as err:
                    raise ValueError(f"Bad regex {line!r}: {err}")
                patterns.append(rx.search)
                continue
            entry = self.fold(normalise(line))
            for root in roots:
                if entry.startswith(root):
                    entry = entry[len(root):]
                    break
            if "*" in entry or "?" in entry:
                rx = re.compile(fnmatch.translate(entry), flags)
                patterns.append(lambda p, rx=rx, name="/" not in entry:
                                rx.match(p.rsplit("/", 1)[-1] if name else p))
            elif entry:
                exact.add(entry)

    def _match(self, group, rel):
        return self.fold(rel) in group[0] or any(m(rel) for m in group[1])

    def skipped(self, rel):
        return self._match(self.skip, rel)

    def wanted(self, rel):
        if not any(self.only):
            return True
        parts = rel.split("/")  # a "+" folder rule includes its contents
        return any(self._match(self.only, "/".join(parts[:i + 1])) for i in range(len(parts)))


def check_dirs(source, dest):
    if not source or not os.path.isdir(source):
        raise ValueError("Source directory does not exist.")
    if not dest or (os.path.exists(dest) and not os.path.isdir(dest)):
        raise ValueError("Destination is empty or is not a directory.")
    src, dst = (os.path.normcase(os.path.realpath(p)) for p in (source, dest))
    if os.path.join(dst, "").startswith(os.path.join(src, "")):
        raise ValueError("Destination cannot be the source or inside it.")


def is_junction(path):
    return getattr(os.lstat(path), "st_reparse_tag", 0) == 0xA0000003


def walk(source, rules, report):
    """Yield (relative path, full path, is_folder) for everything not skipped."""
    errors = lambda e: report("ERROR", str(e))
    for root, dirs, files in os.walk(source, onerror=errors):
        keep, folders = [], set(dirs)
        for name in sorted(dirs) + sorted(files):
            path = os.path.join(root, name)
            rel = os.path.relpath(path, source).replace(os.sep, "/")
            if name == BACKUP or name.startswith(".dircopy-"):
                continue
            if rules.skipped(rel):
                report("SKIPPED", rel)
                continue
            try:
                folder = name in folders and not os.path.islink(path)
                if folder and is_junction(path):
                    report("SKIPPED", rel, "junction")
                    continue
            except OSError as err:
                report("ERROR", rel, str(err))
                continue
            if folder:
                keep.append(name)
            yield rel, path, folder
        dirs[:] = keep


def as_line(rel):
    """Write a file path so the rules read it back as that exact file."""
    if "*" in rel or "?" in rel:
        return "re:^" + re.escape(rel) + "$"
    return "./" + rel if rel.startswith(("+ ", "- ", "# ", "re:")) else rel


def folder_lines(folder):
    found = walk(folder, Rules([], [], False), lambda *a: None)
    return [as_line(rel) for rel, _, is_dir in found if not is_dir]


def make_list(folder, outfile):
    """Save every file in a folder as a skip list."""
    if not os.path.isdir(folder):
        raise ValueError("Folder to list does not exist.")
    found = folder_lines(folder)
    write_list(outfile, found)
    return len(found)


def write_list(outfile, rels):
    """Merge exact file paths into a list file without duplicates."""
    old = read_text(outfile).splitlines() if os.path.exists(outfile) else []
    seen = set(old)
    for rel in rels:
        if rel not in seen:
            old.append(rel)
            seen.add(rel)
    with open(outfile, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.writelines(line + "\n" for line in old)


def write_report(rows, filename, dry_run):
    """Save to filename, or to reports/ beside the app (home folder if read-only)."""
    app = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
    name = f"{'preview' if dry_run else 'copy'}-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}.csv"
    places = [filename] if filename else [os.path.join(base, "reports", name) for base in
                                          (os.path.dirname(app), os.path.expanduser("~/DirCopy"))]
    for path in places:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "w", newline="", encoding="utf-8-sig", errors="replace") as f:
                csv.writer(f).writerows([("time", "status", "path", "detail")] + rows)
            return path
        except OSError as err:
            problem = err
    return f"not saved ({problem})"


def copy_file(src, dst, replace, tick):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".dircopy-", dir=os.path.dirname(dst))
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            while True:
                block = inp.read(1 << 20)
                if not block:
                    break
                out.write(block)
                tick(len(block))
        try:
            shutil.copystat(src, tmp)
        except OSError:
            pass
        if replace:
            os.chmod(dst, stat.S_IREAD | stat.S_IWRITE)
            os.replace(tmp, dst)
        elif NT:
            os.rename(tmp, dst)
        else:
            try:
                os.link(tmp, dst)
            except FileExistsError:
                raise
            except OSError:
                if os.path.lexists(dst):
                    raise FileExistsError(dst)
                os.rename(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            os.chmod(tmp, stat.S_IREAD | stat.S_IWRITE)
            os.remove(tmp)


def batches(jobs):
    """Group files by folder, small enough for one Windows command line."""
    folders = {}
    for job in jobs:
        folders.setdefault(os.path.dirname(job[2]), []).append(job)
    for group in folders.values():
        batch, length = [], 0
        for job in group:
            size = len(os.path.basename(job[2])) + 3
            if batch and (len(batch) >= 64 or length + size > 8000):
                yield batch
                batch, length = [], 0
            batch.append(job)
            length += size
        yield batch


def robocopy(batch, staging, threads, stop):
    """Copy one folder's files into staging. Returns robocopy's error text."""
    command = ["robocopy", os.path.dirname(batch[0][2]), staging,
               *[os.path.basename(j[2]) for j in batch], f"/MT:{threads}", "/COPY:DAT",
               "/R:1", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"]
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        while proc.poll() is None:
            if stop.wait(0.1):
                proc.kill()
                proc.wait()
        out.seek(0)
        lines = out.read().decode(errors="replace").splitlines()
    if 0 <= proc.returncode < 8:  # robocopy uses 0-7 for success
        return ""
    found = [l.strip() for l in lines if "ERROR" in l]
    return found[0] if found else f"robocopy exit code {proc.returncode}"


def complete(src, copy):
    """A finished copy has the source's size and timestamp."""
    try:
        a, b = os.stat(src), os.stat(copy)
    except OSError:
        return False
    return a.st_size == b.st_size and abs(a.st_mtime - b.st_mtime) <= 2


def remove_tree(folder):
    for root, _, names in os.walk(folder):
        for name in names:
            try:
                os.chmod(os.path.join(root, name), stat.S_IREAD | stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(folder, ignore_errors=True)


def run(source, dest, list_file=None, rule_text="", dry_run=False, ignore_case=NT,
        update=False, record=None, log_csv=None, max_mb=0, days=0,
        log=print, progress=lambda *a: None, stop=None, pause=None, copy_list=False,
        engine="auto", threads=8, on_item=None):
    check_dirs(source, dest)
    source, dest = os.path.abspath(source), os.path.abspath(dest)
    if list_file and os.path.isdir(list_file):
        lines = folder_lines(list_file)
    else:
        lines = read_text(list_file).splitlines() if list_file else []
    if copy_list:  # plain lines in the list mean "copy these"
        lines = [l.strip() if not l.strip() or l.strip().startswith(("+ ", "- ", "# "))
                 else "+ " + l.strip() for l in lines]
        if not any(l.startswith("+ ") for l in lines):
            raise ValueError("Copy list is missing or empty.")
    rules = Rules(lines + rule_text.splitlines(), [source, dest], ignore_case)
    stop = stop or threading.Event()
    counts, rows, jobs, done = Counter(), [], [], []

    def report(kind, rel, detail=""):
        counts[kind] += 1
        rows.append((time.strftime("%Y-%m-%d %H:%M:%S"), kind, rel, detail))
        text = f"{kind}: {rel}" + (f" ({detail})" if detail else "")
        if not on_item:
            log(text.encode("utf-8", "replace").decode())
            return
        try:
            info = os.lstat(os.path.join(source, rel))
            size = info.st_size if stat.S_ISREG(info.st_mode) else None
        except (OSError, ValueError):
            size = None
        on_item((kind, rel.encode("utf-8", "replace").decode(), size, detail))

    def check():
        while pause and pause.is_set() and not stop.is_set():
            time.sleep(0.2)
        if stop.is_set():
            raise Cancelled

    total = sent = 0
    try:
        # 1. Scan and plan
        for rel, src, folder in walk(source, rules, report):
            check()
            dst = os.path.join(dest, rel)
            try:
                if folder:
                    if not any(rules.only) and not os.path.lexists(dst):
                        jobs.append(("DIR", rel, src, dst, 0))
                    continue
                info = os.lstat(src)
                link = stat.S_ISLNK(info.st_mode)
                if not rules.wanted(rel):
                    report("FILTERED", rel, "not in copy list")
                elif max_mb and info.st_size > max_mb * 1048576:
                    report("FILTERED", rel, "too large")
                elif days and info.st_mtime < time.time() - days * 86400:
                    report("FILTERED", rel, "too old")
                elif not link and not stat.S_ISREG(info.st_mode):
                    report("ERROR", rel, "not a regular file")
                elif not os.path.lexists(dst):
                    jobs.append(("COPY", rel, src, dst, 0 if link else info.st_size))
                elif link or os.path.islink(dst) or not os.path.isfile(dst):
                    report("EXISTS", rel)
                else:
                    old = os.stat(dst)
                    if update and info.st_mtime > old.st_mtime + 2:
                        jobs.append(("UPDATE", rel, src, dst, info.st_size))
                    elif info.st_size != old.st_size:
                        report("DIFFERS", rel)
                    else:
                        report("EXISTS", rel)
                        done.append(rel)
            except OSError as err:
                report("ERROR", rel, str(err))
        total = sum(j[4] for j in jobs)
        parent = dest
        while not os.path.exists(parent) and os.path.dirname(parent) != parent:
            parent = os.path.dirname(parent)
        if not dry_run and total > shutil.disk_usage(parent).free:
            raise ValueError("Not enough free space at the destination.")

        # 2. Carry out
        backup = os.path.join(dest, BACKUP, time.strftime("%Y%m%d-%H%M%S"))
        threads = min(max(int(threads), 1), 128)
        use_robo = engine == "robocopy" or (engine == "auto" and NT and bool(shutil.which("robocopy")))
        bulk = []
        if use_robo and not dry_run:
            bulk = [j for j in jobs if j[0] != "DIR" and not os.path.islink(j[2])]
            jobs = [j for j in jobs if j[0] == "DIR" or os.path.islink(j[2])]
            log(f"Engine: Robocopy, {threads} threads")

        def keep_old(rel, dst):
            saved = os.path.join(backup, rel)
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            shutil.copy2(dst, saved)

        for kind, rel, src, dst, size in jobs:
            check()
            if dry_run:
                if kind != "DIR":
                    report(f"WOULD {kind}", rel)
                continue

            def tick(n):
                nonlocal sent
                sent += n
                progress(sent, total, rel)
                check()

            try:
                if kind == "DIR":
                    os.makedirs(dst, exist_ok=True)
                    continue
                if os.path.islink(src):
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    os.symlink(os.readlink(src), dst, os.path.isdir(src))
                else:
                    if kind == "UPDATE":
                        keep_old(rel, dst)
                    copy_file(src, dst, kind == "UPDATE", tick)
                report("COPIED" if kind == "COPY" else "UPDATED", rel)
                done.append(rel)
            except OSError as err:
                report("ERROR", rel, str(err))

        for batch in batches(bulk):
            check()
            staging, error = None, ""
            try:
                folder = os.path.dirname(batch[0][3])
                os.makedirs(folder, exist_ok=True)
                staging = tempfile.mkdtemp(prefix=".dircopy-", dir=folder)
                error = robocopy(batch, staging, threads, stop)
                for kind, rel, src, dst, size in batch:
                    copy = os.path.join(staging, os.path.basename(src))
                    if not complete(src, copy):
                        if not stop.is_set():
                            report("ERROR", rel, error or "copy is incomplete")
                        continue
                    try:
                        if kind == "UPDATE":
                            keep_old(rel, dst)
                            os.chmod(dst, stat.S_IREAD | stat.S_IWRITE)
                            os.replace(copy, dst)
                        elif os.path.lexists(dst):  # never overwrite
                            raise FileExistsError("destination appeared during copy")
                        else:
                            os.rename(copy, dst)
                        report("COPIED" if kind == "COPY" else "UPDATED", rel)
                        done.append(rel)
                        sent += size
                        progress(sent, total, rel)
                    except OSError as err:
                        report("ERROR", rel, str(err))
            except OSError as err:
                for job in batch:
                    report("ERROR", job[1], str(err))
            finally:
                if staging:
                    remove_tree(staging)
        check()
    except Cancelled:
        log("Cancelled.")
    finally:
        if record and not dry_run:
            write_list(record, [as_line(r) for r in done])
        log(f"Report: {write_report(rows, log_csv, dry_run)}")
    return counts


def summary(counts):
    return "Done. " + (", ".join(f"{k.lower()} {v}" for k, v in counts.items()) or "Nothing to do.")


LABELS = {"WOULD COPY": "Will copy", "WOULD UPDATE": "Will update", "COPIED": "Copied",
          "UPDATED": "Updated", "ERROR": "Error", "DIFFERS": "Different",
          "EXISTS": "Already there", "SKIPPED": "Skipped", "FILTERED": "Not selected"}
VIEWS = {"All": set(LABELS), "Copy / copied": {"WOULD COPY", "WOULD UPDATE", "COPIED", "UPDATED"},
         "Needs attention": {"ERROR", "DIFFERS"}, "Left out": {"EXISTS", "SKIPPED", "FILTERED"}}
COLOURS = {"Copy / copied": "#0a6b25", "Needs attention": "#b00020", "Left out": "#666666"}


def human(size):
    if size is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            break
        size /= 1024
    else:
        unit = "TB"
    return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"


SETTINGS = os.path.expanduser("~/.dircopy.json")
THEMES = {  # bg, panel, text, muted, line, accent, green, red
    False: ("#eef1f5", "#ffffff", "#17202b", "#5d6978", "#d5dbe3", "#1f5fd1", "#0a6b25", "#b00020"),
    True: ("#171c23", "#212833", "#e8edf3", "#9aa6b5", "#343d4b", "#4c8dff", "#62c985", "#ff7b8a")}
MODES = {"all": "Everything missing", "skip": "All except a list", "only": "Only what's in a list"}


MAX_ROWS = 5000  # drawing more makes the table sluggish
RULE_KINDS = {"Extension": "jpg, png", "File or folder name": "Thumbs.db",
              "Name contains": "draft", "Name starts with": "~", "Name ends with": "_old.docx",
              "Wildcard pattern": "report_??.*", "Regex": r"(^|/)IMG_\d+\.jpg$"}
PIECES = (("Start of name", "(^|/)"), ("Any text", "[^/]*"), ("Numbers", r"\d+"),
          ("Date", r"\d{4}-\d{2}-\d{2}"), ("Dot", r"\."), ("Either", "(a|b)"), ("End", "$"))


def build_rules(kind, value, only=False):
    """Turn a choice and what was typed into rule lines."""
    value = value.strip()
    if not value:
        return []
    safe = re.escape(value)
    if kind == "Extension":
        lines = ["*." + e.strip().lstrip("*.") for e in value.split(",") if e.strip().lstrip("*.")]
    elif kind == "Wildcard pattern":
        # a plain word would otherwise be read as an exact path
        lines = [value if "*" in value or "?" in value else f"*{value}*"]
    else:
        lines = ["re:" + {"File or folder name": f"(^|/){safe}$",
                          "Name contains": f"(^|/)[^/]*{safe}[^/]*$",
                          "Name starts with": f"(^|/){safe}[^/]*$",
                          "Name ends with": f"{safe}$", "Regex": value}[kind]]
    return ["+ " + line if only else line for line in lines]


def from_example(name):
    """A regex for names like the example, with any run of digits."""
    parts = re.split(r"(\d+)", name.strip())
    return "(^|/)" + "".join(r"\d+" if p.isdigit() else re.escape(p) for p in parts) + "$"


def rule_dialog(app, source, ignore_case, on_add, background):
    import tkinter as tk
    from itertools import islice
    from tkinter import ttk

    files = []
    if os.path.isdir(source):
        found = walk(source, Rules([], [], False), lambda *a: None)
        files = [rel for rel, _, is_dir in islice(found, 5000) if not is_dir]
    win = tk.Toplevel(app, background=background)
    win.title("Add rule")
    win.transient(app)
    box = ttk.Frame(win, padding=8)
    box.pack(fill="both", expand=True)
    box.columnconfigure(1, weight=1)
    action, kind = tk.StringVar(value="skip"), tk.StringVar(value="Extension")
    value, example = tk.StringVar(), tk.StringVar()

    ttk.Label(box, text="Action").grid(row=0, column=0, sticky="w")
    top = ttk.Frame(box)
    top.grid(row=0, column=1, sticky="w")
    for text, key in (("Skip", "skip"), ("Copy only", "only")):
        ttk.Radiobutton(top, text=text, value=key, variable=action, style="Bar.TRadiobutton", command=lambda: update()).pack(side="left", padx=(0, 16))
    ttk.Label(box, text="Match by").grid(row=1, column=0, sticky="w", pady=4)
    chooser = ttk.Combobox(box, textvariable=kind, values=list(RULE_KINDS), state="readonly")
    chooser.grid(row=1, column=1, sticky="ew")
    ttk.Label(box, text="Value").grid(row=2, column=0, sticky="w", padx=(0, 8))
    entry = ttk.Entry(box, textvariable=value, width=50)
    entry.grid(row=2, column=1, sticky="ew")
    hint = ttk.Label(box)
    hint.grid(row=3, column=1, sticky="w")

    helper = ttk.Frame(box)
    ttk.Label(helper, text="Click to insert at the cursor").grid(row=0, column=0, columnspan=4, sticky="w")

    def insert(piece):
        entry.insert("insert", piece)
        entry.focus_set()

    for i, (text, piece) in enumerate(PIECES):
        ttk.Button(helper, text=text, command=lambda p=piece: insert(p)).grid(
            row=1 + i // 4, column=i % 4, sticky="ew", padx=2, pady=2)
    ttk.Label(helper, text="Or type an example file name").grid(row=3, column=0, columnspan=4,
                                                                sticky="w", pady=(8, 0))
    ttk.Entry(helper, textvariable=example).grid(row=4, column=0, columnspan=3, sticky="ew", padx=2)
    ttk.Button(helper, text="Make pattern",
               command=lambda: example.get().strip() and value.set(from_example(example.get()))).grid(row=4, column=3)

    result = ttk.Label(box, wraplength=440, justify="left")
    result.grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 2))
    matches = tk.Listbox(box, height=6)
    matches.grid(row=6, column=0, columnspan=2, sticky="nsew")

    def add(*_):
        if "disabled" not in ok.state():
            on_add("\n".join(build_rules(kind.get(), value.get(), action.get() == "only")))
            win.destroy()

    buttons = ttk.Frame(box)
    buttons.grid(row=7, column=0, columnspan=2, sticky="e", pady=(6, 0))
    ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="left", padx=8)
    ok = ttk.Button(buttons, text="Add rule", style="Accent.TButton", command=add)
    ok.pack(side="left")

    def update(*_):
        hint["text"] = "Example: " + RULE_KINDS[kind.get()]
        if kind.get() == "Regex":
            helper.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        else:
            helper.grid_remove()
        matches.delete(0, "end")
        lines = build_rules(kind.get(), value.get())
        ok.state(["disabled"])
        if not lines:
            result["text"] = "Type a value to see which files match."
            return
        try:
            test = Rules(lines, [], ignore_case)
        except ValueError as err:
            result["text"] = str(err)
            return
        ok.state(["!disabled"])
        hits = []
        for rel in files:
            parts = rel.split("/")
            if any(test.skipped("/".join(parts[:i + 1])) for i in range(len(parts))):
                hits.append(rel)
        verb = "copied (nothing else)" if action.get() == "only" else "skipped"
        result["text"] = (f"{len(hits)} of {len(files)} files checked would be {verb}."
                          if files else "Choose a From folder to see matching files.")
        matches.insert("end", *hits[:200])

    pending = []

    def typed(*_):
        ok.state(["disabled"])  # until the new value has been checked
        while pending:
            win.after_cancel(pending.pop())
        pending.append(win.after(200, update))

    value.trace_add("write", typed)
    chooser.bind("<<ComboboxSelected>>", lambda e: (value.set(""), update()))
    win.bind("<Return>", add)
    win.bind("<Escape>", lambda e: win.destroy())
    update()
    win.geometry(f"+{app.winfo_rootx() + 60}+{app.winfo_rooty() + 60}")
    win.grab_set()
    entry.focus_set()
    return win


def gui():
    import json, tkinter as tk
    from tkinter import filedialog as fd, ttk

    try:
        with open(SETTINGS, encoding="utf-8") as f:
            saved = dict(json.load(f))
    except (OSError, ValueError, TypeError):
        saved = {}
    if NT:  # sharp text on high-DPI screens
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
    app = tk.Tk()
    app.title("DirCopy")
    scale = app.winfo_fpixels("1i") / 96
    app.geometry(f"{int(820 * scale)}x{min(int(600 * scale), app.winfo_screenheight() - 80)}")
    app.minsize(int(700 * scale), int(440 * scale))
    font = "Segoe UI" if NT else "TkDefaultFont"

    def var(key, default, kind=tk.StringVar):
        return kind(value=saved.get(key, default))

    v = {k: var(k, "") for k in ("source", "dest", "list_file", "record", "max_mb", "days")}
    v["mode"] = var("mode", "all")
    v["threads"] = var("threads", "8")
    for key, default in (("update", False), ("ignore_case", NT), ("robo", NT), ("dark", False)):
        v[key] = var(key, default, tk.BooleanVar)

    def button(parent, text, command, style="TButton"):
        return ttk.Button(parent, text=text, command=command, style=style)

    def path_row(parent, row, label, key, asks):
        ttk.Label(parent, text=label, style="Panel.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 10))
        ttk.Entry(parent, textvariable=v[key]).grid(row=row, column=1, sticky="ew", pady=1)
        box = ttk.Frame(parent, style="Panel.TFrame")
        box.grid(row=row, column=2, sticky="w")
        for text, ask in asks:
            def pick(ask=ask, key=key):
                extra = {}
                if ask == fd.asksaveasfilename:
                    extra = {"defaultextension": ".txt", "confirmoverwrite": False}
                path = ask(**extra)
                if path:
                    v[key].set(path)
            button(box, text, pick).pack(side="left", padx=(6, 0))

    def panel(parent):
        frame = ttk.Frame(parent, style="Panel.TFrame", padding=(8, 4))
        frame.columnconfigure(1, weight=1)
        return frame

    page = ttk.Frame(app, padding=6)
    page.pack(fill="both", expand=True)
    folders = panel(page)
    folders.pack(fill="x")
    path_row(folders, 0, "From", "source", [("Choose…", fd.askdirectory)])
    path_row(folders, 1, "To", "dest", [("Choose…", fd.askdirectory)])

    what = panel(page)
    what.pack(fill="x", pady=(2, 0))
    choices = ttk.Frame(what, style="Panel.TFrame")
    choices.grid(row=0, column=0, columnspan=3, sticky="w")
    for key, text in MODES.items():
        ttk.Radiobutton(choices, text=text, value=key, variable=v["mode"],
                        command=lambda: show_list()).pack(side="left", padx=(0, 18))
    listing = ttk.Frame(what, style="Panel.TFrame")
    listing.columnconfigure(1, weight=1)

    def generate():
        folder = fd.askdirectory(title="Folder whose files go in the list")
        out = folder and fd.asksaveasfilename(title="Save list as", defaultextension=".txt",
                                              confirmoverwrite=False)
        if out:
            v["list_file"].set(out)
            launch(lambda: f"Listed {make_list(folder, out)} files in {out}")

    path_row(listing, 0, "List", "list_file", [("File…", fd.askopenfilename),
             ("Folder…", fd.askdirectory)])
    button(listing.grid_slaves(row=0, column=2)[0], "Make list…", generate).pack(side="left", padx=(6, 0))

    def show_list():
        if v["mode"].get() == "all":
            listing.grid_remove()
        else:
            listing.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(2, 0))

    rulebox = panel(page)
    rulebox.pack(fill="x", pady=(2, 0))
    rulebox.columnconfigure(1, weight=1)
    ttk.Label(rulebox, text="Rules", style="Panel.TLabel").grid(row=0, column=0, sticky="nw", padx=(0, 10))
    rules = tk.Text(rulebox, height=2, width=20, relief="flat", highlightthickness=1, undo=True)
    rules.grid(row=0, column=1, sticky="ew")
    rules.insert("1.0", saved.get("rules", ""))
    button(rulebox, "＋ Add rule", lambda: rule_dialog(
        app, v["source"].get().strip(), v["ignore_case"].get(), add_rule,
        THEMES[v["dark"].get()][0])).grid(row=0, column=2, sticky="n", padx=(6, 0))
    more = panel(page)
    opts = ttk.Frame(more, style="Panel.TFrame")
    opts.grid(row=2, column=0, columnspan=3, sticky="w")
    for i, (key, text) in enumerate((("update", "Update older files (keeps a backup)"),
                                     ("ignore_case", "Ignore upper/lower case"),
                                     ("robo", "Use Robocopy"))):
        box = ttk.Checkbutton(opts, text=text, variable=v[key])
        box.grid(row=0, column=i * 2, columnspan=2, sticky="w", padx=(0, 16))
        if key == "robo" and not NT:
            box.state(["disabled"])
    for i, (key, text) in enumerate((("max_mb", "Largest file (MB)"), ("days", "Changed in last (days)"),
                                     ("threads", "Threads"))):
        ttk.Label(opts, text=text, style="Panel.TLabel").grid(row=1, column=i * 2, sticky="w", pady=(8, 0))
        ttk.Entry(opts, textvariable=v[key], width=7).grid(row=1, column=i * 2 + 1, padx=(6, 16), pady=(8, 0), sticky="w")
    path_row(more, 3, "History file", "record", [("Choose…", fd.asksaveasfilename)])

    bar = ttk.Frame(page)
    bar.pack(fill="x", pady=4)

    def toggle_more():
        if more.winfo_ismapped():
            more.pack_forget()
            more_button["text"] = "More options"
        else:
            more.pack(fill="x", pady=(2, 0), before=bar)
            more_button["text"] = "Fewer options"

    more_button = button(bar, "More options", toggle_more)
    more_button.pack(side="left")
    ttk.Checkbutton(bar, text="Dark", style="Bar.TCheckbutton", variable=v["dark"],
                    command=lambda: theme()).pack(side="left", padx=10)
    copy_button = button(bar, "Copy files", lambda: start(False), "Accent.TButton")
    copy_button.pack(side="right")
    preview_button = button(bar, "Preview", lambda: start(True))
    preview_button.pack(side="right", padx=8)
    cancel_button = button(bar, "Cancel", lambda: stop.set())
    pause_button = button(bar, "Pause", lambda: pause.clear() if pause.is_set() else pause.set())

    meter = ttk.Progressbar(page, maximum=1000)
    meter.pack(fill="x")
    status = ttk.Label(page, text="Choose two folders, then preview.", wraplength=int(880 * scale))
    status.pack(fill="x", pady=2)

    head = ttk.Frame(page)
    head.pack(fill="x", pady=(0, 2))
    view, search = tk.StringVar(value="All"), tk.StringVar()
    tabs = {}
    for name in VIEWS:
        tabs[name] = ttk.Radiobutton(head, text=name, value=name, variable=view,
                                     style="Tab.TRadiobutton", command=lambda: refill())
        tabs[name].pack(side="left", padx=(0, 4))
    report_button = button(head, "Open report", None)
    report_button.pack(side="right")
    report_button.state(["disabled"])
    ttk.Entry(head, textvariable=search, width=20).pack(side="right", padx=8)
    ttk.Label(head, text="Find").pack(side="right")

    holder = ttk.Frame(page)
    holder.pack(fill="both", expand=True)
    table = ttk.Treeview(holder, columns=("status", "file", "size", "note"), show="headings", height=5)
    scroll = ttk.Scrollbar(holder, orient="vertical", command=table.yview)
    table.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    table.pack(side="left", fill="both", expand=True)

    totals = dict.fromkeys(VIEWS, 0)
    rows, shown, order = [], {}, {"key": None, "reverse": False}
    messages, stop, pause = queue.Queue(), threading.Event(), threading.Event()
    state = {"worker": None, "progress": None, "preview": False}

    def add(item):
        if len(shown) >= MAX_ROWS:
            return
        kind, rel, size, detail = item
        if kind not in VIEWS[view.get()] or search.get().lower() not in rel.lower():
            return
        if not detail and kind == "DIFFERS":
            detail = "Size differs, so left unchanged"
        tag = next(g for g in COLOURS if kind in VIEWS[g])
        iid = table.insert("", "end", tags=(tag,),
                           values=(LABELS[kind], rel.replace("/", os.sep), human(size), detail))
        shown[iid] = rel

    def refill(*_):
        table.delete(*table.get_children())
        shown.clear()
        if order["key"] is not None:
            sort = [lambda r: LABELS[r[0]], lambda r: r[1].lower(),
                    lambda r: r[2] or 0, lambda r: r[3]][order["key"]]
            rows.sort(key=sort, reverse=order["reverse"])
        for item in rows:
            add(item)

    def sort_by(key):
        order.update(key=key, reverse=order["key"] == key and not order["reverse"])
        refill()

    for i, (name, width) in enumerate((("status", 110), ("file", 430), ("size", 90), ("note", 200))):
        table.heading(name, text=name.title(), command=lambda i=i: sort_by(i))
        table.column(name, width=int(width * scale), stretch=name in ("file", "note"),
                     anchor="e" if name == "size" else "w")
    def later(*_):
        app.after_cancel(state.get("job") or app.after(0, int))
        state["job"] = app.after(250, refill)

    search.trace_add("write", later)

    def counts():
        for name, tab in tabs.items():
            tab["text"] = f"{name} ({totals[name]})" if rows else name

    def add_rule(line):
        text = rules.get("1.0", "end").strip()
        rules.delete("1.0", "end")
        rules.insert("1.0", f"{text}\n{line}".strip())
        changed()
        status["text"] = f"Added rule “{line}”. Preview again to see the effect."

    menu = tk.Menu(app, tearoff=False)

    def context(event):
        iid = table.identify_row(event.y)
        if not iid:
            return
        table.selection_set(iid)
        rel = shown[iid]
        ext = os.path.splitext(rel)[1]
        menu.delete(0, "end")
        menu.add_command(label="Skip this file", command=lambda: add_rule(as_line(rel)))
        if ext:
            menu.add_command(label=f"Skip all {ext} files", command=lambda: add_rule("*" + ext))
        menu.add_command(label="Copy path", command=lambda: (app.clipboard_clear(), app.clipboard_append(rel)))
        menu.tk_popup(event.x_root, event.y_root)

    table.bind("<Button-2>" if sys.platform == "darwin" else "<Button-3>", context)

    def open_report(path):
        if NT:
            os.startfile(path)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])

    def changed(*_):
        if not busy():
            copy_button["text"] = "Copy files"

    def busy():
        return state["worker"] is not None and state["worker"].is_alive()

    def settings():
        data = {k: x.get() for k, x in v.items()}
        data["rules"] = rules.get("1.0", "end").strip()
        try:
            with open(SETTINGS, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            pass

    def launch(job):
        if busy():
            return
        settings()
        stop.clear()
        pause.clear()
        rows.clear()
        totals.update(dict.fromkeys(VIEWS, 0))
        order["key"] = None
        view.set("All")
        refill()
        counts()
        report_button.state(["disabled"])
        meter["value"] = 0
        state["progress"] = None
        status["text"] = "Working…"

        def work():
            try:
                messages.put(job())
            except Exception as err:
                messages.put(f"ERROR: {err}")

        state["worker"] = threading.Thread(target=work, daemon=True)
        state["worker"].start()
        copy_button.state(["disabled"])
        preview_button.state(["disabled"])
        cancel_button.pack(side="right")
        pause_button.pack(side="right", padx=8)

    def start(dry_run):
        if busy():
            return
        s = {k: x.get() for k, x in v.items()}
        mode = s["mode"]
        if mode != "all" and not s["list_file"].strip():
            status["text"] = "Choose a list, or switch to “Everything missing”."
            return
        try:
            args = dict(threads=int(s["threads"]), max_mb=float(s["max_mb"] or 0),
                        days=float(s["days"] or 0))
        except ValueError:
            status["text"] = "Threads, size and days must be numbers."
            return
        args.update(source=s["source"].strip(), dest=s["dest"].strip(),
                    list_file=s["list_file"].strip() if mode != "all" else None,
                    record=s["record"].strip(), copy_list=mode == "only",
                    rule_text=rules.get("1.0", "end"), dry_run=dry_run, update=s["update"],
                    ignore_case=s["ignore_case"], engine="auto" if s["robo"] else "python")
        state["preview"] = dry_run
        copy_button["text"] = "Copy files"
        launch(lambda: summary(run(**args, log=messages.put, on_item=messages.put, stop=stop,
                                   pause=pause, progress=lambda *p: state.update(progress=p))))

    def finished(text):
        planned = [r for r in rows if r[0].startswith("WOULD")]
        problems = sum(r[0] in VIEWS["Needs attention"] for r in rows)
        note = f" {problems} need attention." if problems else ""
        if len(rows) > MAX_ROWS:
            note += f" The table shows up to {MAX_ROWS}; use Find or the report for the rest."
        if text.startswith("ERROR"):
            status["text"] = text
        elif text.startswith("Listed"):
            status["text"] = text
        elif stop.is_set():
            status["text"] = "Cancelled. " + text.replace("Done. ", "")
        elif state["preview"]:
            n = len(planned)
            size = human(sum(r[2] or 0 for r in planned))
            status["text"] = (f"{n} file{'s' * (n != 1)} to copy ({size})." if n else "No files to copy.") + note
            if n:
                copy_button["text"] = f"Copy {n} file{'s' * (n != 1)}"
        else:
            done = sum(r[0] in ("COPIED", "UPDATED") for r in rows)
            status["text"] = f"Finished. {done} files copied." + note
            meter["value"] = 1000

    def poll():
        for _ in range(500):
            if messages.empty():
                break
            m = messages.get()
            if isinstance(m, tuple):
                rows.append(m)
                for name in VIEWS:
                    totals[name] += m[0] in VIEWS[name]
                add(m)
                state["dirty"] = True
            elif m.startswith("Report: "):
                path = m[len("Report: "):]
                if os.path.isfile(path):
                    report_button.configure(command=lambda p=path: open_report(p))
                    report_button.state(["!disabled"])
            elif m.startswith(("Done.", "ERROR", "Listed")):
                state["final"] = m
        if state.pop("dirty", False):
            counts()
        if busy():
            pause_button["text"] = "Resume" if pause.is_set() else "Pause"
            if pause.is_set():
                status["text"] = "Paused"
            elif state["progress"]:
                sent, total, rel = state["progress"]
                meter["value"] = 1000 * sent / max(total, 1)
                status["text"] = f"{human(sent)} of {human(total)}: {rel}"
        elif messages.empty() and "final" in state:
            copy_button.state(["!disabled"])
            preview_button.state(["!disabled"])
            cancel_button.pack_forget()
            pause_button.pack_forget()
            finished(state.pop("final"))
        app.after(100, poll)

    def theme():
        bg, panel_bg, fg, muted, line, accent, green, red = THEMES[v["dark"].get()]
        s = ttk.Style()
        s.theme_use("clam")
        s.configure(".", background=bg, foreground=fg, fieldbackground=panel_bg, font=(font, 10),
                    bordercolor=line, lightcolor=line, darkcolor=line, troughcolor=line,
                    insertcolor=fg, focuscolor=accent)
        s.configure("Panel.TFrame", background=panel_bg)
        s.configure("Panel.TLabel", background=panel_bg)
        s.configure("Muted.TLabel", background=panel_bg, foreground=muted)
        for name in ("TRadiobutton", "TCheckbutton"):
            s.configure(name, background=panel_bg, indicatorbackground=panel_bg, indicatorforeground=accent)
            s.map(name, background=[("active", panel_bg)])
        s.configure("Bar.TCheckbutton", background=bg)
        s.map("Bar.TCheckbutton", background=[("active", bg)])
        s.layout("Bar.TRadiobutton", s.layout("TRadiobutton"))
        s.configure("Bar.TRadiobutton", background=bg)
        s.map("Bar.TRadiobutton", background=[("active", bg)])
        s.configure("TButton", background=panel_bg, padding=(10, 1))
        s.map("TButton", background=[("active", line)], foreground=[("disabled", muted)])
        s.configure("Accent.TButton", background=accent, foreground="#ffffff", font=(font, 10, "bold"),
                    padding=(16, 2))
        s.map("Accent.TButton", background=[("disabled", line), ("active", accent)])
        s.layout("Tab.TRadiobutton", s.layout("TButton"))
        s.configure("Tab.TRadiobutton", background=bg, padding=(8, 1), anchor="center")
        s.map("Tab.TRadiobutton", background=[("selected", accent), ("active", line)],
              foreground=[("selected", "#ffffff")])
        s.configure("Horizontal.TProgressbar", background=accent, thickness=4)
        s.configure("Treeview", background=panel_bg, fieldbackground=panel_bg, rowheight=int(21 * scale))
        s.configure("Treeview.Heading", background=bg, font=(font, 10, "bold"), padding=1)
        s.map("Treeview", background=[("selected", accent)], foreground=[("selected", "#ffffff")])
        app.configure(background=bg)
        rules.configure(background=panel_bg, foreground=fg, insertbackground=fg,
                        highlightbackground=line, highlightcolor=accent, font=(font, 10))
        menu.configure(background=panel_bg, foreground=fg)
        for group, colour in zip(COLOURS, (green, red, muted)):
            table.tag_configure(group, foreground=colour)

    def close():
        settings()
        stop.set()
        app.after(100, finish)

    def finish():
        app.after(100, finish) if busy() else app.destroy()

    for x in v.values():
        x.trace_add("write", changed)
    rules.bind("<KeyRelease>", changed)
    app.bind("<Control-p>", lambda e: start(True))
    app.bind("<Control-Return>", lambda e: start(False))
    app.bind("<Escape>", lambda e: stop.set())
    app.protocol("WM_DELETE_WINDOW", close)
    theme()
    show_list()
    poll()
    app.mainloop()


def main():
    if len(sys.argv) == 1:
        return gui()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source")
    p.add_argument("dest", nargs="?")
    p.add_argument("-s", "--list", dest="list_file")
    p.add_argument("-c", "--copy-list", action="store_true", help="the list names what to copy")
    p.add_argument("-r", "--rule", action="append", default=[])
    p.add_argument("-n", "--dry-run", action="store_true")
    p.add_argument("-i", "--ignore-case", action="store_true", default=NT)
    p.add_argument("-u", "--update", action="store_true")
    p.add_argument("--record", help="add copied and already present files to this list")
    p.add_argument("--log", dest="log_csv")
    p.add_argument("--engine", choices=["auto", "robocopy", "python"], default="auto")
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--max-mb", type=float, default=0)
    p.add_argument("--days", type=float, default=0)
    p.add_argument("--make-list", metavar="FILE", help="only list the files in SOURCE")
    a = vars(p.parse_args())
    if sys.stdout:
        sys.stdout.reconfigure(errors="replace")
    listing, rule = a.pop("make_list"), a.pop("rule")
    try:
        if listing:
            print(f"Listed {make_list(a['source'], listing)} files")
            return
        counts = run(**a, rule_text="\n".join(rule))
    except (ValueError, OSError) as err:
        sys.exit(f"ERROR: {err}")
    except KeyboardInterrupt:
        sys.exit(130)
    print(summary(counts))
    sys.exit(1 if counts["ERROR"] else 0)


if __name__ == "__main__":
    main()
