"""Public demo replies never invoke an inference service."""

from uuid import uuid4

from fastapi import HTTPException
from foodtech_contracts.public_demo import external_demo_allowed


def require_demo_presenter(subject: str) -> None:
    if not external_demo_allowed(subject):
        raise HTTPException(403, "EXTERNAL_DEMO_NOT_ALLOWED", headers={"Cache-Control": "no-store"})


def demo_reply(question: str) -> dict:
    if any(word in question for word in ("안전", "온도", "경고")):
        response = ("온도 경고가 표시되면 측정값과 측정 시점을 확인하세요. "
                    "기록이 누락됐거나 안전 상태가 확실하지 않다면 현장 운영자가 확인할 때까지 판단을 보류합니다.")
    elif any(word in question for word in ("평가", "품질", "기록")):
        response = ("작업 화면에서 공정 결과와 안전 확인을 구분해 살펴보세요. "
                    "평가 기록의 시각과 버전을 확인하고, 승인되지 않은 권고는 작업에 적용하지 않습니다.")
    else:
        response = ("합성 조리작업을 선택해 공정 상태와 평가 이력을 비교해 보세요. "
                    "기록이 없는 값은 추정하지 않으며, 표시된 권고는 운영자가 검토한 뒤 활용합니다.")
    return {"execution_id": str(uuid4()), "state": "SUCCEEDED",
            "response_text": response, "error_code": None, "response_source": "DEMO"}
