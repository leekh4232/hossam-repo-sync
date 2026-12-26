# Hossam Repo Sync 작업 지침

## 수정사항 문서 반영

> 앱 수정사항에 대해서 README.md와 앱 소개 웹 페이지, 블로그의 HossamApps 페이지에 내용을 반영할 것.

고칠 세 곳은 아래와 같음

- README.md: 저장소 맨 위의 `README.md`
- 앱 소개 웹 페이지: https://hossam.kr/apps/hossam-repo-sync/ , 원본은 [hossam-main](https://github.com/leekh4232/hossam-main) 저장소의 `apps/hossam-repo-sync/` 폴더(2026-12-26에 이 저장소의 `docs/`에서 옮김)
- 블로그의 HossamApps 페이지: https://blog.hossam.kr/apps/ , 원본은 [hossam-main](https://github.com/leekh4232/hossam-main) 저장소의 `apps.json`에 있는 「Hossam Repo Sync」 카드와 카드 그림 `assets/apps/hossam-repo-sync.jpg`

## 시험과 점검

> 이 프로그램은 주인이 매일 쓰므로 웬만한 시험은 주인이 직접 함(주인 결정, 2026-12-17)

- AI(봇·워커·하위 에이전트·자동화)는 주인이 따로 시키지 않으면 시험과 점검(자동 시험, 문법 확인, 모의 실행, 화면 확인, 재현)을 돌리지 않고 코드 수정과 릴리스까지만 함
- 릴리스 빌드 워크플로(`.github/workflows/build.yml`) 안의 자동 시험은 빌드 절차로 그대로 둠
- 작업 보고에는 주인이 직접 확인할 것을 목록으로 적음
