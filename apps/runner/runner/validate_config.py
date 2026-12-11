from .config import INTERNAL_API_TOKEN


def main() -> None:
    token = INTERNAL_API_TOKEN

    if (
        not isinstance(token, str)
        or len(token) < 32
        or token in {
            "CHANGE_ME",
            "codesync-internal-token-change-in-prod",
        }
    ):
        raise SystemExit(
            "Runner cannot start: INTERNAL_API_TOKEN must be configured "
            "with a secure value of at least 32 characters."
        )


if __name__ == "__main__":
    main()
