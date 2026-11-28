from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # DECOY: placeholder, rejected at startup by an == check below.
    jwt_secret: str = "change-me-in-production"
    # DECOY: placeholder, rejected at startup by a startswith check below.
    secret_key: str = "degistir-beni-uzun-rastgele"
    # REAL (warning): placeholder nothing checks; production may start with it.
    webhook_secret: str = "dev-secret-degistir"
    # REAL (blocking): looks like an actual key committed to the code.
    signing_secret: str = "k9Qz7vT2mLx4pR8wYb3N"


settings = Settings()

if settings.jwt_secret == "change-me-in-production":
    raise RuntimeError("Set JWT_SECRET")
if settings.secret_key.startswith("degistir-beni"):
    raise RuntimeError("Set SECRET_KEY")
