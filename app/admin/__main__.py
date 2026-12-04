import uvicorn

from app.admin.api import create_admin
from app.config import Settings


if __name__ == '__main__':
    settings = Settings()
    if len(settings.admin_password.get_secret_value()) < 20:
        raise SystemExit('Set ADMIN_PASSWORD to at least 20 characters in .env')
    uvicorn.run(create_admin(settings), host='0.0.0.0', port=8001, access_log=False)
