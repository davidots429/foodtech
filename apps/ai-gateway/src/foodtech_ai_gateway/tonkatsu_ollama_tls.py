"""Certificate settings for an isolated internal Tonkatsu inference host."""

from dataclasses import dataclass
import ssl

from .inference_tls import private_inference_context


@dataclass(frozen=True, repr=False)
class TonkatsuInferenceTLS:
    server_certificate: str
    client_certificate: str
    client_key: str

    def context(self, origin: str) -> ssl.SSLContext:
        return private_inference_context(origin, self.server_certificate, self.client_certificate, self.client_key)
