"""저장소 맨 위 .gitignore 를 줄 단위로 고치기. 고치지 않은 줄은 바이트까지 그대로 둔다."""
from repo_sync.core import gitignore as GI


def lines_of(data: bytes):
    return GI.parse(data)


def test_parse_and_dump_keep_bytes():
    for data in (b"", b"a\n", b"a\r\nb\r\n", b"# c\n\n*.log", b"a\rb\n", "한글\n".encode(), b"\xff\xfe bad\n"):
        assert GI.dump(GI.parse(data)) == data


def test_edit_comment_remove_touch_only_chosen_lines():
    lines = lines_of(b"# head\r\nnode_modules\r\n\r\n*.log\r\n")
    assert [line.commented for line in lines] == [True, False, False, False]
    assert GI.dump(GI.edited(lines, 1, "dist/")) == b"# head\r\ndist/\r\n\r\n*.log\r\n"
    # 빈 줄과 이미 주석인 줄은 주석을 덧붙이지 않는다
    assert GI.dump(GI.commented(lines, {0, 1, 2})) == b"# head\r\n# node_modules\r\n\r\n*.log\r\n"
    assert GI.dump(GI.removed(lines, {0, 3})) == b"node_modules\r\n\r\n"
    tail = lines_of(b"a\nb")  # 줄바꿈 없이 끝나는 파일
    assert GI.dump(GI.removed(tail, {1})) == b"a"
    assert GI.dump(GI.appended(tail, "c")) == b"a\nb\nc\n"
    assert GI.dump(GI.appended(lines_of(b"x\r\n"), "y")) == b"x\r\ny\r\n"  # 파일의 줄바꿈 방식을 따른다
    assert GI.dump(GI.appended([], "y")) == b"y\n"


def test_add_skips_same_line_and_creates_file(tmp_path):
    assert GI.read(tmp_path) == []
    assert GI.add(tmp_path, "/a.txt") and not GI.add(tmp_path, "/a.txt")
    (tmp_path / ".gitignore").write_bytes(b"x\r\n/b.txt")
    assert GI.add(tmp_path, "/c.txt") and not GI.add(tmp_path, "/b.txt")
    assert (tmp_path / ".gitignore").read_bytes() == b"x\r\n/b.txt\r\n/c.txt\r\n"


def test_file_pattern_is_repo_relative_with_slashes(tmp_path):
    assert GI.file_pattern(tmp_path, tmp_path / "sub" / "a.txt") == "/sub/a.txt"
    assert GI.file_pattern("", "sub\\a.txt") == "/sub/a.txt"  # 윈도우 경로 구분
    assert GI.file_pattern("", "b[1]*.txt") == "/b\\[1]\\*.txt"
    assert GI.file_pattern("", "end ") == "/end\\ "


def test_browse_patterns(tmp_path):
    rel = GI.relative(tmp_path, tmp_path / "docs" / "build" / "out.log")
    assert rel == "docs/build/out.log"
    assert GI.browse_pattern(rel, True, False) == "*.log"
    assert GI.browse_pattern(rel, True, True) == "/docs/build/*.log"
    assert GI.browse_pattern(rel, False, False) == "out.log"
    assert GI.browse_pattern(rel, False, True) == "/docs/build/out.log"
    assert GI.browse_pattern("a.txt", True, True) == "/*.txt"  # 저장소 맨 위의 파일
    assert GI.browse_pattern("#x.txt", False, False) == "\\#x.txt"
    assert GI.browse_pattern("d/!y", False, False) == "\\!y"
    assert GI.browse_pattern("d/b[1] .txt", False, True) == "/d/b\\[1] .txt"
    assert GI.extension("d/.env") == "" and GI.extension("Makefile") == "" and GI.extension("a.tar.gz") == "gz"
    assert GI.folder_pattern("docs/build") == "/docs/build/"
    assert GI.relative(tmp_path, tmp_path) is None
    assert GI.relative(tmp_path / "repo", tmp_path / "other" / "a.txt") is None


def test_choices_for_one_file_keep_special_names_literal(tmp_path):
    """나-15. 이름에 대괄호가 든 폴더·확장자도 고른 것만 무시된다."""
    from conftest import g, write
    from repo_sync.core import git as G
    g(tmp_path, "init", "-q")
    names = ["app/[id]/a.txt", "app/i/a.txt", "x.[ab]", "x.a"]
    for name in names:
        write(tmp_path, name, "x\n")
    file, _ext, folder = [p for _t, p in G.ignore_choices("app/[id]/a.txt")]
    ext = G.ignore_choices("x.[ab]")[1][1]

    def ignored():
        return set(g(tmp_path, "ls-files", "-o", "-i", "--exclude-standard").splitlines())
    for pattern, expected in ((file, {names[0]}), (folder, {names[0]}), (ext, {names[2]})):
        (tmp_path / ".gitignore").write_text(pattern + "\n")
        assert ignored() == expected, pattern
