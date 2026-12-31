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


def gui():
    import tkinter as tk
    from tkinter import filedialog as fd, ttk

    app = tk.Tk()
    app.title("DirCopy Manager")
    app.minsize(760, 660)
    app.columnconfigure(1, weight=1)
    app.rowconfigure(11, weight=1)
    v = {}
    paths = [("source", "Source folder", fd.askdirectory),
             ("dest", "Destination folder", fd.askdirectory),
             ("list_file", "List (file or folder)", fd.askopenfilename),
             ("record", "Copy history file", fd.asksaveasfilename)]
    for row, (key, label, ask) in enumerate(paths):
        v[key] = tk.StringVar()
        row += row > 2  # leave row 3 for the list type

        def browse(var=v[key], ask=ask, key=key):
            extra = {}
            if ask == fd.asksaveasfilename:
                extra["defaultextension"] = ".txt"
                extra["confirmoverwrite"] = False  # the list is merged
            path = ask(**extra)
            if path:
                var.set(path)

        ttk.Label(app, text=label).grid(row=row, column=0, sticky="w", padx=8)
        ttk.Entry(app, textvariable=v[key]).grid(row=row, column=1, sticky="ew", pady=2)
        if key != "list_file":
            ttk.Button(app, text="Browse", command=browse).grid(row=row, column=2, padx=8)
            continue
        both = ttk.Frame(app)
        both.grid(row=row, column=2, padx=8)

        def folder(var=v[key]):
            path = fd.askdirectory()
            if path:
                var.set(path)

        ttk.Button(both, text="File", width=6, command=browse).pack(side="left")
        ttk.Button(both, text="Folder", width=6, command=folder).pack(side="left")

    mode = tk.BooleanVar()
    kinds = ttk.Frame(app)
    kinds.grid(row=3, column=1, sticky="w")
    ttk.Label(app, text="Use list as").grid(row=3, column=0, sticky="w", padx=8)
    ttk.Radiobutton(kinds, text="Skip list", variable=mode, value=False).pack(side="left")
    ttk.Radiobutton(kinds, text="Copy list", variable=mode, value=True).pack(side="left", padx=12)

    ttk.Label(app, text="Extra rules (one per line)\n*.tmp  skips these\n+ *.jpg  copies only these").grid(
        row=6, column=0, sticky="nw", padx=8)
    rules = tk.Text(app, height=4)
    rules.grid(row=6, column=1, columnspan=2, sticky="ew", padx=(0, 8), pady=4)
    opts = ttk.Frame(app)
    opts.grid(row=7, column=0, columnspan=3, pady=4)
    update, ignore = tk.BooleanVar(), tk.BooleanVar(value=NT)
    ttk.Checkbutton(opts, text="Update older files (with backup)", variable=update).pack(side="left")
    ttk.Checkbutton(opts, text="Ignore case", variable=ignore).pack(side="left", padx=8)
    nums = {}
    for key, label in (("max_mb", "Max MB"), ("days", "Changed in last days")):
        ttk.Label(opts, text=label).pack(side="left", padx=4)
        nums[key] = tk.StringVar()
        ttk.Entry(opts, textvariable=nums[key], width=7).pack(side="left")
    engines = ttk.Frame(app)
    engines.grid(row=5, column=0, columnspan=3, pady=2)
    robo, threads = tk.BooleanVar(value=NT), tk.StringVar(value="8")
    box = ttk.Checkbutton(engines, text="Use Robocopy (Windows)", variable=robo)
    box.pack(side="left")
    if not NT:
        box.state(["disabled"])
    ttk.Label(engines, text="Threads").pack(side="left", padx=8)
    ttk.Spinbox(engines, from_=1, to=128, textvariable=threads, width=5).pack(side="left")
    bar = ttk.Frame(app)
    bar.grid(row=8, column=0, columnspan=3, pady=4)
    meter = ttk.Progressbar(app, maximum=1000)
    meter.grid(row=9, column=0, columnspan=3, sticky="ew", padx=8)
    status = ttk.Label(app, text="Ready")
    status.grid(row=10, column=0, columnspan=3, sticky="w", padx=8)
    results = ttk.Frame(app)
    results.grid(row=11, column=0, columnspan=3, sticky="nsew", padx=8, pady=8)
    results.columnconfigure(0, weight=1)
    results.rowconfigure(1, weight=1)
    head = ttk.Frame(results)
    head.grid(row=0, column=0, columnspan=2, sticky="ew")
    totals = ttk.Label(head, text="No results yet", font=("TkDefaultFont", 10, "bold"))
    totals.pack(side="left")
    report_button = ttk.Button(head, text="Open report", state="disabled")
    report_button.pack(side="right")
    view = tk.StringVar(value="All")
    chooser = ttk.Combobox(head, textvariable=view, values=list(VIEWS), state="readonly", width=16)
    chooser.pack(side="right", padx=6)
    ttk.Label(head, text="Show").pack(side="right")
    table = ttk.Treeview(results, columns=("status", "file", "size", "note"), show="headings", height=9)
    table.grid(row=1, column=0, sticky="nsew", pady=4)
    scroll = ttk.Scrollbar(results, orient="vertical", command=table.yview)
    scroll.grid(row=1, column=1, sticky="ns", pady=4)
    table.configure(yscrollcommand=scroll.set)
    for group, colour in COLOURS.items():
        table.tag_configure(group, foreground=colour)
    note = ttk.Label(results, text="", wraplength=680, justify="left")
    note.grid(row=2, column=0, columnspan=2, sticky="w")
    rows, order = [], {"key": None, "reverse": False}

    def add(item):
        kind, rel, size, detail = item
        if kind not in VIEWS[view.get()]:
            return
        if not detail and kind == "DIFFERS":
            detail = "Size differs; left unchanged"
        tag = next(g for g in COLOURS if kind in VIEWS[g])
        table.insert("", "end", tags=(tag,),
                     values=(LABELS[kind], rel.replace("/", os.sep), human(size), detail))

    def refill(*_):
        table.delete(*table.get_children())
        key = order["key"]
        if key is not None:
            sort = [lambda r: LABELS[r[0]], lambda r: r[1].lower(),
                    lambda r: r[2] or 0, lambda r: r[3]][key]
            rows.sort(key=sort, reverse=order["reverse"])
        for item in rows:
            add(item)

    def sort_by(key):
        order.update(key=key, reverse=order["key"] == key and not order["reverse"])
        refill()

    for i, (name, width) in enumerate((("status", 100), ("file", 370), ("size", 80), ("note", 160))):
        table.heading(name, text=name.title(), command=lambda i=i: sort_by(i))
        table.column(name, width=width, stretch=name in ("file", "note"),
                     anchor="e" if name == "size" else "w")
    chooser.bind("<<ComboboxSelected>>", refill)

    def show_totals():
        parts = []
        for kind, label in LABELS.items():
            sizes = [r[2] or 0 for r in rows if r[0] == kind]
            if sizes:
                amount = f" ({human(sum(sizes))})" if kind in VIEWS["Copy / copied"] else ""
                parts.append(f"{label}: {len(sizes)}{amount}")
        totals["text"] = "    ".join(parts) or "No results yet"

    def open_report(path):
        if NT:
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path])
    messages, stop, pause = queue.Queue(), threading.Event(), threading.Event()
    state = {"worker": None, "progress": None}

    def busy():
        return state["worker"] is not None and state["worker"].is_alive()

    def launch(job):
        if busy():
            return
        stop.clear()
        pause.clear()
        rows.clear()
        order["key"] = None
        refill()
        show_totals()
        note["text"] = ""
        report_button.state(["disabled"])
        meter["value"] = 0
        state["progress"] = None

        def work():
            try:
                messages.put(job())
            except Exception as err:
                messages.put(f"ERROR: {err}")

        state["worker"] = threading.Thread(target=work, daemon=True)
        state["worker"].start()

    def start(dry_run):
        args = {k: x.get().strip() for k, x in v.items()}
        args.update(rule_text=rules.get("1.0", "end"), dry_run=dry_run,
                    update=update.get(), ignore_case=ignore.get(), copy_list=mode.get(),
                    engine="auto" if robo.get() else "python")
        if not threads.get().isdigit():
            status["text"] = "Threads must be a whole number."
            return
        args["threads"] = int(threads.get())
        try:
            args.update({k: float(x.get() or 0) for k, x in nums.items()})
        except ValueError:
            status["text"] = "Max MB and days must be numbers."
            return
        launch(lambda: summary(run(
            **args, log=messages.put, on_item=messages.put, stop=stop, pause=pause,
            progress=lambda *p: state.update(progress=p))))

    def generate():
        folder = fd.askdirectory(title="Folder whose files should be skipped")
        out = folder and fd.asksaveasfilename(title="Save list as", defaultextension=".txt",
                                              confirmoverwrite=False)
        if out:
            v["list_file"].set(out)
            launch(lambda: f"Listed {make_list(folder, out)} files in {out}")

    for text, command in (("Preview", lambda: start(True)), ("Start copy", lambda: start(False)),
                          ("Pause / Resume", lambda: pause.clear() if pause.is_set() else pause.set()),
                          ("Cancel", stop.set), ("Make list from folder", generate)):
        ttk.Button(bar, text=text, command=command).pack(side="left", padx=3)

    def poll():
        running = busy()
        lines = []
        while len(lines) < 500 and not messages.empty():
            lines.append(messages.get())
        changed = False
        for message in lines:
            if isinstance(message, tuple):
                rows.append(message)
                add(message)
                changed = True
            elif message.startswith("Report: "):
                path = message[len("Report: "):]
                if os.path.isfile(path):
                    report_button.configure(command=lambda p=path: open_report(p))
                    report_button.state(["!disabled"])
                else:
                    note["text"] = message
            elif not message.startswith("Done."):
                note["text"] = message
        if changed:
            show_totals()
        if state["progress"]:
            sent, total, rel = state["progress"]
            meter["value"] = 1000 * sent / max(total, 1)
            status["text"] = f"{sent / 1048576:.1f} of {total / 1048576:.1f} MB: {rel}"
        if running:
            if pause.is_set():
                status["text"] = "Paused"
        elif messages.empty():
            status["text"] = "Ready"
        app.after(100, poll)

    def close():
        stop.set()
        app.after(100, close) if busy() else app.destroy()

    app.protocol("WM_DELETE_WINDOW", close)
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
