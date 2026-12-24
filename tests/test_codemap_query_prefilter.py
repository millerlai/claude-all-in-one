"""#450 item 2: git grep picks which files a query's text scan opens.

It only narrows what is read. The hits, their lines and their scores still come
from matching_lines, so every row must be the one a scan of all files gives,
also where git's idea of a file differs from read_tracked's."""
import os
import subprocess

import pytest

import codemap_index as idx
import codemap_inventory as inventory
import codemap_query
import codemap_store
import preflight
from codemap_repo import git, make_repo, write

ALL = 10 ** 6       # a limit no index hit list fills, so the scan always runs

TEXTS = {
    "plain.txt": "a Needle here\n",
    "name with 中文.txt": "NEEDLE\n",
    "none.txt": "nothing here\n",
    ".gitattributes": "*.bin1 binary\n*.nodiff -diff\n*.u16 working-tree-encoding=UTF-16\n",
    "attr.bin1": "needle\n",
    "attr.nodiff": "needle\n",
    "kelvin.txt": "needle \u212aelvin\n",       # lower() turns U+212A into "k"
    "dotted.txt": "needle RA\u0130L\n",         # and U+0130 into "i" + a combining dot
    "only_kelvin.txt": "\u212aelvin\n",
    "only_dotted.txt": "RA\u0130\n",
    "big.txt": "needle\n" + "x\n" * 600000,
    "assumed.txt": "nothing\n",
    "skipped.txt": "nothing\n",
    "dirty.txt": "nothing\n",
    "gone.txt": "needle\n",
}
RAW = {
    "latin1.txt": b"\xe9\xe8 needle\n",
    "crlf.txt": b"x\r\nneedle\r\n",
    "nul_first.dat": b"\0needle\n",
    "nul_late.dat": b"needle\n" + b"x" * 9000 + b"\0\n",
}


@pytest.fixture
def repo(tmp_path):
    for rel, data in RAW.items():
        write(tmp_path, rel, data, binary=True)
    top = make_repo(tmp_path, TEXTS)
    write(tmp_path, "intent.txt", "needle\n")
    git(tmp_path, "add", "-N", "intent.txt")
    write(tmp_path, "untracked.txt", "needle\n")
    git(tmp_path, "update-index", "--assume-unchanged", "assumed.txt")
    git(tmp_path, "update-index", "--skip-worktree", "skipped.txt")
    for rel in ("assumed.txt", "skipped.txt", "dirty.txt"):
        write(tmp_path, rel, "needle now\n")
    os.remove(os.path.join(top, "gone.txt"))
    idx.build(top)
    return top, codemap_store.load(top)


def _both(monkeypatch, top, index, text):
    got = codemap_query.query(top, index, text, ALL)
    with monkeypatch.context() as patched:
        patched.setattr(inventory, "files_holding", lambda top, words: None)
        return got, codemap_query.query(top, index, text, ALL)


def _count_reads(monkeypatch):
    reads = []
    real = inventory.read_tracked

    def counting(*args, **kwargs):
        reads.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(inventory, "read_tracked", counting)
    return reads


@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
@pytest.mark.parametrize("text", ["needle", "NEEDLE now", "kelvin", "rai", "here -e", "中文",
                                  "needle 中文", "zzzqqq"])
def test_rows_are_those_of_a_full_scan(repo, monkeypatch, text, locale):
    monkeypatch.setenv("LC_ALL", locale)
    got, full = _both(monkeypatch, *repo, text)
    assert got == full


def test_every_kind_of_tracked_file_keeps_its_text_hit(repo):
    # Written out, so an empty answer on both sides cannot pass for agreement.
    top, index = repo
    hits = {h.path for h in codemap_query.query(top, index, "needle", ALL) if h.kind == "text"}
    assert hits == {"plain.txt", "name with 中文.txt", "attr.bin1", "attr.nodiff", "kelvin.txt",
                    "dotted.txt", "latin1.txt", "crlf.txt", "assumed.txt", "skipped.txt",
                    "dirty.txt", "intent.txt"}
    for text, path in (("kelvin", "only_kelvin.txt"), ("rai", "only_dotted.txt")):
        assert path in {h.path for h in codemap_query.query(top, index, text, ALL)
                        if h.kind == "text"}


def test_the_users_git_config_does_not_change_the_rows(repo, monkeypatch):
    top, index = repo
    for key, value in (("grep.fullName", "true"), ("grep.patternType", "perl"),
                       ("grep.lineNumber", "true"), ("grep.column", "true"),
                       ("color.ui", "always"), ("submodule.recurse", "true")):
        git(top, "config", key, value)
    got, full = _both(monkeypatch, top, index, "needle")
    assert got == full


def test_names_are_relative_to_the_directory_asked_about(tmp_path):
    make_repo(tmp_path, {"sub/a.txt": "needle\n", "b.txt": "needle\n"})
    git(tmp_path, "config", "grep.fullName", "true")
    assert inventory.files_holding(str(tmp_path / "sub"), ["needle"]) == {"a.txt"}
    assert [p for _, p, _ in inventory.list_tracked(str(tmp_path / "sub"))] == ["a.txt"]


def test_files_without_the_words_stay_unread(tmp_path, monkeypatch):
    top = make_repo(tmp_path, {"a.txt": "needle\n", "b.txt": "other\n", "c.txt": "none\n"})
    idx.build(top)
    index = codemap_store.load(top)
    reads = _count_reads(monkeypatch)
    codemap_query.query(top, index, "needle", ALL)
    assert reads == ["a.txt"]


def test_a_word_that_is_not_ascii_reads_every_file(tmp_path, monkeypatch):
    top = make_repo(tmp_path, {"a.txt": "\u00c9COLE\n", "b.txt": "other\n"})
    idx.build(top)
    index = codemap_store.load(top)
    reads = _count_reads(monkeypatch)
    hits = codemap_query.query(top, index, "\u00e9cole", ALL)
    assert [h.path for h in hits] == ["a.txt"]
    assert reads == ["a.txt", "b.txt"]


@pytest.mark.parametrize("command", ["grep", "ls-files"])
@pytest.mark.parametrize("answer", [None, subprocess.CompletedProcess([], 128, b"", b"fatal")])
def test_a_git_that_fails_means_every_file_is_read(tmp_path, monkeypatch, command, answer):
    top = make_repo(tmp_path, {"a.txt": "needle\n", "b.txt": "other\n"})
    idx.build(top)
    index = codemap_store.load(top)
    real = preflight.git

    def failing(cwd, *args, **kwargs):
        # `ls-files -v` only: list_tracked's own listing has to go on working.
        if command in args and (command == "grep" or "-v" in args):
            return answer
        return real(cwd, *args, **kwargs)

    monkeypatch.setattr(preflight, "git", failing)
    reads = _count_reads(monkeypatch)
    hits = codemap_query.query(top, index, "needle", ALL)
    assert [h.path for h in hits] == ["a.txt"]
    assert reads == ["a.txt", "b.txt"]


@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
def test_looking_for_the_kelvin_sign_does_not_open_every_file_with_a_k(tmp_path, monkeypatch, locale):
    # With -i git folds U+212A to "k" in a UTF-8 locale: one pattern list for
    # both would open nearly every file and undo the prefilter.
    monkeypatch.setenv("LC_ALL", locale)
    make_repo(tmp_path, {"a.txt": "kind of ink\n", "b.txt": "\u212aIWI\n", "c.txt": "kiwi\n"})
    assert inventory.files_holding(str(tmp_path), ["kiwi"]) == {"b.txt", "c.txt"}
