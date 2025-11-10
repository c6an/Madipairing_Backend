from pydantic import BaseModel


class SignupRequest(BaseModel):
    signup_token: str


class GoogleLoginRequest(BaseModel):
    id_token: str | None = None
