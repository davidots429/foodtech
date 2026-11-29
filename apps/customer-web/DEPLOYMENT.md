# 고객 웹 배포

`infra/containers/customer-web.Dockerfile`은 Vite로 빌드한 고객 웹과 비루트 NGINX 프록시를 한 이미지로 구성한다. 운영 배포에서는 고객 HTTPS 종료 계층 뒤의 사설 8080에서 실행하고 `/tmp`에 쓰기 가능한 임시 볼륨을 연결한다.

- `FOODTECH_CUSTOMER_API_UPSTREAM`에는 기존 고객 인증·업무 API의 사설 `host:port`를 설정한다.
- `FOODTECH_CLAIM_API_UPSTREAM`에는 별도 외부 AI 업무 API의 사설 `host:port`를 설정한다. 견적·확정·상태·이벤트 네 경로만 이쪽에 전달한다. 관리자·내부 API는 고객 프록시에서 차단한다.
- SSE는 캐싱·버퍼링·압축을 끈다. 앞단 HTTPS 종료 계층에서도 스트리밍을 버퍼링하지 않고 90초 SSE 연결과 재연결을 수용해야 한다. 고객 세션 쿠키와 `Last-Event-ID`는 그대로 전달한다.
- 호스트 이름은 VPC DNS로 다시 해석한다. 실제 배포 전에 DNS, 프록시에서 두 API까지의 보안 그룹, Cognito 콜백의 고객 HTTPS origin을 함께 대조한다.

CI는 고객 웹 이미지에 합성 API 두 개를 연결해 라우팅·세션 쿠키·첫 SSE 프레임의 즉시 전달·관리자/내부 경로 차단을 확인한다. AWS 리소스, 외부 AI 호출 및 실제 로그인은 이 검사 범위 밖이다.

## 이미지 게시

`provisionCustomerWebPublishing=true`는 개발용 `FoodtechCustomerWebPublishing-dev`를 합성한다. 전용 `foodtech/customer-web-dev` ECR과 GitHub main 전용 게시 역할을 사용한다. `Publish Customer Web image`의 기본 실행은 공개 OIDC 확인이다. 게시 승인 후 검토한 main 전체 SHA를 지정하면 합성 API로 고객 프록시를 시험한 뒤 AWS 자격증명을 얻고 불변 태그로 게시한다. 이후 매니페스트의 digest와 실제 ECR 상태를 확인한다. ECS에는 확인한 digest를 전달한다.
