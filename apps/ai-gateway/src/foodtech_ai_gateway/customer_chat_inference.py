"""Wire contract for the private, general customer chat inference relay."""

from dataclasses import dataclass
import ssl

from .inference_tls import private_inference_context

HOST = "chat-inference.ai-claim.foodtech.internal"
PORT = 8450
ORIGIN = f"https://{HOST}:{PORT}"
PREFIX = "FOODTECH_CUSTOMER_CHAT_INFERENCE_"
MODEL = "llama3.1:8b"
MAX_REQUEST_BYTES = 32768

CHAT_SYSTEM = ("스마트키친 조리 의사결정 지원 대화입니다. 이전 대화는 참고 자료입니다. "
               "확인되지 않은 측정값을 만들지 말고, 안전 이상은 현장 운영자 확인을 안내하세요. "
               "장비를 직접 제어하거나 권장값을 자동 적용한다고 말하지 마세요. "
               "마지막 사용자 질문에 한국어로 간결하게 답하세요. 합성 작업 맥락이 제공되면 "
               "기록된 상태만 설명하고 누락값을 추정하지 마세요. 조리 설정 변경값이나 "
               "안전 합격을 확정하지 말고 운영자 확인이 필요함을 안내하세요.")


@dataclass(frozen=True, repr=False)
class CustomerChatInferenceTLS:
    server_certificate: str
    client_certificate: str
    client_key: str

    def context(self, origin: str) -> ssl.SSLContext:
        if origin != ORIGIN:
            raise ValueError("reviewed customer chat inference origin required")
        return private_inference_context(origin, self.server_certificate, self.client_certificate, self.client_key)


def customer_chat_history(messages: object) -> bool:
    if (type(messages) is not list or len(messages) not in (2, 4, 6)
            or messages[0] != {"role": "system", "content": CHAT_SYSTEM}):
        return False
    size = 0
    for index, message in enumerate(messages[1:]):
        if (type(message) is not dict or set(message) != {"role", "content"}
                or message["role"] != ("user" if index % 2 == 0 else "assistant")
                or type(message["content"]) is not str or not 1 <= len(message["content"]) <= 2000
                or not message["content"].strip()):
            return False
        size += len(message["content"])
    return size <= 4000
