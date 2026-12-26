"""관리 대상(등록한 저장소와 그룹)과 예전 판 관리 폴더 설정의 이전."""
from conftest import g

from repo_sync.core import repos as R
from repo_sync.core import settings


def _init(path):
    path.mkdir(parents=True)
    g(path, "init", "-q")
    return path


def test_old_managed_folders_move_into_registered_repos(tmp_path):
    """관리 폴더 아래에서 찾은 저장소를 등록 목록으로 옮기고, 관리 제외는 빼며, 그룹과 자동 동기화는 그대로 둔다."""
    ws = tmp_path / "ws"
    a, b = _init(ws / "a"), _init(ws / "group" / "b")
    skipped = _init(ws / "skip" / "c")
    solo = _init(tmp_path / "solo")
    gone = tmp_path / "unplugged"
    group = {"name": "앱", "repos": [str(R.real(b))], "sync_mode": "interval", "sync_minutes": 30, "sync_time": "09:00"}
    settings.save({"roots": [str(ws), str(gone)], "home": str(ws), "excludes": [str(ws / "skip")],
                   "repos": [str(solo)], "groups": [group], "automation": {"sync_mode": "off"}})

    config = R.load()
    assert config.repos == [R.real(a), R.real(b), solo]  # 관리 폴더에서 찾은 것, 그다음 원래 등록한 것
    assert R.real(skipped) not in config.repos
    assert config.groups_of(b) == ["앱"] and config.groups[0].sync_minutes == 30
    data = settings.load()
    assert "home" not in data and data["automation"] == {"sync_mode": "off"}
    assert data["roots"] == [str(gone)]  # 폴더가 없는 관리 폴더만 남겨 두고 나중에 옮긴다

    assert R.load().repos == config.repos and settings.load() == data  # 다시 불러도 같다

    late = _init(gone / "d")
    assert R.load().repos[0] == R.real(late)  # 나중에 옮긴 것도 앞에 들어간다
    assert not {"roots", "home", "excludes"} & settings.load().keys()


def test_oldest_home_setting_moves_too(tmp_path):
    ws = tmp_path / "ws"
    a = _init(ws / "a")
    settings.save({"home": str(ws)})
    assert R.load().repos == [R.real(a)] and "home" not in settings.load()


def test_register_and_unregister_keep_files(tmp_path):
    repo, plain = _init(tmp_path / "r"), tmp_path / "plain"
    plain.mkdir()
    config = R.Config()
    assert config.register(plain).startswith("Git 저장소")
    assert config.register(repo) is None and config.managed() == [R.real(repo)]
    assert config.register(repo) == "이미 관리 대상임"
    config.groups.append(R.Group("g", [str(R.real(repo))]))
    config.unregister(repo)
    assert config.repos == [] and config.groups[0].repos == [] and repo.is_dir()


def test_same_folder_written_differently_is_one_repo(tmp_path):
    """나-14. 대소문자나 한글 조합 방식만 다른 경로는 같은 저장소다(그렇게 구분하는 디스크에서는 다른 폴더다)."""
    import unicodedata

    import pytest
    from repo_sync import tools
    repo = _init(tmp_path / "한글Repo")
    other = tmp_path / unicodedata.normalize("NFD", "한글rEPO")
    if not other.exists():
        pytest.skip("이름의 대소문자·조합 방식을 구분하는 디스크")
    config = R.Config()
    assert config.register(repo) is None and config.register(other) == "이미 관리 대상임"
    config.add_repo(other)
    assert config.repos == [R.real(repo)]
    config.repos.append(other)  # 예전 판에서 이미 두 번 등록된 경우
    assert config.managed() == [R.real(repo)]
    config.repos.pop()
    assert tools._find_one(config.repos, str(other)) == R.real(repo)
