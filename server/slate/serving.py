import uvicorn

PORT = 8000
OPTIONS = {"ws_ping_interval": 20.0, "ws_per_message_deflate": False}


def main() -> None:
    uvicorn.run("slate.app:app", host="0.0.0.0", port=PORT, **OPTIONS)


if __name__ == "__main__":
    main()
