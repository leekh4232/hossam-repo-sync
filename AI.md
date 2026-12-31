# 말랑말랑 Repo Sync AI 연결

AI(Claude Code, Codex)에게 저장소 상태 확인·동기화·pull·커밋·push 와 저장소 등록·등록 해제·클론(0.20.0 부터)·이력 초기화(0.23.0 부터)·폴더 삭제(0.26.1 부터)를 시킬 때 git 명령 대신 이 프로그램을 쓰게 하는 방법입니다. MCP 서버로 등록하거나, 등록 없이 명령줄을 쓰게 지침에 적습니다. 0.10.0 부터 쓸 수 있습니다.

## 도구

`mallang-repo-sync mcp` 가 표준 입출력으로 도는 MCP 서버입니다. 도구는 명령줄 명령과 같습니다.

| 도구 | 하는 일 | 바꾸는 것 |
| --- | --- | --- |
| `list`, `status` | 저장소 목록, 올릴 것·받을 것 | 없음(`status` 는 원격 추적 정보만 받음) |
| `sync`, `pull`, `commit` | 동기화, 받기, 커밋 | 로컬 저장소 |
| `push`, `commit_push` | 올리기, 커밋하고 올리기 | 원격 저장소(되돌리기 어려움) |
| `register`, `unregister` | 폴더 등록, 등록 해제(0.20.0 부터) | 관리 대상만(파일은 지우지 않음) |
| `clone` | 원격 저장소를 받아 바로 등록(0.20.0 부터) | 새 폴더, 관리 대상 |
| `reset_history` | 커밋 이력을 지우고 최초 커밋 하나로 다시 시작해 원격까지 덮어씀(0.23.0 부터) | 로컬·원격 이력(**되돌릴 수 없음**) |
| `delete_folder` | 저장소 하나의 폴더를 휴지통으로 옮기고 등록 해제(0.26.1 부터) | 로컬 폴더(휴지통에서 되살릴 수 있음), 관리 대상 |

- 저장소는 `repos`(폴더 이름이나 경로 목록), `groups`(그룹 이름 목록, 0.18.0 부터) 또는 `all: true` 로 고릅니다. 바꾸는 도구는 셋 중 하나가 꼭 있어야 하고, `repos` 와 `groups` 는 함께 줄 수 있습니다. 여러 그룹에 든 저장소도 한 번만 합니다.
- 대상은 앱에 하나씩 등록한 저장소입니다. 0.19.0 부터 관리 폴더(그 아래 저장소 자동 발견, 관리 제외)와 명령줄의 `--home` 은 없어졌고, 저장소 이름은 폴더 이름입니다. 저장소는 앱의 「+ 저장소 추가」 단추(0.18.1 부터)나 왼쪽 목록으로 끌어다 놓기로 등록합니다. `list` 는 저장소마다 소속 `groups` 와 전체 그룹 목록을 함께 돌려줍니다.
- `register` 는 `paths`(절대 경로 목록)를 받아 git 저장소의 맨 위 폴더만 실경로로 등록합니다. 저장소가 아닌 폴더, 이미 등록한 폴더, 숨김 폴더 안, Git 워크트리·서브모듈(`.git` 이 파일)은 `skipped` 에 까닭을 담습니다.
- `unregister` 는 `repos`(이름이나 경로)를 관리 대상과 그룹에서 뺍니다. 폴더와 파일, 원격 저장소는 지우지 않습니다. 하나라도 못 찾거나 이름이 겹치면 아무것도 풀지 않습니다.
- `clone` 은 `url`, `parent`(이미 있는 부모 폴더의 절대 경로), `name`(선택)을 받아 받은 뒤 바로 등록합니다. 받을 폴더가 이미 있으면 덮어쓰지 않고 `outcome: failed` 를 돌려줍니다. 앱에서 지정한 SSH 키를 쓰고, 비밀번호는 묻지 않습니다.
- `reset_history` 는 `repos` 와 `confirm` 만 받습니다. `confirm: true` 가 없으면 아무것도 바꾸지 않고 `executed: false` 와 폴더·원격 주소·지워질 이력을 돌려줍니다. 명령줄은 `reset-history <저장소> --yes` 입니다. 막힌 저장소는 `skipped`, 원격에만 있는 커밋이 있거나 push 가 거절되면 `failed` 이고 이력은 그대로입니다.
- `delete_folder` 는 `repos`(하나만)와 `confirm` 만 받습니다. `confirm: true` 가 없으면 아무것도 바꾸지 않고 `executed: false` 와 폴더 경로·커밋하지 않은 변경·push 하지 않은 커밋(모든 브랜치)·stash·연결된 worktree 를 돌려줍니다. 0.26.2 부터는 Git 이 무시하는 파일·폴더(`.env` 등), 서브모듈과 안에 든 다른 저장소에만 있는 것도 `detail` 에 나옵니다. 안에 든 등록 저장소는 함께 지워지고 등록도 풀리며, 그쪽이 작업 중이면 `skipped` 입니다. 명령줄은 `delete-folder <저장소> --yes` 입니다. 이름이 겹치면 거절하므로 절대 경로로 다시 부릅니다. 폴더가 이미 없으면 거절하므로 `unregister` 를 씁니다. 작업 중이거나 Git 워크트리·서브모듈이면 `skipped`, 휴지통으로 옮기지 못하면 `failed` 이고 폴더와 등록은 그대로입니다. 원격 저장소는 지우지 않습니다.
- 그 밖의 강제 push, 변경 버리기, 되돌리기, 충돌 취소, GitHub 저장소 삭제는 없습니다. 충돌이 나면 저장소를 병합 중으로 멈춰 두고 `conflict` 를 돌려주며, 충돌은 사람이 창에서 풉니다.
- 여러 저장소를 주면 서로 상관없는 저장소는 8개까지 동시에 하고(0.16.1 부터), `results` 는 저장소 순서로 돌려줍니다. 같은 저장소의 워크트리, 같은 원격을 받아 둔 저장소, 서브모듈로 이어진 저장소는 차례로 합니다.
- 창이나 다른 명령이 같은 저장소를 작업하고 있으면 그 저장소는 기다리지 않고 `skipped` 로 넘어갑니다.
- 설정 파일을 읽지 못하면(0.25.4 부터) 아무것도 바꾸지 않고 파일 경로와 까닭이 담긴 오류를 돌려줍니다. 등록한 저장소가 없는 것이 아니므로 다시 등록하지 말고 오류 글을 사용자에게 그대로 전합니다.
- 결과는 창에서 한 작업과 같은 「작업 기록」에 남습니다.
- 서브모듈이 든 저장소는 서브모듈까지 받고 올립니다(0.14.0 부터). 받을 때는 빈 서브모듈을 채우고 원격 가지의 최신으로 올리며, 올릴 때는 서브모듈을 먼저 커밋·push 한 뒤 상위 저장소의 포인터를 커밋·push 합니다. 서브모듈 push 가 실패하면 상위 저장소는 올리지 않고 `failed` 를 돌려줍니다. 0.25.4 부터는 서브모듈의 올리지 않은 커밋이 가지와 갈라졌거나 상위 저장소가 가리키는 커밋이 서브모듈 원격에 없을 때도 같습니다. 상위 저장소는 받았으나 서브모듈 일부를 받지 못하면(서브모듈의 커밋 안 된 변경과 겹침, 받지 않은 서브모듈 폴더에 남은 파일 등) 그 서브모듈은 손대지 않고 `partial` 을 돌려주며, 동기화는 커밋·push 하지 않습니다. 받지 않은 서브모듈 폴더에 OS 부산물(`.DS_Store`, `Thumbs.db`, `desktop.ini`)과 빈 폴더만 있으면 그것만 지우고 받으며 `detail` 에 지운 사실을 적습니다. `detail` 을 사용자에게 그대로 전합니다.
- `status` 는 서브모듈의 할 일도 `pending` 으로 보고, 저장소마다 `submodules` 에 「서브모듈 경로(받을 커밋 3개)」 같은 줄을 담습니다.
- `status` 는 저장소마다 `ignored_tracked`(이미 추적 중이라 무시 규칙이 듣지 않는 파일, 20개까지)와 `ignored_tracked_count`(그 수)를 담습니다(0.15.0 부터). 이런 파일은 바뀔 때마다 커밋되므로, 있으면 사용자에게 알리고 창의 「변경 사항」 탭에 있는 「추적 그만하기…」로 정리하도록 안내합니다. `state` 와 `detail` 은 이 파일들 때문에 바뀌지 않습니다.

## 등록

한 번 등록하면 새로 시작한 Claude Code·Codex 에서 `mallang-repo-sync` 도구가 보입니다. 사용자 범위로 등록하므로 모든 프로젝트에서 쓸 수 있습니다.

0.13.0 부터는 프로그램 위쪽의 「MCP 등록」 단추로 등록하거나 등록을 풀 수 있습니다. Orca 가 따로 둔 Claude Code 프로필·Codex 계정 설정 폴더도 대상으로 찾습니다. 아래 명령은 단추를 쓰지 않을 때 씁니다.

### macOS

```bash
claude mcp add --scope user mallang-repo-sync -- "/Applications/mallang-repo-sync.app/Contents/MacOS/mallang-repo-sync" mcp
codex mcp add mallang-repo-sync -- "/Applications/mallang-repo-sync.app/Contents/MacOS/mallang-repo-sync" mcp
```

### Windows

```powershell
claude mcp add --scope user mallang-repo-sync -- "C:\경로\mallang-repo-sync.exe" mcp
codex mcp add mallang-repo-sync -- "C:\경로\mallang-repo-sync.exe" mcp
```

`C:\경로` 는 `mallang-repo-sync.exe` 가 있는 폴더로 바꿉니다.

### 소스로 실행할 때

`pip install -e .` 로 설치했다면 `mallang-repo-sync mcp` 를 등록합니다. 가상 환경을 쓰면 그 안의 `mallang-repo-sync` 전체 경로를 씁니다.

### 확인

- Claude Code 는 새 세션에서 `/mcp`, Codex 는 `codex mcp list` 로 봅니다.
- 앱을 다른 폴더로 옮겼으면 `claude mcp remove --scope user mallang-repo-sync`, `codex mcp remove mallang-repo-sync` 로 지우고 다시 등록합니다.
- 앱을 업데이트한 뒤에도 떠 있던 MCP 서버는 계속 답합니다(0.13.0 부터). 0.12.0 이하에서 띄운 서버가 오류를 내면 AI 대화를 새로 시작하거나 Claude Code 의 `/mcp` 에서 mallang-repo-sync 를 다시 연결합니다.

## AI 지침 글

아래 글을 스킬이나 전역 지침(CLAUDE.md, AGENTS.md)에 붙여 넣습니다. MCP 를 등록하지 않은 컴퓨터에서는 둘째 절의 명령줄을 씁니다.

```markdown
## git 저장소 작업 (말랑말랑 Repo Sync)

사용자가 말랑말랑 Repo Sync 에 등록한 git 저장소의 상태 확인, 동기화, pull, 커밋, push 나 저장소 폴더 등록·등록 해제·클론을 시키면 git 명령을 직접 치지 않고 말랑말랑 Repo Sync 를 쓴다.

- `mallang-repo-sync` MCP 도구가 있으면 그것을 쓴다. 없으면 명령줄 `mallang-repo-sync <명령> --json` 을 쓴다.
- 먼저 `status` 로 할 일을 본다. state 가 clean 이면 할 일이 없고, pending 이면 올릴 것이나 받을 것이 있고, skip 이면 병합 중·충돌·추적 브랜치 없음 등으로 동기화가 건너뛰는 저장소이고, unknown 이면 원격 확인에 실패한 것이다.
- 바꾸는 명령(sync, pull, commit, push, commit_push, register, unregister, clone)은 사용자가 시킨 저장소·폴더·주소에만 쓴다. 전체(all, --all)는 사용자가 모든 저장소를 시켰을 때만 쓴다.
- push 와 sync 는 원격에 커밋을 올려 되돌리기 어렵다. 사용자가 올리라고 하지 않았으면 commit 이나 pull 까지만 한다.
- 커밋 메시지는 바뀐 내용을 한 줄로 적어 message(-m)로 준다.
- 결과가 conflict 이면 충돌을 직접 풀지 않고 사용자에게 말랑말랑 Repo Sync 창의 충돌 처리에서 풀도록 알린다. failed 이면 detail 을 그대로 전한다. skipped 이면 까닭(detail)을 전한다.
- unregister 는 관리 대상에서 빼기만 하고 폴더와 파일은 지우지 않는다.
- reset_history(명령줄 reset-history)는 커밋 이력을 지우고 원격까지 덮어써 되돌릴 수 없다. 사용자가 이력 초기화를 분명히 시킨 저장소에만 쓴다. 먼저 confirm(--yes) 없이 불러 지워질 것을 사용자에게 보여 주고, 확인을 받은 뒤에만 confirm: true(--yes)로 실행한다.
- delete_folder(명령줄 delete-folder)는 저장소 하나의 폴더를 휴지통으로 옮기고 등록을 푼다. 사용자가 폴더 삭제를 분명히 시킨 저장소에만 쓴다. 먼저 confirm(--yes) 없이 불러 사라질 것(detail 의 모든 줄)을 사용자에게 빠짐없이 보여 주고, 확인을 받은 뒤에만 confirm: true(--yes)로 실행한다.
- 그 밖의 강제 push, 변경 버리기, 되돌리기, GitHub 저장소 삭제는 AI 도구와 명령줄에 없다. 그런 요청은 사용자에게 창에서 직접 하도록 안내하고 git 으로 대신 하지 않는다.
- 관리 대상 밖의 저장소이거나 브랜치 만들기·전환처럼 이 프로그램에 없는 일은 평소처럼 git 으로 한다.

명령줄 예

    mallang-repo-sync status --json
    mallang-repo-sync sync hossam-blog -m "글 추가" --json
    mallang-repo-sync pull --all --json
    mallang-repo-sync clone git@github.com:me/repo.git ~/workspace --json

종료 코드: 0 문제 없음, 1 실패·부분 성공, 2 잘못 부름, 3 충돌, 4 할 일 있음(status)
```

명령줄을 쓰게 할 때는 `mallang-repo-sync` 를 실행 파일의 전체 경로로 바꿔 적거나, 그 경로를 PATH 에 넣습니다. macOS 의 경로는 `/Applications/mallang-repo-sync.app/Contents/MacOS/mallang-repo-sync` 입니다.
