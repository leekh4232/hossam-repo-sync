# Mac 작업 지시서: 중복 실행 막기

이 프로그램이 한 번만 실행되게 고친 코드(v0.7.1)를 Mac에서 확인하는 작업임. 코드는 Windows에서 작성했고 Windows에서만 시험했음

## 바뀐 것

- 파일: `repo_sync/single.py`(새 파일), `repo_sync/app.py`, `tests/test_single.py`(새 파일)
- 실행 중인지는 잠금 파일(`QLockFile`, 임시 폴더의 `<이름>.lock`)로 판단함. 거의 동시에 두 번 켜도 하나만 남음
- 이미 실행 중이면 새로 켠 쪽은 로컬 소켓으로 기존 프로그램에 알려 창을 앞으로 띄우고 바로 끝남
- 강제로 끝난 프로그램이 남긴 잠금은 그 프로세스가 없으면 무시함

## 작업 순서

### 1. 준비

- `git pull`로 최신 `main`을 받음
- `uname -s`가 `Darwin`인지 확인함

### 2. 테스트

- `QT_QPA_PLATFORM=offscreen python3 -m pytest -q`가 모두 통과해야 함
- 특히 `tests/test_single.py`(다른 프로세스로 두 번째 실행, 강제 종료 뒤 다시 실행)를 봄

### 3. 직접 확인

- 소스로 두 번 실행: `python -m repo_sync`로 띄운 채 다른 터미널에서 한 번 더 실행하면 두 번째는 바로 끝나고 첫 창이 앞으로 나와야 함
- 자동 시작(`--tray`)으로 켠 경우: 앱이 이미 떠 있을 때 `python -m repo_sync --tray` 를 실행하면 창이 뜨지 않고 그대로 끝나야 함
- 강제 종료 뒤: 첫 실행을 `kill -9`로 끝낸 뒤 다시 실행하면 정상으로 떠야 함
- 릴리스 빌드: 릴리스 v0.7.1의 맥 앱을 받아 `/Applications/hossam-repo-sync.app`로 실행한 뒤 `open -n /Applications/hossam-repo-sync.app`로 한 번 더 켜도 Dock 아이콘이 하나만 남아야 함
- 앱 안의 업데이트 기능으로 다시 켜지는 경우(새 버전이 있을 때만 확인 가능): 업데이트 뒤 앱이 정상으로 다시 떠야 함

### 4. 문제가 있으면

- 맥에서 고치고 테스트를 통과시킨 뒤, 패치 버전을 올려 `v` 태그를 push해 다시 릴리스함
- Windows 동작을 바꾸게 되면 그 사실을 사용자에게 알림

### 5. 마무리

- 확인이 끝나면 **이 지시서 파일(`MAC-SINGLE-INSTANCE-TASK.md`)을 지우고**, 고친 것이 있으면 그것과 함께 한 커밋으로 push함
- 커밋 메시지 예: `Mac에서 중복 실행 막기 확인, 작업 지시서 삭제`
