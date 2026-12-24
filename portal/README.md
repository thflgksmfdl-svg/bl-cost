# jppack 정산 메뉴 연결

`jppack.netlify.app/bl-cost/`는 이 폴더의 준비 화면을 먼저 표시하고, Render의 `/bl-cost/` 화면을 같은 주소에 엽니다. 서버가 유휴 상태에서 시작되거나 잠시 응답하지 않으면 자동으로 다시 연결합니다. 기존 `jp-pack.netlify.app` 주소도 지원합니다.

첫 연결 때 30초 안내 카운트다운을 표시합니다. 실제 완료 예상값이나 진행률이 아니며, 준비되면 즉시 열고 30초를 넘기면 계속 준비 중인 안내로 바꿉니다. 자동 재연결 중에는 시간을 초기화하지 않고, 수동 재연결할 때만 새로 시작합니다. 초마다 스크린리더 알림을 반복하지 않습니다.

- `home-entry.html`을 기존 `web/index.html`의 도구 목록에 추가합니다.
- `bl-cost/`와 `_redirects`를 기존 패킹 사이트의 `web/` 및 배포 산출물에 복사합니다. 기존 리다이렉트 규칙이 있다면 병합합니다.
- 기존 패킹 파일·BL 데이터·인보이스 함수는 배포된 버전을 유지합니다. 해당 사이트의 서버 함수와 함께 배포하며 환경변수나 인증키를 정적 파일에 복사하지 않습니다.
- API와 정적 파일은 `/bl-cost/api/`, `/bl-cost/static/` 경로로 Render에 연결합니다. Django는 지정한 Netlify 출처의 CSRF 요청만 추가 허용합니다.
- `/bl-cost/work-check/`와 `/bl-cost/dashboard/`도 같은 준비 화면에서 서버를 기다린 뒤 각각의 보고서를 엽니다. 보고서 API는 기존 API 프록시를 사용합니다.
- 기존 Render 주소도 계속 사용할 수 있으며 DB와 공유시트는 같은 것을 사용합니다. 정산 화면은 기존 한국어 UI입니다.
- 준비 화면의 토끼 모션은 `bl-cost/bunny-working.svg`, 공통 파비콘은 `bl-cost/favicon.svg`를 사용합니다. 정산 앱은 `templates/lookup-bunny.svg`를 팝업에 포함하며 동작 줄이기 설정을 따릅니다.
