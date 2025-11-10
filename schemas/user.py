from pydantic import BaseModel

class User(BaseModel):
    id: str
    token: str
    provider: str
    provider_user_id: str

class UserTablet(BaseModel):
    id: str
    token: str