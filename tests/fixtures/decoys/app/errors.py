class AppError(Exception):
    """Domain error whose message is written for the client."""

    def __init__(self, detail: str, code: str = "app_error", status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


class TutarHatasi(ValueError):
    """Tutar kuralı ihlali; mesajı kullanıcıya gösterilecek Türkçe metin."""
