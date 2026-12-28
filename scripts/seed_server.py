import os

from app.domain.server import Server
from app.repositories.server_repository import server_repo


def main():
    server = Server(
        id=None,
        name=os.environ.get("SEED_SERVER_NAME", "Server"),
        host=os.environ["SEED_SERVER_HOST"],
        api_url=os.environ["SEED_SERVER_API_URL"],
        api_token=os.environ["SEED_SERVER_API_TOKEN"],
        country=os.environ.get("SEED_SERVER_COUNTRY", "DE"),
        enabled=True,
    )
    server = server_repo.create(server)
    print(f"Created server id={server.id} name={server.name}")


if __name__ == "__main__":
    main()
