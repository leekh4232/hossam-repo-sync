"""여러 저장소에 같은 작업을 동시에 한다. 저장소 안의 단계 순서는 작업 함수가 정하고, 여기서는 순서만 나눈다.

시간 대부분이 원격(fetch·push)을 기다리는 데 쓰이므로 서로 상관없는 저장소는 동시에 한다.
서로 얽힌 저장소는 한 묶음으로 보고 묶음 안에서는 원래 순서대로 하나씩 한다.
  - 같은 저장소의 워크트리: 저장소 폴더(.git)를 함께 써서 동시에 fetch 하면 ref 잠금에서 실패한다
  - 같은 원격을 받아 둔 저장소: 동시에 push 하면 한쪽이 앞서 있다며 거절된다
  - 서브모듈의 원격과 같은 원격을 받아 둔 저장소: 상위 저장소가 서브모듈을 push 하는 동안 엇갈린다
"""
from __future__ import annotations

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from posixpath import normpath

from .git import git_run

PARALLEL = 8  # 동시에 다루는 저장소 수. 원격 확인(check_all)과 창의 새로 고침이 써 오던 값


def _url_key(url: str) -> str:
    """같은 원격이면 같은 글이 되게 줄인다. git@host:a/b.git, https://host/a/b, ssh://git@host/a/b → host/a/b

    윈도우의 폴더 원격(C:\\remotes\\a.git)도 / 로 바꿔 c/remotes/a 꼴로 맞추고, a/../b 같은 상대 경로도 푼다.
    """
    url = url.strip().replace("\\", "/").rstrip("/").removesuffix(".git").lower()
    url = re.sub(r"^[a-z+]+://", "", url)
    url = re.sub(r"^[^@/]+@", "", url)
    return normpath(re.sub(r"^([^/:]+):(?!\d+/)", r"\1/", url))  # scp 꼴의 host:path. host:22/path 같은 포트는 그대로 둔다


def _config_values(repo: Path, pattern: str, *file: str) -> list[str]:
    r = git_run(repo, "config", *file, "-z", "--get-regexp", pattern)
    return [e.partition("\n")[2] for e in r.text.split("\0") if e] if r.ok else []


def _keys(repo: Path) -> set[str]:
    """repo 와 얽힌 것의 이름들. 이름이 하나라도 겹치는 저장소끼리 한 묶음이 된다."""
    r = git_run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(r.text.strip()) if r.ok else repo
    keys = {"dir:" + str(common.resolve())}
    remotes = [_url_key(u) for u in _config_values(repo, r"^remote\..*\.url$")]
    keys |= {"url:" + u for u in remotes}
    if os.path.isfile(repo / ".gitmodules"):  # 접근할 수 없는 저장소면 거짓. 오류는 그 저장소의 작업이 알린다
        for url in _config_values(repo, r"^submodule\..*\.url$", "-f", ".gitmodules"):
            if url.startswith(("./", "../")):  # 상위 저장소의 원격을 기준으로 한 주소
                if not remotes:
                    continue
                url = remotes[0] + "/" + url  # _url_key 가 ../ 를 푼다
            keys.add("url:" + _url_key(url))
    return keys


def groups(repos: list[Path]) -> list[list[Path]]:
    """동시에 해도 되는 묶음으로 나눈다. 묶음과 묶음 안의 저장소는 repos 의 순서를 따른다."""
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        keys = list(pool.map(_keys, repos))
    owner: dict[str, int] = {}  # 이름 → 그 이름을 처음 가진 저장소
    parent = list(range(len(repos)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    for i, ks in enumerate(keys):
        for k in ks:
            if k in owner:
                first, later = sorted((root(i), root(owner[k])))
                parent[later] = first  # 앞선 저장소를 대표로 두어 묶음의 순서가 repos 순서를 따르게 한다
            else:
                owner[k] = i
    out: dict[int, list[Path]] = {}
    for i, repo in enumerate(repos):
        out.setdefault(root(i), []).append(repo)
    return list(out.values())


def run_many(repos: list[Path], job, on_start=None, on_result=None, stop=None) -> list:
    """repos 마다 job(repo) 을 하고 결과를 repos 순서로 돌려준다. 하지 않은 저장소는 빠진다.

    on_start(repo)·on_result(결과) 는 저장소를 시작하고 끝낼 때마다 부른다. 여러 스레드에서 불리지만
    한 번에 하나씩만 불리므로 받는 쪽은 잠금 없이 세거나 출력해도 된다.
    stop(threading.Event) 이 켜지면 새 저장소는 시작하지 않고 하던 저장소들까지만 마친다.
    """
    done: dict[Path, object] = {}
    notify = threading.Lock()

    def work(group: list[Path]) -> None:
        for repo in group:
            if stop is not None and stop.is_set():
                return
            if on_start:
                with notify:
                    on_start(repo)
            result = job(repo)
            with notify:
                done[repo] = result
                if on_result:
                    on_result(result)

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        for f in [pool.submit(work, g) for g in groups(repos)]:
            f.result()  # 작업 안의 예외를 여기서 다시 낸다
    return [done[r] for r in repos if r in done]
