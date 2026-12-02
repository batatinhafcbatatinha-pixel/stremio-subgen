import uvicorn

from .app import create_app
from .config import Config


def main() -> None:
    config = Config()
    uvicorn.run(create_app(config), host=config.host, port=config.port, log_level="info")


if __name__ == "__main__":
    main()
