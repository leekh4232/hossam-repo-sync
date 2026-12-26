"""GitHub 기능(저장소 만들기, Pages, 릴리스, Actions). 이미 로그인된 gh CLI 를 부르며 토큰을 직접 다루지 않는다."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .git import NET_TIMEOUT, create_tag, git_run, push_tag
from .progress import transfer
from .proc import Result, build_env, run


class GitHubError(Exception):
    pass


class RepoNotFound(GitHubError):
    """GitHub 에 그 저장소가 없다(HTTP 404). 지우려던 경우라면 이미 없는 것이므로 건너뛴다."""


def _gh(args: list[str], cwd: str | None = None, input: bytes | None = None,
        timeout: float = NET_TIMEOUT) -> Result:
    return run(["gh", *args], cwd=cwd, input=input, timeout=timeout)


def availability() -> tuple[bool, str]:
    """(쓸 수 있는지, 못 쓰는 이유)"""
    if not shutil.which("gh", path=build_env().get("PATH")):
        return False, "gh CLI 가 설치되어 있지 않아 GitHub 기능을 쓸 수 없습니다. https://cli.github.com 에서 설치하고 로그인한 뒤 이 앱을 다시 켜세요."
    if not _gh(["auth", "status"]).ok:
        return False, "gh CLI 에 로그인되어 있지 않아 GitHub 기능을 쓸 수 없습니다. 터미널에서 `gh auth login` 을 실행한 뒤 이 앱을 다시 켜세요."
    return True, ""


_REMOTE_RE = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")


def parse_remote(url: str) -> str | None:
    """원격 주소에서 `owner/repo` 를 뽑는다. GitHub 주소가 아니면 None."""
    m = _REMOTE_RE.search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def repo_slug(repo: Path | str) -> str | None:
    r = git_run(repo, "remote", "get-url", "origin")
    return parse_remote(r.text) if r.ok else None


def create_remote(repo: Path | str, name: str, description: str, private: bool, push: bool) -> str:
    """GitHub 저장소를 만들어 origin 으로 연결한다. push 가 참이면 첫 push 까지 한다."""
    args = ["repo", "create", name, "--private" if private else "--public",
            "--source", ".", "--remote", "origin"]
    if description.strip():
        args += ["--description", description.strip()]
    if push:
        args.append("--push")
    with transfer(name, "GitHub 저장소 만들기"):  # push 는 gh 가 안에서 하므로 % 는 알 수 없다
        r = _gh(args, cwd=str(repo))
    if not r.ok:
        raise GitHubError(r.message)
    return r.text.strip().splitlines()[0] if r.text.strip() else ""


@dataclass
class RemoteRepo:
    name: str  # owner/repo
    url: str  # gh 에 설정된 방식(ssh 또는 https)의 클론 주소
    description: str
    private: bool


def list_repos(limit: int = 300) -> list[RemoteRepo]:
    """로그인한 계정의 GitHub 저장소 목록. 최근에 고친 것부터."""
    r = _gh(["repo", "list", "--limit", str(limit),
             "--json", "nameWithOwner,sshUrl,url,description,isPrivate"])
    if not r.ok:
        raise GitHubError(r.message)
    use_ssh = _gh(["config", "get", "git_protocol", "--host", "github.com"]).text.strip() == "ssh"
    return [RemoteRepo(d["nameWithOwner"], d["sshUrl"] if use_ssh else d["url"] + ".git",
                       d.get("description") or "", bool(d.get("isPrivate")))
            for d in json.loads(r.text)]


def add_ssh_key(public_key_file: Path | str, title: str) -> None:
    """공개 키를 GitHub 계정에 등록한다."""
    r = _gh(["ssh-key", "add", str(public_key_file), "--title", title])
    if not r.ok:
        message = r.message
        if "admin:public_key" in message:
            message += "\n\n터미널에서 `gh auth refresh -h github.com -s admin:public_key` 를 실행해 권한을 추가한 뒤 다시 시도하세요."
        raise GitHubError(message)


# ---------------------------------------------------------------- 저장소 삭제

def check_deletable(slug: str) -> None:
    """GitHub 저장소를 지울 수 있는지 읽기 요청으로만 확인한다. 지울 수 없으면 이유와 방법을 담아 GitHubError."""
    ok, why = availability()
    if not ok:
        raise GitHubError(why)
    r = _gh(["api", "-i", f"repos/{slug}"])
    if not r.ok:
        if "HTTP 404" in r.err:
            raise RepoNotFound(f"GitHub 저장소 {slug} 를 찾지 못했습니다. 이미 지웠거나 볼 권한이 없습니다.")
        raise GitHubError(r.message)
    head, _, body = r.text.replace("\r\n", "\n").partition("\n\n")
    d = json.loads(body)
    if d["full_name"].lower() != slug.lower():
        raise GitHubError(f"GitHub 저장소 {slug} 의 이름이 {d['full_name']} 로 바뀌었습니다. "
                          "origin 주소를 새 이름으로 고친 뒤 다시 시도하세요.")
    if not (d.get("permissions") or {}).get("admin"):
        raise GitHubError(f"로그인한 계정이 GitHub 저장소 {slug} 의 관리자가 아니어서 지울 수 없습니다.")
    scopes = re.search(r"^x-oauth-scopes:(.*)$", head, re.I | re.M)  # 이 헤더가 없는 토큰은 미리 알 수 없다
    if scopes and "delete_repo" not in [s.strip() for s in scopes.group(1).split(",")]:
        raise GitHubError("gh 로그인에 저장소를 지울 권한이 없습니다.\n\n터미널에서 "
                          "`gh auth refresh -h github.com -s delete_repo` 를 실행해 권한을 추가한 뒤 다시 시도하세요.")


def delete_repo(slug: str) -> None:
    """GitHub 저장소를 지운다. 되돌리기 어려우므로 사용자가 직접 고른 때만 부른다."""
    r = _gh(["repo", "delete", f"github.com/{slug}", "--yes"])
    if r.code == 124:  # 시간 초과. 요청은 닿았을 수 있다
        raise GitHubError(f"GitHub 저장소 {slug} 가 지워졌는지는 확인하지 못했습니다. GitHub 에서 확인하세요: {r.message}")
    if not r.ok:
        if "HTTP 404" in r.err:  # 확인한 뒤에 다른 곳에서 먼저 지웠다
            raise RepoNotFound(f"GitHub 저장소 {slug} 를 찾지 못했습니다.")
        raise GitHubError(f"GitHub 저장소 {slug} 는 지우지 못해 그대로 남아 있습니다: {r.message}")


# ---------------------------------------------------------------- Pages

@dataclass
class PagesInfo:
    enabled: bool
    url: str = ""
    build_type: str = "legacy"  # legacy = 브랜치에서 배포, workflow = GitHub Actions
    branch: str = ""
    path: str = "/"
    status: str = ""


def _api(method: str, endpoint: str, body: dict | None = None) -> Result:
    args = ["api", "--method", method, "-H", "Accept: application/vnd.github+json", endpoint]
    data = None
    if body is not None:
        args += ["--input", "-"]
        data = json.dumps(body).encode("utf-8")
    return _gh(args, input=data)


def pages_get(slug: str) -> PagesInfo:
    r = _api("GET", f"repos/{slug}/pages")
    if not r.ok:
        if "HTTP 404" in r.err:
            return PagesInfo(enabled=False)
        raise GitHubError(r.message)
    d = json.loads(r.text)
    src = d.get("source") or {}
    return PagesInfo(True, d.get("html_url") or "", d.get("build_type") or "legacy",
                     src.get("branch") or "", src.get("path") or "/", d.get("status") or "")


def _pages_body(build_type: str, branch: str, path: str) -> dict:
    if build_type == "workflow":
        return {"build_type": "workflow"}
    if path not in ("/", "/docs"):
        raise GitHubError("Pages 폴더는 / 또는 /docs 만 고를 수 있습니다")
    if not branch:
        raise GitHubError("Pages 를 배포할 브랜치를 고르세요")
    return {"build_type": "legacy", "source": {"branch": branch, "path": path}}


def pages_apply(slug: str, build_type: str, branch: str = "", path: str = "/") -> PagesInfo:
    """Pages 를 켜거나(꺼져 있으면) 소스를 바꾼다."""
    body = _pages_body(build_type, branch, path)
    method = "PUT" if pages_get(slug).enabled else "POST"
    r = _api(method, f"repos/{slug}/pages", body)
    if not r.ok:
        raise GitHubError(r.message)
    return pages_get(slug)


def pages_disable(slug: str) -> None:
    r = _api("DELETE", f"repos/{slug}/pages")
    if not r.ok and "HTTP 404" not in r.err:
        raise GitHubError(r.message)


# ---------------------------------------------------------------- 릴리스

UPLOAD_TIMEOUT = 1800  # 첨부 파일을 올리는 릴리스 만들기


@dataclass
class Release:
    tag: str
    name: str
    draft: bool
    prerelease: bool
    latest: bool
    published: str  # 2026-12-09, 초안이면 빈 글

    @property
    def state(self) -> str:
        return "초안" if self.draft else "사전 릴리스" if self.prerelease else "최신" if self.latest else ""


def release_url(slug: str, tag: str) -> str:
    return f"https://github.com/{slug}/releases/tag/{tag}"


def release_list(slug: str, limit: int = 50) -> list[Release]:
    """GitHub 릴리스 목록, 최근 것이 먼저."""
    r = _gh(["release", "list", "--repo", slug, "--limit", str(limit),
             "--json", "tagName,name,isDraft,isPrerelease,isLatest,publishedAt"])
    if not r.ok:
        raise GitHubError(r.message)
    return [Release(d["tagName"], d.get("name") or "", bool(d.get("isDraft")), bool(d.get("isPrerelease")),
                    bool(d.get("isLatest")), (d.get("publishedAt") or "")[:10])
            for d in json.loads(r.text)]


_VERSION_RE = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)$")


def suggest_tag(tags: list[str]) -> str:
    """다음 릴리스에 붙일 태그 이름. 가장 최근의 X.Y.Z 꼴 태그에서 끝자리를 하나 올린다."""
    for tag in tags:
        m = _VERSION_RE.match(tag)
        if m:
            return f"{m.group(1)}{m.group(2)}.{m.group(3)}.{int(m.group(4)) + 1}"
    return "v0.1.0"


def release_create(repo: Path | str, slug: str, tag: str, title: str = "", notes: str = "",
                   generate_notes: bool = True, prerelease: bool = False, draft: bool = False,
                   files: list[str] | None = None) -> str:
    """태그를 원격에 올리고 그 태그로 GitHub 릴리스를 만든다. 릴리스 주소를 돌려준다.

    태그가 이 컴퓨터에 없으면 지금 커밋(HEAD)에 붙인다. 실패하면 GitError 또는 GitHubError.
    """
    tag = tag.strip()
    if not tag:
        raise GitHubError("태그 이름을 입력하세요")
    missing = [f for f in files or [] if not Path(f).is_file()]
    if missing:
        raise GitHubError("첨부할 파일이 없습니다: " + ", ".join(missing))
    marked = [f for f in files or [] if "#" in Path(f).name]
    if marked:  # gh 는 # 뒤를 파일 이름이 아니라 화면에 보일 이름으로 읽는다. 태그를 올리기 전에 막는다
        raise GitHubError("이름에 # 이 든 파일은 첨부할 수 없습니다. 이름을 바꾼 뒤 다시 하세요: " + ", ".join(marked))
    if not git_run(repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}").ok:
        create_tag(repo, tag, "HEAD")
    push_tag(repo, tag)
    args = ["release", "create", tag, "--repo", slug, "--verify-tag", "--title", title.strip() or tag,
            "--notes", notes.strip()]
    if generate_notes:
        args.append("--generate-notes")
    if prerelease:
        args.append("--prerelease")
    if draft:
        args.append("--draft")
    with tempfile.TemporaryDirectory() as folder:
        # 폴더 이름의 # 도 gh 가 잘라 읽으므로 그런 파일만 다른 곳에 옮겨 적어 올린다
        paths = [shutil.copy(f, tempfile.mkdtemp(dir=folder)) if "#" in f else f for f in files or []]
        r = _gh(args + paths, timeout=UPLOAD_TIMEOUT)
    if not r.ok:
        raise GitHubError(f"태그 {tag} 는 원격에 올렸지만 릴리스를 만들지 못했습니다: {r.message}")
    return release_url(slug, tag)


# ---------------------------------------------------------------- Actions

_RUN_STATE = {"success": "성공", "failure": "실패", "cancelled": "취소됨", "skipped": "건너뜀",
              "timed_out": "시간 초과", "startup_failure": "시작 실패", "action_required": "승인 대기",
              "neutral": "중립"}
LOG_TAIL = 300  # 실패 로그는 끝의 이만큼만 보여 준다


def _state(status: str, conclusion: str) -> str:
    if status == "completed":
        return _RUN_STATE.get(conclusion, conclusion or "끝남")
    return "진행 중" if status == "in_progress" else "대기 중"


def _when(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class Run:
    id: int
    workflow: str
    title: str
    branch: str
    event: str
    status: str  # queued / in_progress / completed …
    conclusion: str  # success / failure / cancelled …, 끝나기 전에는 빈 글
    created: str  # 2026-12-09T01:02:03Z
    updated: str
    url: str

    @property
    def done(self) -> bool:
        return self.status == "completed"

    @property
    def state(self) -> str:
        return _state(self.status, self.conclusion)

    @property
    def started(self) -> str:
        """이 컴퓨터의 시각으로 바꾼 시작 시각."""
        t = _when(self.created)
        return f"{t.astimezone():%m-%d %H:%M}" if t else ""

    def duration(self, now: datetime | None = None) -> str:
        """걸린 시간. 아직 돌고 있으면 지금까지 흐른 시간."""
        start = _when(self.created)
        end = _when(self.updated) if self.done else (now or datetime.now(timezone.utc))
        if not start or not end:
            return ""
        seconds = max(int((end - start).total_seconds()), 0)
        return f"{seconds // 60}분 {seconds % 60}초" if seconds >= 60 else f"{seconds}초"


def run_list(slug: str, limit: int = 30) -> list[Run]:
    """GitHub Actions 실행 목록, 최근 것이 먼저."""
    r = _gh(["run", "list", "--repo", slug, "--limit", str(limit), "--json",
             "databaseId,workflowName,displayTitle,headBranch,event,status,conclusion,createdAt,updatedAt,url"])
    if not r.ok:
        raise GitHubError(r.message)
    return [Run(d["databaseId"], d.get("workflowName") or "", d.get("displayTitle") or "", d.get("headBranch") or "",
                d.get("event") or "", d.get("status") or "", d.get("conclusion") or "", d.get("createdAt") or "",
                d.get("updatedAt") or "", d.get("url") or "")
            for d in json.loads(r.text)]


def run_detail(slug: str, run_id: int) -> str:
    """실행 하나의 작업별 결과. 실패한 작업은 실패한 단계와 그 로그의 끝부분까지 붙인다."""
    r = _gh(["run", "view", str(run_id), "--repo", slug, "--json", "jobs"])
    if not r.ok:
        raise GitHubError(r.message)
    lines, failed = [], False
    for job in json.loads(r.text).get("jobs") or []:
        conclusion = job.get("conclusion") or ""
        mark = {"success": "✔", "failure": "✘"}.get(conclusion, "·")
        lines.append(f"{mark} {job.get('name', '')} — {_state(job.get('status') or '', conclusion)}")
        for step in job.get("steps") or []:
            if step.get("conclusion") == "failure":
                failed = True
                lines.append(f"    ✘ 실패한 단계: {step.get('name', '')}")
    if not lines:
        lines.append("아직 시작한 작업이 없습니다.")
    if failed:
        log = _gh(["run", "view", str(run_id), "--repo", slug, "--log-failed"])
        if log.ok and log.text.strip():
            tail = log.text.rstrip().splitlines()[-LOG_TAIL:]
            lines += ["", f"── 실패한 단계의 로그 (끝 {len(tail)}줄) ──", *tail]
    return "\n".join(lines)


def run_rerun(slug: str, run_id: int, failed_only: bool = False) -> None:
    """끝난 실행을 다시 돌린다. failed_only 면 실패한 작업만."""
    r = _gh(["run", "rerun", str(run_id), "--repo", slug] + (["--failed"] if failed_only else []))
    if not r.ok:
        raise GitHubError(r.message)
